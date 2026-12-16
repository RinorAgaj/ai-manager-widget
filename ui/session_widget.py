import os
from pathlib import Path
from core.app_paths import isolated_settings
from PyQt6.QtCore import (Qt, pyqtSignal, QThread, QTimer, QSettings, QAbstractTableModel,
                          QSortFilterProxyModel, QModelIndex, QRect)
from PyQt6.QtGui import QColor, QPen, QKeySequence, QShortcut
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                             QTableView, QHeaderView, QComboBox, QMenu, QMessageBox, QCheckBox,
                             QApplication, QDialog, QDialogButtonBox, QInputDialog, QStyledItemDelegate)
from core.config import (PROFILES, CLAUDE_KEY, CLAUDE_COLOR, CODEX_PROVIDER_COLOR, ACTIVE_CODEX_PROFILES,
                         profile_display_name)
from core.session_indexer import copy_session
from core.session_service import discover_unified
from core.goal_store import inspect_goal
from core.provider_policy import copy_targets
from core.session_transfer import (repair_index, operations, restore_operation,
                                   cleanup_candidates, cleanup_backups)
from core.usage_service import TransferHold

SORT_ROLE = Qt.ItemDataRole.UserRole + 1
PROVIDER_ROLE = Qt.ItemDataRole.UserRole + 2
ACCENT_ROLE = Qt.ItemDataRole.UserRole + 3


def source_label(session) -> str:
    if session.provider != 'codex':
        return profile_display_name(session.profile_key)
    return 'Codex · ' + profile_display_name(session.profile_key)


class TaskWorker(QThread):
    result_ready = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task

    def run(self):
        try:
            self.result_ready.emit(self.task())
        except Exception as error:
            self.failed.emit(str(error) if isinstance(error, ValueError) else
                             'Operation unavailable. Check file access and retained recovery backups.')


class SessionTableModel(QAbstractTableModel):
    HEADERS = ('Source', 'Conversation', 'Goal / live', 'Session ID', 'Last activity', 'Working directory')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sessions = []
        self.search_text = []

    def set_sessions(self, sessions):
        self.beginResetModel()
        self.sessions = sessions
        self.search_text = [' '.join((s.thread_name, s.session_id, s.cwd, s.profile_key, s.provider,
                                     source_label(s), s.goal_status, s.live_status)).lower() for s in sessions]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.sessions)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]

    @staticmethod
    def _status(session):
        if session.live_status:
            return '● live · ' + session.live_status
        return session.goal_status.replace('_', ' ') or '—'

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        session = self.sessions[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.UserRole:
            return session
        if role == PROVIDER_ROLE:
            return session.provider
        if role == SORT_ROLE:
            return (source_label(session).lower(), session.thread_name.lower(),
                    self._status(session), session.session_id,
                    session.updated_at_dt.timestamp() if session.updated_at_dt else 0,
                    session.cwd.lower())[col]
        if role == Qt.ItemDataRole.DisplayRole:
            title = session.thread_name
            if not session.is_indexed:
                title += '  [Not in index]'
            if session.is_subagent:
                title += '  [Assistant sub-session]'
            if session.is_primer:
                title = '[Window Primer]  ' + title
            return (source_label(session), title, self._status(session), session.session_id[:8] + '…',
                    session.formatted_date(), session.cwd or 'Unknown')[col]
        if role == Qt.ItemDataRole.ForegroundRole and col == 0:
            # Provider identity: orange = Claude, blue = Codex.
            return QColor(CLAUDE_COLOR if session.provider == 'claude' else CODEX_PROVIDER_COLOR)
        if role == ACCENT_ROLE:
            return PROFILES[session.profile_key].color if session.profile_key in PROFILES else ''
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 4:
                return session.activity_tooltip
            if col == 2:
                if session.live_status:
                    return 'Claude Code reports this conversation is open in a running process right now.'
                return 'Saved goal status. Active does not prove that a Codex process is currently working.'
            info = f'{source_label(session)}\n{session.thread_name}\nSession ID: {session.session_id}\n{session.cwd}'
            if not session.is_indexed:
                info += '\nThe conversation file exists, but Codex’s quick session list has no entry. This alone does not indicate damage.'
            if session.warning:
                info += '\n' + session.warning
            return info


class ProviderDelegate(QStyledItemDelegate):
    """Orange outline for Claude rows, blue identity stripe for Codex rows.
    Text in the Source column carries the same information without color."""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        provider = index.data(PROVIDER_ROLE)
        rect = option.rect
        painter.save()
        if provider == 'claude':
            pen = QPen(QColor(CLAUDE_COLOR))
            pen.setWidth(1)
            painter.setPen(pen)
            painter.drawLine(rect.topLeft(), rect.topRight())
            painter.drawLine(rect.bottomLeft(), rect.bottomRight())
            if index.column() == 0:
                painter.fillRect(QRect(rect.left(), rect.top(), 4, rect.height()), QColor(CLAUDE_COLOR))
            if index.column() == index.model().columnCount() - 1:
                painter.drawLine(rect.topRight(), rect.bottomRight())
        elif index.column() == 0:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(CODEX_PROVIDER_COLOR))
            accent = index.data(ACCENT_ROLE)
            if accent:   # small workspace dot; the provider stays blue
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(accent))
                painter.drawEllipse(rect.right() - 12, rect.center().y() - 3, 6, 6)
        painter.restore()


