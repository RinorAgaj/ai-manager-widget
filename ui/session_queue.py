"""Session Queue UI: your Claude/Codex sessions, and messages scheduled into them.

Top: sessions open in a terminal on this laptop right now ("Online"), then
recent ones that are not open. Click one to see its title and last messages
and to schedule your own message for a time you choose (core/session_queue.py
decides how it is delivered). Below: scheduled messages and their outcomes.
The same panel is a page in AI Manager and a small window opened from the
desktop widget.
"""
import getpass
import os
import time

from core.app_paths import isolated_settings
from PyQt6.QtCore import Qt, QTimer, QSettings, pyqtSignal
from PyQt6.QtGui import QCursor, QGuiApplication
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                             QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                             QSplitter, QVBoxLayout, QWidget, QAbstractItemView)

from core import jobs as J, launch, session_queue as Q
from core.config import CLAUDE_COLOR, CODEX_PROVIDER_COLOR, PROVIDER_CLAUDE, SESSION_ACCOUNTS, CLAUDE_KEY, \
    profile_display_name, load_settings, update_settings
from ui.components import run_async
from ui.jobs_panel import JobsPanel
from ui.styles import DARK_STYLESHEET
from ui.when_picker import WhenPicker

GREEN, AMBER, GREY = '#a6e3a1', '#f9e2af', '#6c7086'
AUTO_REFRESH_MS = 30000

QUEUE_STYLE = """
QFrame#QueueCard { background: #1e1e2e; border: 1px solid #313244; border-radius: 8px; }
QFrame#QueueCard:hover { border-color: #89b4fa; background: #24273a; }
QFrame#QueueCard QLabel { background: transparent; border: none; }
QLabel#QueueTitle { font-size: 13px; font-weight: 700; color: #cdd6f4; }
QLabel#QueueMeta { font-size: 11px; color: #9399b2; }
QLabel#QueueHeader { font-size: 11px; font-weight: 800; color: #89b4fa; letter-spacing: 0.8px; }
QLabel#QueueBadge { background: #313244; color: #f9e2af; border-radius: 6px; padding: 1px 7px; font-size: 11px; }
QLabel#LimitBadge { background: #45273a; color: #f38ba8; border-radius: 6px; padding: 1px 7px; font-size: 11px;
 font-weight: 700; }
QLabel#ResetBadge { background: #3b3a2a; color: #f9e2af; border-radius: 6px; padding: 1px 7px; font-size: 11px; }
QFrame#QueueCard QPushButton { padding: 3px 10px; font-size: 11px; }
QListWidget#QueueList { background: transparent; border: none; outline: none; }
QListWidget#QueueList::item { border: none; padding: 0; margin: 0; }
QListWidget#QueueList::item:selected, QListWidget#QueueList::item:hover { background: transparent; }
QFrame#Bubble { background: #181825; border: 1px solid #313244; border-radius: 8px; }
QFrame#Bubble QLabel { background: transparent; border: none; }
QLabel#BubbleWho { font-size: 11px; font-weight: 700; }
QLabel#BubbleText { color: #cdd6f4; font-size: 12px; }
QLabel#DialogTitle { font-size: 17px; font-weight: 800; color: #cdd6f4; }
"""


def provider_color(session) -> str:
    return CLAUDE_COLOR if session.provider == PROVIDER_CLAUDE else CODEX_PROVIDER_COLOR


def status_of(session, details=None) -> tuple:
    """(dot color, short status) for a session."""
    if not session.online:
        return GREY, 'not open'
    if session.background:
        return AMBER, 'background session'
    if session.provider == PROVIDER_CLAUDE:
        return (AMBER, 'working') if session.status == 'busy' else (GREEN, 'open · idle')
    if details is not None and details.get('working'):
        return AMBER, 'open · working'
    return GREEN, 'open'


def _label(text='', name='', wrap=False):
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


def preset_messages() -> list:
    """Saved messages (shared with Agent Control's prompt presets)."""
    return [p for p in (load_settings().get('prompt_presets') or ['Continue']) if isinstance(p, str) and p.strip()]


def save_presets(presets: list) -> None:
    try:
        update_settings(lambda s: s.__setitem__('prompt_presets', presets[:30]))
    except OSError:
        pass


class PresetRow(QWidget):
    """Saved messages: pick one to put it in the message box; save or forget the current text."""

    def __init__(self, editor, parent=None):
        super().__init__(parent)
        self.editor = editor
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.combo = QComboBox()
        self.combo.setMinimumWidth(260)
        self.combo.activated.connect(self._insert)
        save = QPushButton('Save message')
        save.setToolTip('Keep the text above as a saved message')
        save.clicked.connect(self._save)
        forget = QPushButton('Forget')
        forget.setToolTip('Remove the selected saved message')
        forget.clicked.connect(self._forget)
        lay.addWidget(_label('Saved:'))
        lay.addWidget(self.combo, 1)
        lay.addWidget(save)
        lay.addWidget(forget)
        self.fill()

    def fill(self):
        self.combo.clear()
        self.combo.addItem('Choose a saved message…', None)
        for text in preset_messages():
            first = ' '.join(text.split())
            self.combo.addItem(first if len(first) <= 70 else first[:69] + '…', text)

    def _insert(self, index):
        text = self.combo.itemData(index)
        if text:
            self.editor.setPlainText(text)
            self.editor.setFocus()

    def _save(self):
        text = self.editor.toPlainText().strip()
        if text:
            save_presets([text] + [p for p in preset_messages() if p != text])
            self.fill()

    def _forget(self):
        text = self.combo.currentData()
        if text:
            save_presets([p for p in preset_messages() if p != text])
            self.fill()


