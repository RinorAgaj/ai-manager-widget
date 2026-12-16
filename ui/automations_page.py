"""Automations: PC/desktop automation — Keep Active, system actions, power timer."""
from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QLabel, QPushButton, QRadioButton, QSpinBox, QComboBox,
                             QCheckBox, QMessageBox)

from core import jobs as J, power, live_sessions, config
from core.claude_usage import claude_config_dir
from ui.components import section, page_header, scroll_page, row, plain_label, set_status
from ui.jobs_panel import JobsPanel
from ui.when_picker import WhenPicker


class AutomationsPage(QWidget):
    status = pyqtSignal(str)

    def __init__(self, automation, usage=None, parent=None):
        super().__init__(parent)
        self.automation, self.usage = automation, usage
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(14)
        layout.addWidget(page_header('Automations', 'Desktop automation on this PC: Keep Active, '
                                     'system actions and the power timer.'))
        layout.addWidget(self._build_keep())
        layout.addWidget(self._build_system())
        layout.addWidget(self._build_power())
        self.jobs = JobsPanel(automation, {J.KIND_POWER}, 'Desktop jobs',
                              'Pending and recent power actions.')
        self.jobs.status.connect(self.status.emit)
        layout.addWidget(self.jobs)
        layout.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll_page(content))
        automation.keep_changed.connect(lambda _s: self.refresh_keep())
        automation.jobs_changed.connect(self._refresh_power)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)

    def _tick(self):
        if self.isVisible():
            self.refresh_keep()

    # ============================================================ Keep Active
    def _build_keep(self):
        frame, body = section('Keep Active', 'AutoHotkey activity, controlled from here: 1 px move '
                                             'and back after 50 ms every 2 minutes, alternating direction, '
                                             'screen-edge aware. Mechanics are unchanged.')
        self.keep_unlimited = QRadioButton('Unlimited')
        self.keep_timed = QRadioButton('Timed')
        self.keep_unlimited.setChecked(True)
        self.keep_minutes = QSpinBox()
        self.keep_minutes.setRange(1, 5_000_000)
        self.keep_minutes.setValue(120)
        self.keep_minutes.setSuffix(' min')
        self.keep_start = QPushButton('Start')
        self.keep_start.setObjectName('PrimaryButton')
        self.keep_pause = QPushButton('Pause')
        self.keep_stop = QPushButton('Stop')
        self.keep_remaining = QLabel('Unlimited')
        self.keep_status = QLabel('')
        set_status(self.keep_status, 'Idle')
        body.addLayout(row(self.keep_unlimited, self.keep_timed, self.keep_minutes, 16, self.keep_start,
                           self.keep_pause, self.keep_stop, 16, QLabel('Remaining:'), self.keep_remaining, None))
        body.addLayout(row(QLabel('Status:'), self.keep_status, None))
        ok, detail = self.automation.keep.available()
        if not ok:
            warn = plain_label(detail, 'DangerText')
            body.addWidget(warn)
            self.keep_start.setEnabled(False)
        self.keep_start.clicked.connect(self._keep_start)
        self.keep_pause.clicked.connect(lambda: self._keep_call(self.automation.keep_pause_resume))
        self.keep_stop.clicked.connect(lambda: self._keep_call(self.automation.keep_stop))
        self.keep_timed.toggled.connect(lambda _c: self.refresh_keep())
        sep = QLabel('Prevent Sleep (optional, separate): asks Windows not to idle-sleep while AI Manager runs. '
                     'It does not move the mouse and does not guarantee any app shows you as present.')
        sep.setObjectName('MutedText')
        sep.setWordWrap(True)
        body.addWidget(sep)
        self.prevent_sleep = QCheckBox('Prevent idle sleep')
        self.prevent_display = QCheckBox('Also keep the display on')
        self.prevent_sleep.toggled.connect(self._prevent_sleep)
        self.prevent_display.toggled.connect(lambda _c: self._prevent_sleep(self.prevent_sleep.isChecked()))
        body.addLayout(row(self.prevent_sleep, self.prevent_display, None))
        self.refresh_keep()
        return frame

    def _keep_start(self):
        try:
            self.automation.keep_start(self.keep_timed.isChecked(), self.keep_minutes.value())
        except Exception as error:  # noqa: BLE001
            set_status(self.keep_status, 'Error', str(error))
            QMessageBox.warning(self, 'Keep Active', str(error))
        self.refresh_keep()

    def _keep_call(self, fn):
        try:
            fn()
        except Exception as error:  # noqa: BLE001
            set_status(self.keep_status, 'Error', str(error))
        self.refresh_keep()

    def _prevent_sleep(self, on):
        if not self.automation.prevent_sleep.set(on, self.prevent_display.isChecked()):
            self.status.emit('Windows did not accept the power request.')
        self.status.emit('Prevent Sleep is on.' if on else 'Prevent Sleep is off.')

    def refresh_keep(self):
        st = self.automation.keep_state()
        phase = st.get('phase', 'Idle')
        running = phase in ('Active', 'Paused')
        for w in (self.keep_unlimited, self.keep_timed):
            w.setEnabled(not running)
        self.keep_minutes.setEnabled(not running and self.keep_timed.isChecked())
        self.keep_start.setEnabled(not running and self.automation.keep.available()[0])
        self.keep_pause.setEnabled(running)
        self.keep_stop.setEnabled(running)
        self.keep_pause.setText('Resume' if phase == 'Paused' else 'Pause')
        if running and st.get('mode') == 'Timed':
            self.keep_remaining.setText(J.format_remaining(st.get('remainingMs', 0) / 1000))
        elif running:
            self.keep_remaining.setText('Unlimited')
        else:
            self.keep_remaining.setText('--:--:--' if self.keep_timed.isChecked() else 'Unlimited')
        detail = st.get('detail') or st.get('mode') or ''
        if phase == 'Active' and st.get('jiggles'):
            detail += f" · {st['jiggles']} moves"
        set_status(self.keep_status, 'Active' if phase == 'Active' else phase if phase in (
            'Paused', 'Cancelled', 'Completed', 'Error') else 'Idle', detail if phase != 'Idle' else '')

    # ================================================================ System
    def _build_system(self):
        frame, body = section('System')
        lock = QPushButton('Lock PC')
        taskmgr = QPushButton('Open Task Manager')
        lock.clicked.connect(lambda: self._run(power.lock_now))
        taskmgr.clicked.connect(lambda: self._run(power.open_task_manager))
        self.system_result = plain_label('', 'MutedText', wrap=False)
        body.addLayout(row(lock, taskmgr, self.system_result, None))
        return frame

    def _run(self, fn):
        try:
            message = fn()
            self.system_result.setText(message)
            self.status.emit(message)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'System action', str(error))

    # ============================================================ Power timer
    def _build_power(self):
        frame, body = section('Power timer', 'Shut down / Restart are NOT forced: Windows asks apps to close and '
                                             'they can still protect unsaved work. A 60-second final warning with '
                                             'Cancel appears before any action runs.')
        self.power_action = QComboBox()
        self.power_action.addItems(power.POWER_ACTIONS)
        self.power_when = WhenPicker(allow_now=False, default_minutes=60, default_time='23:00')
        schedule = QPushButton('Schedule power action')
        schedule.setObjectName('DangerButton')
        schedule.clicked.connect(self._schedule_power)
        cancel = QPushButton('Cancel pending power action')
        cancel.clicked.connect(self._cancel_power)
        self.power_pending = plain_label('', 'WarningText')
        body.addLayout(row(QLabel('Action'), self.power_action, None))
        body.addWidget(self.power_when)
        body.addLayout(row(schedule, cancel, self.power_pending, None))
        self._refresh_power()
        return frame

    def active_work_summary(self) -> str:
        lines = []
        try:
            live = live_sessions.claude_live_sessions(claude_config_dir()) if config.CLAUDE_KEY in config.ACTIVE_ACCOUNTS else {}
            if live:
                lines.append(f'{len(live)} Claude Code session(s) are open right now.')
        except OSError:
            pass
        running = self.automation.store.list({J.LAUNCHED, J.RUNNING})
        if running:
            lines.append(f'{len(running)} agent terminal(s) launched by AI Manager may still be working.')
        return '\n'.join(lines) or ('No open Claude sessions or AI Manager-launched agents were detected '
                                     '(other apps may still hold unsaved work).')

    def _schedule_power(self):
        action = self.power_action.currentText()
        when = self.power_when.value()
        try:
            due, _mode, _d = self.automation._due(when)
        except ValueError as error:
            QMessageBox.warning(self, 'Power timer', str(error))
            return
        text = (f'{action} at {J.format_local(due)}?\n\n{self.active_work_summary()}\n\n'
                'A 60-second final warning with Cancel will appear first. AI Manager must be running.')
        if QMessageBox.question(self, 'Schedule power action', text,
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        job = self.automation.schedule_power(action, when)
        self.status.emit(f'{action} scheduled for {job.local_text}.')

    def _cancel_power(self):
        count = 0
        for job in self.automation.store.list({J.SCHEDULED, J.DISPATCHING}, {J.KIND_POWER}):
            count += bool(self.automation.cancel(job.id))
        self.status.emit(f'Cancelled {count} power action(s).' if count else 'No pending power action.')

    def _refresh_power(self):
        pending = self.automation.store.list({J.SCHEDULED, J.DISPATCHING}, {J.KIND_POWER})
        self.power_pending.setText('   '.join(f"Pending: {j.payload.get('action')} at {j.local_text}" for j in pending)
                                   or 'No pending power action.')
