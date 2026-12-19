import time
from core.app_paths import isolated_settings
from PyQt6.QtCore import Qt, QEvent, QTimer, QSettings
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel, QStatusBar, QListWidget, QListWidgetItem,
    QStackedWidget, QSystemTrayIcon, QMenu, QApplication, QMessageBox
)
from PyQt6.QtGui import QIcon, QGuiApplication

from core.config import APP_NAME, APP_VERSION
from core.usage_service import UsageService
from core.automation_service import AutomationService
from core.notifications import NotificationCenter
from ui.styles import DARK_STYLESHEET
from ui.floating_pill import FloatingQuotaPill, MODE_DESKTOP, MODE_TOPMOST
from ui.components import page_header, running_tasks

# Overview = at a glance; Session Queue = your messages into open/recent
# Claude & Codex conversations; Sessions = history; Agent Control = AI work
# (projects, scheduled sessions, primer, agent jobs); Automations = this PC
# (Keep Active, system, power); Notes = local files; Settings.
PAGES = (('overview', 'Overview'), ('queue', 'Session Queue'), ('sessions', 'Sessions'), ('agents', 'Agent Control'),
         ('automations', 'Automations'), ('notes', 'Notes'), ('settings', 'Settings'))


def load_app_icon() -> QIcon:
    """The AI Manager + Widget mark (ui/brand.py) for window, taskbar, tray and dialogs."""
    from ui.brand import app_icon
    return app_icon()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self._fit_to_screen()
        self.setStyleSheet(DARK_STYLESHEET)
        app_icon = load_app_icon()
        self.setWindowIcon(app_icon)

        self._first_minimize_shown = False
        self._error_balloon_shown = False
        self._force_exit = False
        self._settings = isolated_settings(QSettings, "AIManagerPublic", "Main")
        # Pages, Quick Notes and the Session Queue window are built on first
        # use: a tray-only start pays only for the widget, tray and services.
        self._built = {}
        self._notes = self._quick_notes = self._session_widget = self._queue_window = self._popup = None

        # One shared state layer for window, widget, tray and scheduler.
        self.usage = UsageService(self)
        self.automation = AutomationService(parent=self, usage=self.usage)
        self.usage.claude_account.connect(lambda info: setattr(self.automation, 'claude_status', info.get('status') or {}))
        self.notifications = NotificationCenter(parent=self)
        from core.config import load_settings
        if load_settings()['notifications']:
            self.automation.notification.connect(self.notifications.add)

        self._init_ui()
        self._restore_main_settings()
        self._init_pill()
        self._init_tray(app_icon)
        self.automation.notice.connect(self._notice)
        self.automation.power_warning.connect(self._power_warning)
        self.automation.primer_finished.connect(self._primer_finished)
        self.usage.start()

    def _fit_to_screen(self):
        """Default size that fits the laptop's available area (never taller)."""
        self.setMinimumSize(900, 600)
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        if avail is None:
            self.resize(1240, 820)
            return
        width = min(1280, avail.width() - 40)
        height = min(860, avail.height() - 40)
        self.resize(max(900, width), max(600, height))

    # ------------------------------------------------------------------ UI
    def _init_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        side = QWidget()
        side.setFixedWidth(210)
        side_lay = QVBoxLayout(side)
        side_lay.setContentsMargins(0, 0, 0, 0)
        brand = QLabel(APP_NAME)
        brand.setStyleSheet("font-size: 14px; font-weight: 900; color: #cdd6f4; padding: 18px 10px 6px 10px; "
                            "background: #181825;")
        side_lay.addWidget(brand)
        self.nav = QListWidget()
        self.nav.setObjectName('Sidebar')
        for key, label in PAGES:
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.nav.addItem(item)
        side_lay.addWidget(self.nav, 1)
        root.addWidget(side)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        for _key, _label in PAGES:
            self.stack.addWidget(QWidget())        # placeholder until the page is first needed
        self.nav.currentRowChanged.connect(self._show_row)
        self.nav.blockSignals(True)
        self.nav.setCurrentRow(0)
        self.nav.blockSignals(False)

        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)
        self.status_label = QLabel("Starting…")
        self.status_bar.addWidget(self.status_label, 1)

    # ------------------------------------------------------- lazy pages
    def _show_row(self, row):
        if 0 <= row < len(PAGES):
            self._page(PAGES[row][0])
            self.stack.setCurrentIndex(row)

    def _page(self, key):
        page = self._built.get(key)
        if page is None:
            page = self._build(key)
            index = [k for k, _ in PAGES].index(key)
            current = self.stack.currentIndex()
            placeholder = self.stack.widget(index)
            self.stack.insertWidget(index, page)
            self.stack.removeWidget(placeholder)
            placeholder.deleteLater()
            self.stack.setCurrentIndex(current)
            self._built[key] = page
        return page

    def _build(self, key):
        if key == 'overview':
            from ui.overview_page import OverviewPage
            page = OverviewPage(self.usage, self.automation)
            page.navigate.connect(self.go_to)
            return page
        if key == 'queue':
            from ui.session_queue import SessionQueuePanel
            page = SessionQueuePanel(self.automation, self.usage)
            page.status.connect(self.set_status_message)
            return page
        if key == 'sessions':
            from ui.session_widget import SessionExplorerWidget
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(24, 20, 24, 16)
            lay.addWidget(page_header('Sessions', 'Claude and Codex conversations in one list. Open, resume or fork '
                                      'natively; copy only between Codex profiles; never across providers.'))
            self._session_widget = SessionExplorerWidget(self, self.automation)
            self._session_widget.status_message_requested.connect(self.set_status_message)
            self._session_widget.schedule_requested.connect(self._schedule_session)
            lay.addWidget(self._session_widget, 1)
            return page
        if key == 'agents':
            from ui.agents_page import AgentsPage
            page = AgentsPage(self.automation, self.usage)
            page.status.connect(self.set_status_message)
            return page
        if key == 'automations':
            from ui.automations_page import AutomationsPage
            page = AutomationsPage(self.automation, self.usage)
            page.status.connect(self.set_status_message)
            return page
        if key == 'notes':
            from ui.notes_page import NotesPage
            from ui.quick_notes import QuickNotesWindow
            self._notes = NotesPage()
            self._notes.status.connect(self.set_status_message)
            # The Notes tab is a host: the one NotesPage moves to the Quick Notes
            # window while AI Manager + Widget is in the tray, and back here when it opens.
            host = QWidget()
            home = QVBoxLayout(host)
            home.setContentsMargins(0, 0, 0, 0)
            home.addWidget(self._notes)
            self._quick_notes = QuickNotesWindow(self._notes, home)
            self._quick_notes.open_full_requested.connect(self.open_notes)
            return host
        if key == 'settings':
            from ui.settings_page import SettingsPage
            page = SettingsPage(self.usage)
            page.setup_requested.connect(self.configure)
            page.status.connect(self.set_status_message)
            page.bridge_changed.connect(lambda: self._built.get('overview') and self.overview.refresh_banner())
            return page
        raise KeyError(key)

    @property
    def overview(self):
        return self._page('overview')

    @property
    def queue_panel(self):
        return self._page('queue')

    @property
    def session_widget(self):
        self._page('sessions')
        return self._session_widget

    @property
    def agents(self):
        return self._page('agents')

    @property
    def automations(self):
        return self._page('automations')

    @property
    def notes(self):
        self._page('notes')
        return self._notes

    @property
    def notes_host(self):
        return self._page('notes')

    @property
    def quick_notes(self):
        self._page('notes')
        return self._quick_notes

    @property
    def settings_page(self):
        return self._page('settings')

    @property
    def pages(self):
        return {key: self._page(key) for key, _ in PAGES}

    @property
    def queue_window(self):
        if self._queue_window is None:
            from ui.session_queue import SessionQueueWindow
            self._queue_window = SessionQueueWindow(self.automation, self.usage)
        return self._queue_window

    def go_to(self, key):
        for i, (k, _label) in enumerate(PAGES):
            if k == key:
                self.nav.setCurrentRow(i)
                self._show_row(i)

    def _schedule_session(self, session):
        self.agents.set_session(session)
        self.go_to('agents')
        self.set_status_message('Scheduling a resume of the selected conversation — review the options, then Schedule.')

    def _notice(self, message):
        """Status line only: outcomes reach the widget's notifications box as
        structured entries (AutomationService.notification), not Windows toasts."""
        self.set_status_message(message)
        if message.startswith('Scheduler error'):
            self.notifications.add({'kind': 'failed', 'title': 'Scheduler error', 'body': message,
                                    'key': f'notice:{message}'})
        self._push_summary()

    def _primer_finished(self, account, ok):
        """Codex: let the normal metadata mechanism observe the new window.
        Claude: nothing to do -- the bridge sees it on the next real response."""
        from core.config import CLAUDE_KEY
        if ok and account != CLAUDE_KEY:
            QTimer.singleShot(3000, self.usage.refresh_codex)

    def _power_warning(self, job_id, action, deadline):
        box = QMessageBox(QMessageBox.Icon.Warning, f'{action} soon', '', QMessageBox.StandardButton.Cancel, self)
        box.setWindowModality(Qt.WindowModality.NonModal)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        work = self.automations.active_work_summary()
        timer = QTimer(box)

        def update():
            left = int(deadline - time.time())
            if left <= 0:
                timer.stop()
                box.done(0)
                return
            box.setText(f'{action} will run in {left} s.\n\n{work}\n\nPress Cancel to stop it.')
        timer.timeout.connect(update)
        timer.start(500)
        update()
        box.buttonClicked.connect(lambda _b: self.automation.cancel(job_id))
        box.show()
        if hasattr(self, 'tray_icon'):
            self.tray_icon.showMessage("AI Manager + Widget", f'{action} in {POWER_WARNING_TEXT}', QSystemTrayIcon.MessageIcon.Warning, 8000)

    # --------------------------------------------------------------- widget
    def _init_pill(self):
        try:
            QApplication.instance().setQuitOnLastWindowClosed(False)
        except Exception:
            pass
        self.pill = FloatingQuotaPill()
        self.usage.account_updated.connect(self.pill.update_single)
        for key, data in self.usage.latest.items():
            self.pill.update_single(key, data)
        self.automation.jobs_changed.connect(self._push_summary)
        self.automation.keep_changed.connect(lambda _s: self._push_summary())
        self._summary_timer = QTimer(self)
        self._summary_timer.timeout.connect(self._push_summary)
        self._summary_timer.start(15000)
        self._push_summary()
        if self.pill.should_show_on_startup():
            self.pill.show()

    def _push_summary(self):
        try:
            summary = self.automation.summary()
            self.pill.set_automation_summary(summary)
            if hasattr(self, 'tray_icon'):
                lines = ['AI Manager + Widget']
                keep = summary['keep']
                if keep.get('phase') in ('Active', 'Paused'):
                    lines.append(f"Keep Active: {keep['phase']}")
                if summary.get('agent'):
                    lines.append('Next agent: ' + summary['agent'][0].local_text)
                if summary.get('message'):
                    lines.append('Next message: ' + summary['message'][0].local_text)
                if summary.get('paused'):
                    lines.append('Automations paused')
                self.tray_icon.setToolTip('\n'.join(lines))
        except Exception:
            pass

    # ----------------------------------------------------------------- tray
    def _init_tray(self, icon: QIcon):
        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip("AI Manager + Widget")
        tray_menu = QMenu()
        tray_menu.addAction("Show AI Manager + Widget", self.show_window)
        tray_menu.addAction("Session Queue…", self.open_session_queue)
        tray_menu.addAction("Open Notes", self.open_notes)
        tray_menu.addAction("Refresh usage", self.refresh_quotas)
        from core.config import ACTIVE_CODEX_PROFILES
        if ACTIVE_CODEX_PROFILES:
            tray_menu.addAction("Prime all Codex now…", self.prime_all_codex)
        tray_menu.addSeparator()
        keep = tray_menu.addMenu("Keep Active")
        keep.addAction("Start (unlimited)", lambda: self._tray_keep('start'))
        keep.addAction("Pause / Resume", lambda: self._tray_keep('toggle'))
        keep.addAction("Stop", lambda: self._tray_keep('stop'))
        self.pause_action = tray_menu.addAction("Pause all automations")
        self.pause_action.setCheckable(True)
        self.pause_action.setChecked(self.automation.core.paused)
        self.pause_action.triggered.connect(self.automation.set_paused)
        self.automation.jobs_changed.connect(lambda: self.pause_action.setChecked(self.automation.core.paused))
        tray_menu.addSeparator()
        self.show_pill_action = tray_menu.addAction("Show Widget")
        self.show_pill_action.setCheckable(True)
        self.show_pill_action.setChecked(True)
        self.show_pill_action.triggered.connect(lambda c: self.pill.set_pill_visible(bool(c)))
        self.widget_mode_menu = tray_menu.addMenu("Widget Mode")
        self.tray_desktop_action = self.widget_mode_menu.addAction("Desktop")
        self.tray_desktop_action.setCheckable(True)
        self.tray_desktop_action.triggered.connect(lambda: self._on_tray_set_mode(MODE_DESKTOP))
        self.tray_topmost_action = self.widget_mode_menu.addAction("Always On Top")
        self.tray_topmost_action.setCheckable(True)
        self.tray_topmost_action.triggered.connect(lambda: self._on_tray_set_mode(MODE_TOPMOST))
        self._sync_tray_mode_checks()
        self.lock_pill_action = tray_menu.addAction("Lock Widget Position")
        self.lock_pill_action.setCheckable(True)
        self.lock_pill_action.setChecked(self.pill.is_locked())
        self.lock_pill_action.triggered.connect(lambda c: self.pill.set_locked(bool(c)))
        tray_menu.addSeparator()
        tray_menu.addAction("Exit…", self.force_quit)
        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()
        self.pill.visibility_changed.connect(lambda v: self.show_pill_action.setChecked(bool(v)))
        self.pill.lock_changed.connect(lambda v: self.lock_pill_action.setChecked(bool(v)))
        self.pill.mode_changed.connect(lambda _m: self._sync_tray_mode_checks())
        self.pill.sync_requested.connect(self.refresh_quotas)
        self.pill.open_manager_requested.connect(self.show_window)
        self.pill.open_notes_requested.connect(self.open_notes)
        self.pill.keep_toggle_requested.connect(self._widget_keep_toggle)
        self.pill.open_project_requested.connect(lambda: self.agents.open_project_in_vscode())
        self.pill.open_project_terminal_requested.connect(lambda: self.agents.open_project_in_terminal())
        self.pill.quick_notes_requested.connect(self.open_quick_notes)
        self.pill.session_queue_requested.connect(self.open_session_queue)
        self.pill.prime_all_requested.connect(self.prime_all_codex)
        self.pill.notifications_requested.connect(self.open_notifications)
        self.notifications.changed.connect(lambda: self.pill.set_unread(self.notifications.unread()))
        self.pill.set_unread(self.notifications.unread())

    def _widget_keep_toggle(self, on):
        """Widget switch = Keep Active Unlimited via the same AHK helper."""
        try:
            if on:
                self.automation.keep_start(False)
            else:
                self.automation.keep_stop()
        except Exception as error:  # noqa: BLE001
            self._notice(f'Keep Active: {error}')
        self._push_summary()

    def _tray_keep(self, what):
        try:
            if what == 'start':
                self.automation.keep_start(False)
            elif what == 'toggle':
                self.automation.keep_pause_resume()
            else:
                self.automation.keep_stop()
        except Exception as error:  # noqa: BLE001
            self._notice(f'Keep Active: {error}')

    def _sync_tray_mode_checks(self):
        try:
            mode = self.pill.display_mode()
            self.tray_desktop_action.setChecked(mode == MODE_DESKTOP)
            self.tray_topmost_action.setChecked(mode == MODE_TOPMOST)
        except Exception:
            pass

    def _on_tray_set_mode(self, mode: str):
        try:
            self.pill.set_display_mode(mode)
        except Exception:
            pass
        self._sync_tray_mode_checks()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
        self.raise_()
        self.activateWindow()

    def open_notes(self):
        self.go_to('notes')
        self.show_window()

    def open_session_queue(self):
        """Widget / tray: the Session Queue page if AI Manager + Widget is open, else its own small window."""
        if self._is_open():
            self.go_to('queue')
            self.show_window()
        else:
            self.queue_window.open()

    def prime_all_codex(self):
        self.agents.prime_all_codex()

    # ------------------------------------------------------ notifications
    def open_notifications(self):
        from ui.notifications_popup import NotificationsPopup
        if self._popup is None:
            self._popup = NotificationsPopup(self.notifications)
            self._popup.open_session.connect(self.open_session_from_payload)
            self._popup.continue_session.connect(self.continue_from_payload)
        anchor = self.pill.frameGeometry() if self.pill.isVisible() else QGuiApplication.primaryScreen().availableGeometry()
        self._popup.show_near(anchor)

    def _queue_session(self, payload):
        from core import session_queue
        session = session_queue.QueueSession.from_payload(payload)
        live = session_queue.live_lookup(session.provider, session.account, session.session_id)
        if live:
            session_queue.apply_live(session, live)
        session.limit = session_queue.limit_state(session)
        return session

    def _queue_host(self):
        """Where Session Queue dialogs open: the page if AI Manager + Widget is open, else its window."""
        self.open_session_queue()
        return self.queue_panel if self._is_open() else self.queue_window.panel

    def open_session_from_payload(self, payload):
        try:
            session = self._queue_session(payload)
        except (KeyError, ValueError):
            return
        self._queue_host().open_session(session)

    def continue_from_payload(self, payload, limit):
        try:
            session = self._queue_session(payload)
        except (KeyError, ValueError):
            return
        session.limit = session.limit or limit
        self._queue_host().continue_session(session)

    # ---------------------------------------------------------- Quick Notes
    # One Notes view at a time: while AI Manager + Widget is open (visible, not
    # minimised) the Notes page lives here; otherwise the Quick Notes window
    # may hold it. Every show/hide/minimise funnels into _sync_quick_notes.
    def open_quick_notes(self):
        """Widget notes button."""
        if self._is_open():
            self.open_notes()
        else:
            self.quick_notes.open()

    def _is_open(self):
        return self.isVisible() and not self.isMinimized()

    def _sync_quick_notes(self):
        if getattr(self, '_quick_notes', None) is None or self._force_exit:
            return   # never opened (built lazily), or exiting
        if self._is_open():
            self._quick_notes.suspend()
        elif self._quick_notes.suspended:
            # After the hide/minimise has finished, so focus lands in Notes.
            QTimer.singleShot(0, self._resume_quick_notes)

    def _resume_quick_notes(self):
        if not self._force_exit and not self._is_open() and self._quick_notes is not None:
            self._quick_notes.resume()

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, '_built', None) is not None:
            self._show_row(self.nav.currentRow())     # the visible page exists once the window shows
        self._sync_quick_notes()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._sync_quick_notes()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_quick_notes()

    # ------------------------------------------------------------- lifetime
    def configure(self):
        from ui.setup import Setup
        wizard = Setup(self)
        if wizard.exec():
            self.restart_page = wizard.finish.currentData()
            self._shutdown()

    def can_restart(self):
        if self._notes is not None and not self._notes.prepare_exit():
            QMessageBox.warning(self, 'Notes', 'Resolve the unsaved note before applying setup.')
            return False
        summary = self.automation.active_summary_for_exit()
        if summary:
            from ui.setup import ask
            return ask(self, 'Restart AI Manager + Widget', 'Apply settings and restart?\\n' + summary)
        return True

    def force_quit(self):
        if self._force_exit:
            return
        if self._notes is not None and not self._notes.prepare_exit():
            self.go_to('notes')
            self.show_window()
            return
        summary = self.automation.active_summary_for_exit()
        text = 'Exit AI Manager + Widget?\n\nThe desktop widget and tray icon will close.'
        if summary:
            text += '\n\n' + summary
        if QMessageBox.question(self, 'Exit AI Manager + Widget', text,
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self._shutdown()

    def _shutdown(self):
        self._force_exit = True
        if self._session_widget is not None:
            self._session_widget.begin_shutdown()
        self.usage.begin_shutdown()
        self.automation.begin_shutdown()
        self.setEnabled(False)
        self._quit_timer = QTimer(self)
        self._quit_timer.timeout.connect(self._finish_quit)
        self._quit_timer.start(100)
        self._finish_quit()

    def _finish_quit(self):
        busy = bool(self._session_widget is not None and self._session_widget.has_running_workers())
        for service in (getattr(self, 'usage', None), getattr(self, 'automation', None)):
            if service is not None and service.has_running_workers():
                busy = True
        if busy or (hasattr(self, 'usage') and running_tasks()):
            return
        self._quit_timer.stop()
        try:
            self._save_main_settings()
        except Exception:
            pass
        try:
            if hasattr(self, "pill") and self.pill is not None:
                self.pill.close_pill()
        except Exception:
            pass
        try:
            if self._quick_notes is not None:
                self._quick_notes.shutdown()
        except Exception:
            pass
        try:
            if self._queue_window is not None:
                self._queue_window.close()
        except Exception:
            pass
        QApplication.quit()

    def closeEvent(self, event):
        """Closing hides to tray; widget, scheduler and Keep Active keep running."""
        if self._force_exit:
            try:
                self._save_main_settings()
            except Exception:
                pass
            event.accept()
            return
        event.ignore()
        if self._notes is not None and not self._notes.flush():
            self.go_to('notes')
            QMessageBox.warning(self, 'Unsaved Note',
                                'The current note could not be saved. Resolve the Notes save error or conflict first.')
            return
        self.hide()
        if not self._first_minimize_shown:
            self._first_minimize_shown = True
            self.tray_icon.showMessage(
                "AI Manager + Widget", "Still running in the tray. Automations and the widget keep working. "
                "Use tray > Exit to quit.", QSystemTrayIcon.MessageIcon.Information, 3000)

    def _restore_main_settings(self):
        try:
            geom = self._settings.value("geometry", None)
            if geom is not None:
                self.restoreGeometry(geom)
        except Exception:
            pass

    def _save_main_settings(self):
        try:
            self._settings.setValue("geometry", self.saveGeometry())
            self._settings.sync()
        except Exception:
            pass

    def refresh_all(self):
        self.refresh_quotas()
        if self._session_widget is not None:
            self._session_widget.refresh_sessions()

    def refresh_quotas(self):
        if not self._force_exit:
            self.usage.refresh_all()

    def set_status_message(self, msg: str):
        self.status_label.setText(msg)

    def report_unexpected_error(self, message: str):
        """crash_guard notifier: status line always, one tray balloon per run."""
        self.set_status_message(message)
        if not self._error_balloon_shown and self.tray_icon.isVisible():
            self._error_balloon_shown = True
            self.tray_icon.showMessage('AI Manager + Widget', message, QSystemTrayIcon.MessageIcon.Warning, 6000)


POWER_WARNING_TEXT = '60 seconds — open AI Manager + Widget to cancel'