def continue_settings() -> tuple:
    settings = load_settings()
    text = str(settings.get('continue_message') or 'Continue').strip() or 'Continue'
    try:
        offset = int(settings.get('continue_offset_min') or Q.CONTINUE_DEFAULT_OFFSET)
    except (TypeError, ValueError):
        offset = Q.CONTINUE_DEFAULT_OFFSET
    return text, max(Q.CONTINUE_MIN_OFFSET, offset)


def _full_access_note(session) -> str:
    return (f'Full access for a resumed session (as it last ran) confirmed by {getpass.getuser()} at '
            f'{J.format_local(time.time())}') if session.permission in launch.DANGEROUS_PERMISSIONS else ''


def plan_continue(sessions, usage) -> list:
    """[(session, due epoch, why)] for sessions stopped at a usage limit; raises ValueError per unknown reset."""
    text, offset = continue_settings()
    plans = []
    for session in sessions:
        quota = usage.latest.get(session.account) if usage is not None else None
        due, why = Q.continue_due(session.limit or {}, quota, offset)
        plans.append((session, due, why))
    return plans


def continue_at_reset(parent, automation, usage, sessions) -> list:
    """One confirmation, then "Continue" for each session 2+ minutes after its reset.

    Open sessions get it as usual (codex queue / typed); a session that is
    closed by then is resumed in a new terminal with the permissions it last
    ran with. Returns the scheduled jobs."""
    sessions = [s for s in sessions if s.limit]
    if not sessions:
        return []
    text, offset = continue_settings()
    try:
        plans = plan_continue(sessions, usage)
    except ValueError as error:
        QMessageBox.warning(parent, 'Continue at reset', str(error))
        return []
    lines = [f'Send "{text}" at {offset} min after each reset:', '']
    for session, due, why in plans:
        lines.append(f'•  {session.account_label} · {session.title[:60]}\n     {J.format_local(due)}  ({why})')
        pending = automation.pending_messages(session.provider, session.account, session.session_id)
        if pending:
            lines.append(f'     already scheduled: {pending[0].local_text}')
    lines += ['', 'An open session gets it right away at that time; a closed one is resumed in a new terminal with '
              'the permissions it last ran with.']
    box = QMessageBox(QMessageBox.Icon.Question, 'Continue at reset', '\n'.join(lines), parent=parent)
    schedule = box.addButton('Schedule', QMessageBox.ButtonRole.AcceptRole)
    edit = box.addButton('Edit first…', QMessageBox.ButtonRole.ActionRole) if len(plans) == 1 else None
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(schedule)
    box.exec()
    if edit is not None and box.clickedButton() is edit:
        session, _due, _why = plans[0]
        dialog = ScheduleMessageDialog(session, automation, usage, parent)
        dialog.message.setPlainText(text)
        dialog.when.reset.setChecked(True)
        dialog.when.set_account(session.account)
        dialog.when.window.setCurrentIndex(max(0, dialog.when.window.findData(session.limit.get('window') or 'five')))
        dialog.when.offset.setValue(offset)
        dialog.exec()
        return [dialog.job] if dialog.job is not None else []
    if box.clickedButton() is not schedule:
        return []
    if any(s.permission in launch.DANGEROUS_PERMISSIONS for s in sessions):
        from ui.setup import ask
        if not ask(parent,'Full access', 'Allow unattended full access for resumed sessions previously using it?'):
            return []
    jobs = []
    for session, due, _why in plans:
        try:
            jobs.append(automation.schedule_message(session.to_payload(), text, {'mode': 'epoch', 'epoch': due},
                                                    if_closed='resume', permission=session.permission,
                                                    confirmation=_full_access_note(session)))
        except ValueError as error:
            QMessageBox.warning(parent, 'Continue at reset', f'{session.title[:60]}: {error}')
    return jobs