class SessionFilter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.query, self.profile = '', 'ALL'
        self.include_unindexed, self.include_subagents = True, True
        self.include_primer = False
        self.setSortRole(SORT_ROLE)

    def filterAcceptsRow(self, row, parent):
        model = self.sourceModel()
        session = model.sessions[row]
        if self.profile == 'CODEX_ALL':
            source_ok = session.provider == 'codex'
        else:
            source_ok = self.profile == 'ALL' or session.profile_key == self.profile
        return (source_ok and
                (self.include_unindexed or session.is_indexed) and
                (self.include_subagents or not session.is_subagent) and
                (self.include_primer or not session.is_primer) and
                self.query in model.search_text[row])


class SessionExplorerWidget(QWidget):
    status_message_requested = pyqtSignal(str)
    schedule_requested = pyqtSignal(object)

    def __init__(self, parent=None, automation=None):
        super().__init__(parent)
        self.automation = automation
        self.all_sessions = []
        self._workers = []
        self._scan_worker = None
        self._mutating = False
        self._closing = False
        self._settings = isolated_settings(QSettings, 'AIManagerPublic', 'Sessions')
        self._init_ui()
        self.activity_timer = QTimer(self)
        self.activity_timer.timeout.connect(self._refresh_visible)
        self.activity_timer.start(15000)
        self._loaded_once = False
        # The full history scan (hundreds of transcripts) runs the first time
        # Sessions is shown, not at every start of a tray-only app.

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if not self._loaded_once:
            QTimer.singleShot(0, self.refresh_sessions)

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        controls = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText('Search conversations, providers, goals, session IDs or folders…')
        self.search_input.setClearButtonEnabled(True)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(150)
        self._debounce.timeout.connect(self._apply_filter)
        self.search_input.textChanged.connect(lambda: self._debounce.start())
        controls.addWidget(self.search_input, 2)
        self.profile_filter = QComboBox()
        self.profile_filter.addItem('All sources', 'ALL')
        from core.config import ACTIVE_ACCOUNTS
        if CLAUDE_KEY in ACTIVE_ACCOUNTS:
            self.profile_filter.addItem(profile_display_name(CLAUDE_KEY), CLAUDE_KEY)
        from core.config import provider_of
        for key in ACTIVE_ACCOUNTS:
            if provider_of(key) == 'agy':
                self.profile_filter.addItem(profile_display_name(key), key)
        if ACTIVE_CODEX_PROFILES:
            self.profile_filter.addItem('Codex (all profiles)', 'CODEX_ALL')
        for key in ACTIVE_CODEX_PROFILES:
            self.profile_filter.addItem('Codex · ' + profile_display_name(key), key)
        controls.addWidget(self.profile_filter)
        self.unindexed_check = QCheckBox('Sessions missing from index')
        self.unindexed_check.setChecked(self._settings.value('include_unindexed', True, type=bool))
        self.unindexed_check.setToolTip('Show Codex conversation files that have no entry in Codex’s quick session list. No files are changed.')
        controls.addWidget(self.unindexed_check)
        self.subagents_check = QCheckBox('Sub-sessions')
        self.subagents_check.setChecked(self._settings.value('include_subagents', True, type=bool))
        controls.addWidget(self.subagents_check)
        self.primer_check = QCheckBox('Window Primer sessions')
        self.primer_check.setToolTip('Show conversations created by the Window Primer (normally none: primers run '
                                     'without saving a session). Hidden by default.')
        self.primer_check.setChecked(self._settings.value('include_primer', False, type=bool))
        controls.addWidget(self.primer_check)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.clicked.connect(self.refresh_sessions)
        controls.addWidget(self.refresh_btn)
        layout.addLayout(controls)
        self.error_label = QLabel('')
        self.error_label.setObjectName('WarningText')
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.model = SessionTableModel(self)
        self.proxy = SessionFilter(self)
        self.proxy.setSourceModel(self.model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setItemDelegate(ProviderDelegate(self.table))
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.setAlternatingRowColors(True)
        self.table.setDragEnabled(False)
        self.table.setAcceptDrops(False)   # no drag/drop transfer pathway exists
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        for col in (0, 2, 3, 4):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        for col in (1, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        col = self._settings.value('sort_column', 4, type=int)
        desc = self._settings.value('sort_descending', True, type=bool)
        self.table.sortByColumn(col if 0 <= col < 6 else 4,
                                Qt.SortOrder.DescendingOrder if desc else Qt.SortOrder.AscendingOrder)
        header.sortIndicatorChanged.connect(self._save_sort)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.doubleClicked.connect(self._on_resume_clicked)
        for keys, slot in (('Return', self._on_resume_clicked), ('Ctrl+Shift+S', self._on_schedule_clicked)):
            shortcut = QShortcut(QKeySequence(keys), self.table)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(slot)
        layout.addWidget(self.table)
        self.empty_label = QLabel('')
        self.empty_label.setObjectName('MutedText')
        layout.addWidget(self.empty_label)
        actions = QHBoxLayout()
        for attr, label, callback, tip in [
                ('resume_btn', 'Open / Resume', self._on_resume_clicked, 'Reopen this conversation in its own client (Enter).'),
                ('fork_btn', 'Fork', self._on_fork_clicked, 'Start a new conversation branched from this one (native fork).'),
                ('schedule_btn', 'Schedule…', self._on_schedule_clicked, 'Schedule a resume of exactly this conversation (Ctrl+Shift+S).'),
                ('copy_btn', 'Copy to profile…', self._on_copy_button_clicked, 'Codex-to-Codex copy only. Source is preserved.'),
                ('repair_btn', 'Add to index…', self._repair_selected, 'Codex only: add a missing quick-list entry.'),
                ('backup_btn', 'Transfer backups…', self._backup_menu, 'Codex only: restore or clean up copy backups.')]:
            button = QPushButton(label)
            button.setToolTip(tip)
            button.clicked.connect(callback)
            setattr(self, attr, button)
            actions.addWidget(button)
        actions.addStretch()
        self.count_label = QLabel('Scanning…')
        self.count_label.setObjectName('MutedText')
        actions.addWidget(self.count_label)
        layout.addLayout(actions)
        self.profile_filter.currentIndexChanged.connect(self._apply_filter)
        self.unindexed_check.toggled.connect(self._apply_filter)
        self.subagents_check.toggled.connect(self._apply_filter)
        self.primer_check.toggled.connect(self._apply_filter)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._update_buttons())
        self._update_buttons()

    def _update_buttons(self):
        session = self._get_selected_session()
        codex = bool(session and session.provider == 'codex')
        for button in (self.resume_btn, self.fork_btn, self.schedule_btn):
            button.setEnabled(bool(session))
        self.fork_btn.setEnabled(bool(session and session.provider in ('claude','codex')))
        self.copy_btn.setEnabled(codex)
        self.repair_btn.setEnabled(codex and not session.is_indexed)
        self.copy_btn.setToolTip('Codex-to-Codex copy only. Source is preserved.' if session is None or codex else
                                 'Claude conversations cannot be copied, moved or converted to another provider.')

    def _save_sort(self, col, order):
        self._settings.setValue('sort_column', col)
        self._settings.setValue('sort_descending', order == Qt.SortOrder.DescendingOrder)

    def _start_task(self, task, done, mutation=False):
        if self._closing:
            return None
        worker = TaskWorker(task, self)
        self._workers.append(worker)
        if mutation:
            self._mutating = True
            self.setEnabled(False)
        worker.result_ready.connect(done)
        worker.failed.connect(self.status_message_requested.emit)
        def cleanup():
            if worker in self._workers:
                self._workers.remove(worker)
            if mutation:
                self._mutating = False
                self.setEnabled(True)
            if worker is self._scan_worker:
                self._scan_worker = None
                self.refresh_btn.setEnabled(True)
            worker.deleteLater()
        worker.finished.connect(cleanup)
        worker.start()
        return worker

    def refresh_sessions(self):
        if self._scan_worker or self._closing or self._mutating:
            return
        self.refresh_btn.setEnabled(False)
        self.status_message_requested.emit('Scanning conversations in the background…')
        self._scan_worker = self._start_task(lambda: discover_unified(False), self._populate_table)

    def _refresh_visible(self):
        if self.isVisible():
            self.refresh_sessions()

    def _populate_table(self, result):
        if self._closing:
            return
        self._loaded_once = True
        sessions, errors = result if isinstance(result, tuple) else (result, [])
        selected = self._get_selected_session()
        self.all_sessions = sessions
        self.model.set_sessions(sessions)
        self._apply_filter()
        if selected:
            for row in range(self.proxy.rowCount()):
                session = self.proxy.index(row, 0).data(Qt.ItemDataRole.UserRole)
                if session.ref == selected.ref:
                    self.table.selectRow(row)
                    break
        self.error_label.setText('\n'.join(errors))
        self.error_label.setVisible(bool(errors))
        self._update_buttons()
        self.status_message_requested.emit(f'Found {len(sessions)} conversations.' + (f' {len(errors)} source(s) unavailable.' if errors else ''))

    def _apply_filter(self):
        self.proxy.query = self.search_input.text().strip().lower()
        self.proxy.profile = self.profile_filter.currentData() or 'ALL'
        self.proxy.include_unindexed = self.unindexed_check.isChecked()
        self.proxy.include_subagents = self.subagents_check.isChecked()
        self.proxy.include_primer = self.primer_check.isChecked()
        self._settings.setValue('include_primer', self.proxy.include_primer)
        self.proxy.invalidateFilter()
        self._settings.setValue('include_unindexed', self.proxy.include_unindexed)
        self._settings.setValue('include_subagents', self.proxy.include_subagents)
        visible = self.proxy.rowCount()
        hidden = sum(not s.is_indexed and not self.proxy.include_unindexed for s in self.all_sessions)
        self.count_label.setText(f'{visible} of {len(self.all_sessions)} · {hidden} hidden by index filter')
        self.empty_label.setText('No matching conversations. Clear search or enable the session filters above.' if not visible else '')

    def _get_selected_session(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].data(Qt.ItemDataRole.UserRole) if rows else None

    # ------------------------------------------------------------ launches
    def _spec_for(self, session, action):
        from core.launch import LaunchSpec
        cwd = session.cwd if session.cwd and Path(session.cwd).is_dir() else str(Path.home())
        return LaunchSpec(session.provider, session.profile_key, action, session.session_id, cwd)

    def _launch(self, action):
        session = self._get_selected_session()
        if not session:
            return
        from core import launch, live_sessions
        from core.claude_usage import claude_config_dir
        spec = self._spec_for(session, action)
        claude_status = getattr(self.automation, 'claude_status', {}) if self.automation else {}

        def check():
            live_claude = live_sessions.claude_live_sessions(claude_config_dir()) if spec.provider == 'claude' else {}
            codex_live = live_sessions.codex_live_state() if spec.provider == 'codex' and action == 'resume' else None
            return launch.preflight(spec, live_claude, codex_live, claude_status)

        def done(result):
            if result.errors:
                QMessageBox.warning(self, 'Launch not started', result.summary())
                return
            if result.warnings or result.uncertain:
                answer = QMessageBox.question(self, 'Review before launch', launch.describe(spec) + '\n\n' +
                                              result.summary() + '\n\nOpen anyway?',
                                              defaultButton=QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
            try:
                if self.automation:
                    self.automation.launch_now(spec, allow_uncertain=bool(result.uncertain))
                    message = f'Launching {launch.describe(spec)}'
                else:
                    launch.spawn(spec)
                    message = 'Launched ' + launch.describe(spec)
            except Exception as error:  # noqa: BLE001
                QMessageBox.warning(self, 'Launch unavailable', str(error))
                return
            self.status_message_requested.emit(message)
        self.status_message_requested.emit('Checking the session before launch…')
        self._start_task(check, done)

    def _on_resume_clicked(self, *args):
        self._launch('resume')

    def _on_fork_clicked(self):
        self._launch('fork')

    def _on_schedule_clicked(self):
        session = self._get_selected_session()
        if session:
            self.schedule_requested.emit(session)

    # --------------------------------------------------- Codex-only writes
    def _execute_copy(self, session, target_profile, goal_only=False):
        if session.provider != 'codex' or target_profile not in copy_targets(session.provider, session.profile_key):
            QMessageBox.warning(self, 'Copy unavailable', 'Cross-provider copy is not supported.')
            return
        try:
            goal, deferred = inspect_goal(PROFILES[session.profile_key].home_dir, session.session_id)
            destination_goal, _ = inspect_goal(PROFILES[target_profile].home_dir, session.session_id)
        except Exception:
            QMessageBox.warning(self, 'Copy unavailable', 'Goal state could not be inspected. No changes made.')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Repair missing goal' if goal_only else 'Copy conversation')
        layout = QVBoxLayout(dialog)
        header = QLabel(f'Codex · {profile_display_name(session.profile_key)} → Codex · {profile_display_name(target_profile)}\n'
                        f'{session.thread_name}\nSource conversation and goal are preserved.')
        header.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(header)
        include = QCheckBox('Include goal and progress')
        include.setChecked(bool(goal))
        include.setEnabled(bool(goal) and not goal_only)
        layout.addWidget(include)
        if goal:
            budget = 'No token budget' if goal['token_budget'] is None else f"Budget: {goal['token_budget']:,}"
            layout.addWidget(QLabel(f"Status: {goal['status']} · {budget}\nContinuation deferred: {'yes' if deferred else 'no'}"))
            objective = QLabel(goal['objective'])
            objective.setTextFormat(Qt.TextFormat.PlainText)
            objective.setWordWrap(True)
            layout.addWidget(objective)
            layout.addWidget(QLabel(f"Progress: {goal['tokens_used']:,} tokens · {goal['time_used_seconds']:,} seconds"))
        if destination_goal:
            existing = QLabel('Destination goal: ' + destination_goal['objective'] +
                              '\nStatus: ' + destination_goal['status'] +
                              f" · {destination_goal['tokens_used']:,} tokens used")
            existing.setTextFormat(Qt.TextFormat.PlainText)
            existing.setWordWrap(True)
            layout.addWidget(existing)
        layout.addWidget(QLabel('Only the conversation will transfer when goal copying is unchecked.'))
        overwrite = QCheckBox('Allow replacement of a compatible destination conversation or index entry')
        overwrite.setEnabled(not goal_only)
        layout.addWidget(overwrite)
        replace = QCheckBox('Replace the existing destination goal with the source goal')
        replace.setEnabled(bool(destination_goal) and bool(goal) and not goal_only)
        include.toggled.connect(lambda checked: replace.setEnabled(checked and bool(destination_goal) and not goal_only))
        layout.addWidget(replace)
        layout.addWidget(QLabel('Close Codex CLI sessions before copying. Additional or divergent destination history is refused.'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        options = (overwrite.isChecked(), include.isChecked(), replace.isChecked(), goal_only)

        def task():
            with TransferHold():
                return copy_session(session.session_id, session.profile_key, target_profile, *options)
        self._start_task(task, self._copy_done, mutation=True)

    def _copy_done(self, result):
        if self._closing:
            return
        ok, message = result
        self.status_message_requested.emit(message)
        (QMessageBox.information if ok else QMessageBox.warning)(self, 'Copy result', message)
        QTimer.singleShot(100, self.refresh_sessions)

    def _on_copy_button_clicked(self):
        session = self._get_selected_session()
        if not session:
            return
        targets = copy_targets(session.provider, session.profile_key)
        if not targets:
            QMessageBox.information(self, 'Copy unavailable',
                                    'Claude conversations cannot be copied, moved or converted to another provider.')
            return
        menu = QMenu(self)
        for target in targets:
            if target in ACTIVE_CODEX_PROFILES:
                menu.addAction('Copy to Codex · ' + profile_display_name(target),
                               lambda checked=False, t=target: self._execute_copy(session, t))
        menu.exec(self.copy_btn.mapToGlobal(self.copy_btn.rect().bottomLeft()))

    def _repair_selected(self):
        session = self._get_selected_session()
        if not session or session.is_indexed or session.provider != 'codex':
            return
        title, accepted = QInputDialog.getText(self, 'Add to session index',
                                              'Review title. This adds one index entry and backs up the index.',
                                              text=session.thread_name)
        if accepted:
            def task():
                with TransferHold():
                    return repair_index(session.profile_key, session.session_id, title, confirmed=True)
            self._start_task(task, lambda msg: self._copy_done((True, msg)), mutation=True)

    def _backup_menu(self):
        key = self.profile_filter.currentData()
        selected = self._get_selected_session()
        if key not in PROFILES and selected is not None and selected.provider == 'codex':
            key = selected.profile_key
        if key not in PROFILES:
            QMessageBox.information(self, 'Transfer backups', 'Select a Codex profile filter or a Codex session to inspect its transfer backups.')
            return
        home = PROFILES[key].home_dir
        menu = QMenu(self)
        for path, data in operations(home):
            if data.get('status') == 'unreadable':
                action = menu.addAction(path.name + ' — unreadable; manual inspection required')
                action.setEnabled(False)
                continue
            action = menu.addAction(f"Restore {path.name} ({data.get('status')})…")
            action.triggered.connect(lambda checked=False, p=path: self._restore_backup(home, p))
        candidates = cleanup_candidates(home)
        action = menu.addAction(f'Clean up {len(candidates)} old completed backups…')
        action.setEnabled(bool(candidates))
        action.triggered.connect(lambda: self._cleanup(home, candidates))
        menu.exec(self.backup_btn.mapToGlobal(self.backup_btn.rect().bottomLeft()))

    def _restore_backup(self, home, path):
        if QMessageBox.question(self, 'Restore transfer', f'Restore the pre-transfer state from {path.name}?\n'
                                'Later destination changes will cause refusal.',
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            def task():
                with TransferHold():
                    return restore_operation(home, path, confirmed=True)
            self._start_task(task, lambda _: self._copy_done((True, 'Transfer restored; backups retained.')), mutation=True)

    def _cleanup(self, home, candidates):
        preview = '\n'.join(p.name for p in candidates)
        if QMessageBox.question(self, 'Delete old backups', 'Permanently delete these completed backups older than 30 days?\n'
                                'The newest ten and unresolved operations are retained.\n' + preview,
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            def task():
                with TransferHold():
                    return cleanup_backups(home, candidates, confirmed=True)
            self._start_task(task, lambda count: self._copy_done((True, f'Deleted {count} old backups permanently.')), mutation=True)

    def _show_context_menu(self, pos):
        index = self.table.indexAt(pos)
        if index.isValid():
            self.table.selectRow(index.row())
        session = self._get_selected_session()
        if not session:
            return
        menu = QMenu(self)
        menu.addAction('Open / Resume', self._on_resume_clicked)
        if session.provider in ('claude','codex'):
            menu.addAction('Fork (native)', self._on_fork_clicked)
        menu.addAction('Schedule resume of this conversation…', self._on_schedule_clicked)
        targets = copy_targets(session.provider, session.profile_key)
        if targets:
            menu.addSeparator()
            menu.addAction('Copy to another Codex profile…', self._on_copy_button_clicked)
            if not session.is_indexed:
                menu.addAction('Add to session index…', self._repair_selected)
            repair = menu.addMenu('Copy missing goal only to…')
            for target in targets:
                if target in ACTIVE_CODEX_PROFILES:
                    repair.addAction('Codex · ' + profile_display_name(target),
                                     lambda checked=False, t=target: self._execute_copy(session, t, True))
        menu.addSeparator()
        menu.addAction('Copy Session ID', lambda: QApplication.clipboard().setText(session.session_id))
        menu.addAction('Copy Working Directory', lambda: QApplication.clipboard().setText(session.cwd))
        if session.cwd and Path(session.cwd).is_dir():
            menu.addAction('Open folder', lambda: os.startfile(session.cwd))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def begin_shutdown(self):
        self._closing = True
        self.activity_timer.stop()
        self._debounce.stop()

    def has_running_workers(self):
        return any(worker.isRunning() for worker in self._workers)