class SessionCard(QFrame):
    """One conversation in the list (two lines; the whole card is clickable)."""

    activated = pyqtSignal(object)
    continue_requested = pyqtSignal(object)
    selection_changed = pyqtSignal()

    def __init__(self, session, pending=0, parent=None, selectable=False, selected=False):
        super().__init__(parent)
        self.session = session
        self.setObjectName('QueueCard')
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)
        self.check = None
        if selectable:
            self.check = QCheckBox()
            self.check.setChecked(selected)
            self.check.toggled.connect(lambda _c: self.selection_changed.emit())
            lay.addWidget(self.check, 0, Qt.AlignmentFlag.AlignVCenter)
        color, status = status_of(session)
        dot = _label('●')
        dot.setStyleSheet(f'color: {color}; font-size: 14px;')
        dot.setToolTip(status)
        lay.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
        body = QVBoxLayout()
        body.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(8)
        chip = _label(session.account_label)
        chip.setStyleSheet(f'color: {provider_color(session)}; font-weight: 700; font-size: 11px;')
        top.addWidget(chip)
        self.title = _label(session.title, 'QueueTitle')
        self.title.setToolTip(session.title)
        self.title.setMinimumWidth(80)
        top.addWidget(self.title, 1)
        if session.limit:
            reset = session.limit.get('resets_at')
            over = bool(reset) and reset <= time.time()
            limit_badge = _label(('↺ ' if over else '⛔ ') + Q.limit_text(session.limit),
                                 'ResetBadge' if over else 'LimitBadge')
            limit_badge.setToolTip('This session stopped at its usage limit. Continue at reset sends your '
                                   'Continue message a few minutes after the reset.')
            top.addWidget(limit_badge)
        if pending:
            badge = _label(f'⏰ {pending} scheduled', 'QueueBadge')
            top.addWidget(badge)
        body.addLayout(top)
        folder = os.path.basename(session.cwd.rstrip('\\/')) or session.cwd or '—'
        parts = [status, folder]
        if session.online:
            parts.append(session.host or 'terminal')
        parts.append(Q.ago(session.updated))
        meta = _label(' · '.join(parts), 'QueueMeta')
        meta.setToolTip(f'{session.cwd}\n{session.session_id}')
        body.addWidget(meta)
        lay.addLayout(body, 1)
        if session.limit and not pending:
            cont = QPushButton('Continue at reset')
            cont.setObjectName('PrimaryButton')
            cont.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            cont.clicked.connect(lambda: self.continue_requested.emit(self.session))
            lay.addWidget(cont)
        arrow = _label('›')
        arrow.setStyleSheet('color: #6c7086; font-size: 18px;')
        lay.addWidget(arrow)

    def resizeEvent(self, event):  # noqa: N802 - keep a long title on one elided line
        super().resizeEvent(event)
        metrics = self.title.fontMetrics()
        self.title.setText(metrics.elidedText(self.session.title, Qt.TextElideMode.ElideRight,
                                              max(60, self.title.width())))

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            if self.check is not None:
                self.check.toggle()          # select mode: the card toggles its checkbox
            else:
                self.activated.emit(self.session)
        super().mouseReleaseEvent(event)


class SessionQueuePanel(QWidget):
    """Sessions (online first, then recent) + scheduled messages."""

    status = pyqtSignal(str)

    def __init__(self, automation, usage, parent=None):
        super().__init__(parent)
        self.automation, self.usage = automation, usage
        self.setStyleSheet(QUEUE_STYLE)
        self.online, self.recent, self.errors = [], [], []
        self.loaded_at = 0.0
        self._loading = False
        self._selected = set()           # session keys ticked in select mode
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 14)
        root.setSpacing(10)
        head = QHBoxLayout()
        title = _label('Session Queue', 'PageTitle')
        head.addWidget(title)
        head.addStretch()
        self.updated = _label('', 'MutedText')
        self.updated.setMinimumWidth(230)
        self.updated.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.updated)
        self.refresh_button = QPushButton('⟳  Refresh')
        self.refresh_button.setObjectName('PrimaryButton')
        self.refresh_button.clicked.connect(self.refresh)
        head.addWidget(self.refresh_button)
        root.addLayout(head)
        root.addWidget(_label('Pick a conversation, type your message and choose when it is sent — to an open '
                              'terminal session it arrives exactly as if you typed it; a closed one is resumed '
                              'with it. Open sessions are listed first.', 'MutedText', wrap=True))
        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('Search title, folder or account…')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.render)
        self.filter = QComboBox()
        self.filter.addItem('All accounts', '')
        for key in SESSION_ACCOUNTS:
            self.filter.addItem(profile_display_name(key) if key == CLAUDE_KEY else 'Codex · ' + profile_display_name(key), key)
        self.filter.currentIndexChanged.connect(self.render)
        bar.addWidget(self.search, 1)
        bar.addWidget(self.filter)
        self.select_button = QPushButton('Select…')
        self.select_button.setCheckable(True)
        self.select_button.setToolTip('Tick several sessions and send them one message')
        self.select_button.toggled.connect(self._select_mode)
        bar.addWidget(self.select_button)
        root.addLayout(bar)
        actions = QHBoxLayout()
        self.continue_all = QPushButton('')
        self.continue_all.setObjectName('PrimaryButton')
        self.continue_all.setToolTip('Every listed session that stopped at a usage limit gets your Continue '
                                     'message a few minutes after its reset')
        self.continue_all.clicked.connect(self._continue_all)
        self.message_selected = QPushButton('')
        self.message_selected.setObjectName('PrimaryButton')
        self.message_selected.clicked.connect(self._message_selected)
        actions.addWidget(self.continue_all)
        actions.addWidget(self.message_selected)
        actions.addStretch()
        root.addLayout(actions)
        self.list = QListWidget()
        self.list.setObjectName('QueueList')
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setSpacing(3)
        self.jobs = JobsPanel(automation, {J.KIND_MESSAGE}, 'Scheduled messages',
                              'Pending messages and what happened to sent ones. Double-click for details.')
        self.jobs.status.connect(self.status.emit)
        self.jobs.duplicate_btn.hide()                  # duplicating is for agent jobs
        self.jobs.jobs_table.setMinimumHeight(110)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.list)
        split.addWidget(self.jobs)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setChildrenCollapsible(False)
        split.setSizes([620, 330])
        root.addWidget(split, 1)
        automation.jobs_changed.connect(self._jobs_changed)
        self._badges = {}
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.isVisible() and self.refresh())
        self.timer.start(AUTO_REFRESH_MS)
        self.render()

    # ------------------------------------------------------------ data
    def refresh(self):
        if self._loading:
            return
        self._loading = True
        self.refresh_button.setEnabled(False)
        self.updated.setText('Looking for sessions…')
        run_async(self, Q.discover, self._loaded, self._failed)

    def _loaded(self, result):
        self._loading = False
        self.refresh_button.setEnabled(True)
        self.online, self.recent, self.errors = result
        self.loaded_at = time.time()
        self.updated.setText(f"{len(self.online)} open · updated {time.strftime('%H:%M:%S')}")
        self.render()

    def _failed(self, error):
        self._loading = False
        self.refresh_button.setEnabled(True)
        self.updated.setText(f'Could not list sessions: {error}')

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if time.time() - self.loaded_at > 10:
            QTimer.singleShot(0, self.refresh)

    def _pending_counts(self) -> dict:
        counts = {}
        for job in self.automation.store.list({J.SCHEDULED} | J.REVIEW_STATES, {J.KIND_MESSAGE}):
            counts[job.session_ref] = counts.get(job.session_ref, 0) + 1
        return counts

    def _jobs_changed(self):
        counts = self._pending_counts()
        if counts != self._badges:
            self.render()

    # ----------------------------------------------------------- render
    def _matches(self, session) -> bool:
        account = self.filter.currentData()
        if account and session.account != account:
            return False
        words = self.search.text().lower().split()
        hay = f'{session.title} {session.cwd} {session.account_label} {session.session_id}'.lower()
        return all(w in hay for w in words)

    def _select_mode(self, on):
        if not on:
            self._selected.clear()
        self.render()

    def _selection_changed(self):
        self._selected = {card.session.key for card in self._cards() if card.check and card.check.isChecked()}
        self._update_actions()

    def _cards(self):
        for i in range(self.list.count()):
            widget = self.list.itemWidget(self.list.item(i))
            if isinstance(widget, SessionCard):
                yield widget

    def _update_actions(self):
        limited = [s for s in self.online + self.recent if s.limit and self._matches(s)
                   and not self._badges.get(f'{s.provider}:{s.account}:{s.session_id}')]
        self.continue_all.setText(f'Continue all at reset ({len(limited)})')
        self.continue_all.setVisible(len(limited) > 1)
        count = len(self._selected)
        self.message_selected.setText(f'Message {count} selected…')
        self.message_selected.setVisible(self.select_button.isChecked())
        self.message_selected.setEnabled(count > 0)

    def _continue_all(self):
        sessions = [s for s in self.online + self.recent if s.limit and self._matches(s)
                    and not self._badges.get(f'{s.provider}:{s.account}:{s.session_id}')]
        jobs = continue_at_reset(self, self.automation, self.usage, sessions)
        if jobs:
            self.status.emit(f'Continue scheduled for {len(jobs)} session(s).')
            self.render()

    def continue_session(self, session):
        jobs = continue_at_reset(self, self.automation, self.usage, [session])
        if jobs:
            self.status.emit(f'Continue scheduled — {jobs[0].local_text}')
            self.render()

    def _message_selected(self):
        sessions = [s for s in self.online + self.recent if s.key in self._selected]
        if not sessions:
            return
        dialog = MultiMessageDialog(sessions, self.automation, self.usage, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.jobs:
            self.status.emit(f'Message scheduled for {len(dialog.jobs)} session(s).')
            self.select_button.setChecked(False)
            self.render()

    def render(self, *_):
        self._badges = self._pending_counts()
        scroll = self.list.verticalScrollBar().value()
        self.list.clear()
        online = [s for s in self.online if self._matches(s)]
        recent = [s for s in self.recent if self._matches(s)]
        if not self.loaded_at:
            self._header('Looking for your sessions…')
        else:
            self._header(f'ONLINE ON THIS LAPTOP · {len(online)}')
            if not online:
                self._note('No Claude or Codex session is open in a terminal right now.')
            for session in online:
                self._card(session)
            self._header(f'RECENT — NOT OPEN · {len(recent)}')
            if not recent:
                self._note('No recent sessions match.' if self.search.text() or self.filter.currentData() else
                           'No recent sessions found.')
            for session in recent:
                self._card(session)
            for error in self.errors:
                self._note(error, warn=True)
        self.list.verticalScrollBar().setValue(scroll)
        self._update_actions()

    def _header(self, text):
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        label = _label(text, 'QueueHeader')
        label.setContentsMargins(2, 10, 2, 2)
        item.setSizeHint(label.sizeHint())
        self.list.addItem(item)
        self.list.setItemWidget(item, label)

    def _note(self, text, warn=False):
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        label = _label(text, 'WarningText' if warn else 'MutedText', wrap=True)
        label.setContentsMargins(4, 2, 4, 6)
        item.setSizeHint(label.sizeHint())
        self.list.addItem(item)
        self.list.setItemWidget(item, label)

    def _card(self, session):
        ref = f'{session.provider}:{session.account}:{session.session_id}'
        card = SessionCard(session, self._badges.get(ref, 0), selectable=self.select_button.isChecked(),
                           selected=session.key in self._selected)
        card.activated.connect(self.open_session)
        card.continue_requested.connect(self.continue_session)
        card.selection_changed.connect(self._selection_changed)
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setSizeHint(card.sizeHint())
        self.list.addItem(item)
        self.list.setItemWidget(item, card)

    # ----------------------------------------------------------- dialog
    def open_session(self, session):
        dialog = ScheduleMessageDialog(session, self.automation, self.usage, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.job is not None:
            self.status.emit(f'Message scheduled — {dialog.job.local_text}' if dialog.job.mode != 'now'
                             else 'Message is being sent now.')
            self.render()


class _Bubble(QFrame):
    def __init__(self, who, color, parent=None):
        super().__init__(parent)
        self.setObjectName('Bubble')
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 10)
        lay.setSpacing(4)
        self.who = _label(who, 'BubbleWho')
        self.who.setStyleSheet(f'color: {color};')
        lay.addWidget(self.who)
        self.text = _label('Loading…', 'BubbleText', wrap=True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self.text)
        scroll.setMaximumHeight(104)
        scroll.setStyleSheet('QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }')
        lay.addWidget(scroll)

    def set(self, who, text, empty='—'):
        self.who.setText(who)
        self.text.setText(text or empty)


class ScheduleMessageDialog(QDialog):
    """Session details + last messages + your message + when + delivery."""

    def __init__(self, session, automation, usage, parent=None):
        super().__init__(parent)
        self.session, self.automation, self.usage = session, automation, usage
        self.job = None
        self.details = None
        self.setWindowTitle('Schedule a message — AI Manager + Widget')
        self.setModal(True)
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        height = min(860, (screen.availableGeometry().height() - 60) if screen else 860)
        self.resize(780, max(560, height))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        lay = QVBoxLayout(content)
        lay.setContentsMargins(22, 18, 22, 12)
        lay.setSpacing(10)

        # ---- who
        top = QHBoxLayout()
        chip = _label(session.account_label)
        chip.setStyleSheet(f'color: {provider_color(session)}; font-weight: 800;')
        top.addWidget(chip)
        color, status = status_of(session)
        self.status_label = _label(f'●  {self._status_text(status)}')
        self.status_label.setStyleSheet(f'color: {color}; font-weight: 600;')
        top.addWidget(self.status_label)
        top.addStretch()
        lay.addLayout(top)
        title = _label(session.title, 'DialogTitle', wrap=True)
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(title)
        ids = QHBoxLayout()
        where = _label(f'{session.cwd or "folder unknown"}  ·  {session.session_id}', 'MutedText', wrap=True)
        where.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        ids.addWidget(where, 1)
        copy = QPushButton('Copy id')
        copy.clicked.connect(lambda: QApplication.clipboard().setText(session.session_id))
        ids.addWidget(copy)
        lay.addLayout(ids)

        # ---- last messages
        lay.addWidget(_label('LAST MESSAGES', 'SectionTitle'))
        self.you = _Bubble('You', '#89b4fa')
        agent = 'Claude' if session.provider == PROVIDER_CLAUDE else 'Codex'
        self.reply = _Bubble(agent, provider_color(session))
        lay.addWidget(self.you)
        lay.addWidget(self.reply)
        self.session_note = _label('', 'WarningText', wrap=True)
        self.session_note.hide()
        lay.addWidget(self.session_note)

        # ---- message
        lay.addWidget(_label('YOUR MESSAGE', 'SectionTitle'))
        self.message = QPlainTextEdit()
        self.message.setPlaceholderText('Type it exactly as you would in the terminal — it is sent as your own message.')
        self.message.setMinimumHeight(84)
        self.message.setMaximumHeight(130)
        self.message.textChanged.connect(self._refresh)
        lay.addWidget(self.message)
        self.presets = PresetRow(self.message)
        lay.addWidget(self.presets)
        self.enter_only = QCheckBox('Only press Enter (sends whatever is already typed in that terminal)')
        self.enter_only.toggled.connect(self._refresh)
        lay.addWidget(self.enter_only)

        # ---- when
        lay.addWidget(_label('WHEN', 'SectionTitle'))
        self.when = WhenPicker(allow_now=True, default_minutes=load_settings()['default_minutes'], default_time='08:00', usage=usage,
                               account=session.account, vertical=True)
        self.when.after.setChecked(True)           # scheduling is the point; "Now" is one click away
        self.when.changed.connect(self._refresh)
        lay.addWidget(self.when)
        self.awake = QHBoxLayout()
        self.awake_label = _label('', 'WarningText', wrap=True)
        self.awake_button = QPushButton('Turn on Keep Active')
        self.awake_button.clicked.connect(self._keep_active)
        self.awake.addWidget(self.awake_label, 1)
        self.awake.addWidget(self.awake_button)
        lay.addLayout(self.awake)

        # ---- delivery
        lay.addWidget(_label('HOW IT IS SENT', 'SectionTitle'))
        self.how = _label('', 'OkText', wrap=True)
        lay.addWidget(self.how)
        closed = QHBoxLayout()
        self.closed_label = _label('If the session is closed by then:')
        self.if_closed = QComboBox()
        self.if_closed.addItem('Resume it in a new terminal with this message', 'resume')
        self.if_closed.addItem("Don't send it; wait for my approval", 'hold')
        self.if_closed.currentIndexChanged.connect(self._refresh)
        closed.addWidget(self.closed_label)
        closed.addWidget(self.if_closed, 1)
        lay.addLayout(closed)
        perm = QHBoxLayout()
        self.perm_label = _label('Permissions when resumed:')
        self.permission = QComboBox()
        self.permission.currentIndexChanged.connect(self._refresh)
        perm.addWidget(self.perm_label)
        perm.addWidget(self.permission, 1)
        lay.addLayout(perm)
        self.warning = _label('', 'WarningText', wrap=True)
        lay.addWidget(self.warning)
        self._fill_permissions()

        # ---- already scheduled
        self.pending_holder = QVBoxLayout()
        self.pending_widget = None
        lay.addLayout(self.pending_holder)
        lay.addStretch()

        buttons = QHBoxLayout()
        buttons.setContentsMargins(22, 8, 22, 14)
        self.summary = _label('', 'MutedText')
        buttons.addWidget(self.summary, 1)
        cancel = QPushButton('Close')
        cancel.clicked.connect(self.reject)
        self.schedule_button = QPushButton('Schedule message')
        self.schedule_button.setObjectName('PrimaryButton')
        self.schedule_button.setDefault(True)
        self.schedule_button.clicked.connect(self._schedule)
        buttons.addWidget(cancel)
        buttons.addWidget(self.schedule_button)
        outer.addLayout(buttons)

        self._show_pending()
        self._refresh()
        run_async(self, lambda: Q.last_messages(session), self._details_loaded,
                  lambda err: self._details_loaded({'error': err}))
        QTimer.singleShot(0, self.message.setFocus)

    # ------------------------------------------------------------ helpers
    def _status_text(self, status):
        s = self.session
        if s.online:
            return f'{status.capitalize()} in {s.host or "a terminal"} (pid {s.pid})'
        return f'Not open · last active {Q.ago(s.updated)}'

    def _fill_permissions(self):
        perms = launch.CLAUDE_PERMISSIONS if self.session.provider == PROVIDER_CLAUDE else launch.CODEX_PERMISSIONS
        current = self.permission.currentData() or self.session.permission
        self.permission.blockSignals(True)
        self.permission.clear()
        for value, (label, _args) in perms.items():
            suffix = '   (as it last ran)' if value == self.session.permission else ''
            self.permission.addItem(label + suffix, value)
        index = self.permission.findData(current)
        self.permission.setCurrentIndex(max(0, index))
        self.permission.blockSignals(False)

    def _details_loaded(self, details):
        self.details = details or {}
        who = 'Claude' if self.session.provider == PROVIDER_CLAUDE else 'Codex'
        user_at = Q.ago(Q.parse_time(self.details.get('user_at'))) if self.details.get('user_at') else ''
        reply_at = Q.ago(Q.parse_time(self.details.get('assistant_at'))) if self.details.get('assistant_at') else ''
        self.you.set('You' + (f'  ·  {user_at}' if user_at else ''), self.details.get('user'))
        self.reply.set(who + (f'  ·  {reply_at}' if reply_at else ''), self.details.get('assistant'))
        notes = []
        if self.details.get('error'):
            notes.append('Last status: ' + self.details['error'])
        if self.session.online:
            color, status = status_of(self.session, self.details)
            self.status_label.setText(f'●  {self._status_text(status)}')
            self.status_label.setStyleSheet(f'color: {color}; font-weight: 600;')
        self.session_note.setText('\n'.join(notes))
        self.session_note.setVisible(bool(notes))
        self._fill_permissions()        # Claude: the permission mode is read from the transcript
        self._refresh()

    def _show_pending(self):
        if self.pending_widget is not None:
            self.pending_holder.removeWidget(self.pending_widget)
            self.pending_widget.deleteLater()
            self.pending_widget = None
        jobs = self.automation.pending_messages(self.session.provider, self.session.account, self.session.session_id)
        if not jobs:
            return
        self.pending_widget = QWidget()
        box = QVBoxLayout(self.pending_widget)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(_label('ALREADY SCHEDULED FOR THIS SESSION', 'SectionTitle'))
        for job in jobs:
            row = QHBoxLayout()
            text = job.payload.get('message') or '(press Enter only)'
            label = _label(f'{job.local_text}  —  {" ".join(text.split())[:90]}'
                           + ('' if job.state == J.SCHEDULED else f'   [{job.state}]'), 'MutedText')
            label.setToolTip(text)
            cancel = QPushButton('Cancel')
            cancel.clicked.connect(lambda _c=False, jid=job.id: self._cancel(jid))
            row.addWidget(label, 1)
            row.addWidget(cancel)
            box.addLayout(row)
        self.pending_holder.addWidget(self.pending_widget)

    def _cancel(self, job_id):
        self.automation.cancel(job_id)
        self._show_pending()

    def _keep_active(self):
        try:
            self.automation.keep_start(False)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'Keep Active', str(error))
        self._refresh()

    def _refresh(self, *_):
        s = self.session
        enter_only = self.enter_only.isChecked()
        can_type = s.online and s.console
        self.enter_only.setEnabled(can_type or enter_only)
        self.message.setEnabled(not enter_only)
        resume_possible = not enter_only
        for w in (self.closed_label, self.if_closed):
            w.setVisible(resume_possible)
        show_perm = resume_possible and self.if_closed.currentData() == 'resume'
        for w in (self.perm_label, self.permission):
            w.setVisible(show_perm)
        how = Q.delivery_text(s, enter_only, self.if_closed.currentData())
        if s.online and not enter_only:
            how += ' The message is sent as yours; no extra instructions are added.'
        self.how.setText(how)
        self.summary.setText('Delivery: ' + self._short_delivery(enter_only))
        warnings = []
        if show_perm and self.permission.currentData() in launch.DANGEROUS_PERMISSIONS:
            warnings.append('If it has to be resumed, it runs with FULL ACCESS (no permission prompts), '
                            'as you chose here.')
        if show_perm and not s.online:
            warnings += self._trust_warning()
        text = self.message.toPlainText()
        if not enter_only and show_perm and text.lstrip().startswith('-'):
            warnings.append('A message for a resumed session may not start with "-".')
        self.warning.setText('\n'.join(warnings))
        self.warning.setVisible(bool(warnings))
        try:
            due = self.when.fire_time()
        except ValueError:
            due = None
        keep = self.automation.keep_state().get('phase') in ('Active', 'Paused')
        hint = Q.keep_awake_hint(due, keep, self.automation.prevent_sleep.active) if due else ''
        self.awake_label.setText(hint)
        self.awake_label.setVisible(bool(hint))
        self.awake_button.setVisible(bool(hint))
        now = self.when.value()['mode'] == 'now'
        self.schedule_button.setText(('Press Enter now' if enter_only else 'Send now') if now else
                                     ('Schedule Enter' if enter_only else 'Schedule message'))

    def _short_delivery(self, enter_only):
        s = self.session
        closed = ('resumes it in a new terminal' if self.if_closed.currentData() == 'resume'
                  else 'waits for your approval')
        if enter_only:
            return 'presses Enter in the open terminal' if s.online else 'needs the session open'
        if s.online and s.provider != PROVIDER_CLAUDE:
            return f'codex queue into the open session (if closed by then: {closed})'
        if s.online:
            return f'typed into the open terminal (if closed by then: {closed})'
        return 'not open — ' + closed

    def _trust_warning(self):
        s = self.session
        if not s.cwd or not os.path.isdir(s.cwd):
            return ['The session folder no longer exists; restore the folder before resuming.']
        try:
            if s.provider == PROVIDER_CLAUDE:
                trusted = launch._claude_trusted(s.cwd)
            else:
                from core.config import PROFILES
                trusted = launch._codex_trusted(PROFILES[s.account].home_dir, s.cwd)
        except (OSError, ValueError, KeyError):
            trusted = None
        if trusted is False:
            return ['This folder is not marked as trusted, so a resumed session may first ask "Do you trust this '
                    'folder?" and wait for you.']
        return []

    def _schedule(self):
        s = self.session
        enter_only = self.enter_only.isChecked()
        text = self.message.toPlainText()
        if not enter_only and not text.strip():
            QMessageBox.warning(self, 'Session Queue', 'Type a message first (or tick "Only press Enter").')
            return
        try:
            self.when.fire_time()
        except ValueError as error:
            QMessageBox.warning(self, 'Session Queue', str(error))
            return
        permission = self.permission.currentData() or 'default'
        if_closed = self.if_closed.currentData() or 'resume'
        confirmation = ''
        if permission in launch.DANGEROUS_PERMISSIONS and if_closed == 'resume' and not enter_only:
            from ui.setup import ask
            if not ask(self, 'Full access', 'Allow this session to resume unattended with full access, without permission prompts?'):
                return
            confirmation = (f'Full access for a resumed session chosen in Session Queue by '
                            f'{getpass.getuser()} at {J.format_local(time.time())}')
        try:
            self.job = self.automation.schedule_message(s.to_payload(), text, self.when.value(), enter_only,
                                                        if_closed, permission, confirmation)
        except ValueError as error:
            QMessageBox.warning(self, 'Session Queue', str(error))
            return
        self.accept()


class MultiMessageDialog(QDialog):
    """One message for several sessions (Select… in Session Queue): one job each."""

    def __init__(self, sessions, automation, usage, parent=None):
        super().__init__(parent)
        self.sessions, self.automation, self.usage = list(sessions), automation, usage
        self.jobs = []
        self.setWindowTitle(f'Message {len(self.sessions)} sessions — AI Manager + Widget')
        self.resize(720, 640)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 14)
        lay.setSpacing(10)
        lay.addWidget(_label(f'{len(self.sessions)} sessions', 'DialogTitle'))
        listing = QLabel('\n'.join(f'●  {s.account_label} · {s.title[:70]}  —  '
                                   f'{"open" if s.online else "not open"}' for s in self.sessions))
        listing.setObjectName('MutedText')
        listing.setTextFormat(Qt.TextFormat.PlainText)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(listing)
        scroll.setMaximumHeight(130)
        lay.addWidget(scroll)
        lay.addWidget(_label('YOUR MESSAGE', 'SectionTitle'))
        self.message = QPlainTextEdit()
        self.message.setPlaceholderText('Sent to each session as your own message.')
        self.message.setMinimumHeight(84)
        self.message.setMaximumHeight(130)
        lay.addWidget(self.message)
        lay.addWidget(PresetRow(self.message))
        self.enter_only = QCheckBox('Only press Enter in each (all must be open in a terminal)')
        self.enter_only.setEnabled(all(s.online and s.console for s in self.sessions))
        self.enter_only.toggled.connect(lambda on: self.message.setEnabled(not on))
        lay.addWidget(self.enter_only)
        lay.addWidget(_label('WHEN', 'SectionTitle'))
        self.when = WhenPicker(allow_now=True, default_minutes=load_settings()['default_minutes'], default_time='08:00', vertical=True)
        self.when.after.setChecked(True)
        lay.addWidget(self.when)
        closed = QHBoxLayout()
        closed.addWidget(_label('If a session is closed by then:'))
        self.if_closed = QComboBox()
        self.if_closed.addItem('Resume it in a new terminal with this message (permissions as it last ran)', 'resume')
        self.if_closed.addItem("Don't send it; wait for my approval", 'hold')
        closed.addWidget(self.if_closed, 1)
        lay.addLayout(closed)
        lay.addStretch()
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('Close')
        cancel.clicked.connect(self.reject)
        ok = QPushButton(f'Schedule for {len(self.sessions)}')
        ok.setObjectName('PrimaryButton')
        ok.clicked.connect(self._schedule)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        lay.addLayout(buttons)

    def _schedule(self):
        enter_only = self.enter_only.isChecked()
        text = self.message.toPlainText()
        if not enter_only and not text.strip():
            QMessageBox.warning(self, 'Session Queue', 'Type a message first.')
            return
        try:
            self.when.fire_time()
        except ValueError as error:
            QMessageBox.warning(self, 'Session Queue', str(error))
            return
        if not enter_only and self.if_closed.currentData() == 'resume' and any(
                s.permission in launch.DANGEROUS_PERMISSIONS for s in self.sessions):
            from ui.setup import ask
            if not ask(self, 'Confirm full access', 'Allow full access without permission prompts for resumed sessions that previously used it?'):
                return
        failed = []
        for session in self.sessions:
            try:
                self.jobs.append(self.automation.schedule_message(
                    session.to_payload(), text, self.when.value(), enter_only, self.if_closed.currentData(),
                    session.permission, _full_access_note(session)))
            except ValueError as error:
                failed.append(f'{session.title[:50]}: {error}')
        if failed:
            QMessageBox.warning(self, 'Session Queue', 'Not scheduled:\n' + '\n'.join(failed))
        if self.jobs:
            self.accept()


class SessionQueueWindow(QWidget):
    """Standalone Session Queue window (widget button / tray)."""

    def __init__(self, automation, usage):
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle('Session Queue — AI Manager + Widget')
        self.setWindowIcon(QApplication.windowIcon())
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setStyleSheet(DARK_STYLESHEET)
        self.setMinimumSize(560, 480)
        self._settings = isolated_settings(QSettings, 'AIManagerPublic', 'SessionQueue')
        self._placed = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.panel = SessionQueuePanel(automation, usage)
        lay.addWidget(self.panel)
        self.status = _label('', 'MutedText')
        self.status.setContentsMargins(24, 0, 24, 8)
        lay.addWidget(self.status)
        self.panel.status.connect(self.status.setText)

    def open(self):
        if not self._placed:
            self._placed = True
            geometry = self._settings.value('geometry')
            if geometry is None or not self.restoreGeometry(geometry):
                self.resize(860, 820)
                screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
                if screen is not None:
                    area = screen.availableGeometry()
                    self.resize(min(860, area.width() - 40), min(820, area.height() - 40))
                    self.move(area.center().x() - self.width() // 2, area.center().y() - self.height() // 2)
        self.show()
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):  # noqa: N802
        self._settings.setValue('geometry', self.saveGeometry())
        super().closeEvent(event)
