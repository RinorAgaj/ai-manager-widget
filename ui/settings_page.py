"""Settings, integrations and diagnostics."""
import os

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QPushButton, QComboBox, QCheckBox, QMessageBox, QLabel,
                             QPlainTextEdit)

from core import app_paths, claude_usage, cli_resolver, startup
from core import config
from core.config import APP_VERSION, load_settings, update_settings
from ui.components import section, page_header, scroll_page, row, plain_label, run_async

INTERVALS = (('Every 2 minutes', 120), ('Every 5 minutes (default)', 300), ('Every 10 minutes', 600),
             ('Every 15 minutes', 900), ('Manual only', 0))


class SettingsPage(QWidget):
    status = pyqtSignal(str)
    bridge_changed = pyqtSignal()
    setup_requested = pyqtSignal()

    def __init__(self, usage, parent=None):
        super().__init__(parent)
        self.usage = usage
        self.settings = load_settings()
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(14)
        layout.addWidget(page_header('Settings', f'AI Manager + Widget {APP_VERSION} · data in {app_paths.data_dir()}'))

        setup = QPushButton('Open setup   ·   Tools, accounts, agents, projects and desktop')
        setup.setObjectName('PrimaryButton')
        setup.clicked.connect(self.setup_requested)
        layout.addWidget(setup)
        frame, body = section('Windows startup', 'Start AI Manager + Widget when you sign in to Windows (per-user, no '
                                                 'admin rights). It starts in the tray with your widget settings; the '
                                                 'main window does not open.')
        self.startup_check = QCheckBox('Start AI Manager + Widget with Windows')
        self.startup_state = plain_label('', 'MutedText')
        self.startup_check.toggled.connect(self._startup_toggled)
        body.addWidget(self.startup_check)
        body.addWidget(self.startup_state)
        layout.addWidget(frame)
        self.refresh_startup()

        frame, body = section('Usage monitoring', 'Codex: documented app-server metadata reads (no model turns). '
                                                  'Claude: passive status-line observations only; AI Manager + Widget sends '
                                                  'no Claude requests.')
        self.interval = QComboBox()
        for label, seconds in INTERVALS:
            self.interval.addItem(label, seconds)
        current = int((self.settings.get('usage') or {}).get('codex_poll_seconds', 300))
        index = self.interval.findData(current)
        self.interval.setCurrentIndex(index if index >= 0 else 1)
        self.interval.currentIndexChanged.connect(self._interval_changed)
        body.addLayout(row(QLabel('Codex refresh'), self.interval, None))
        layout.addWidget(frame)

        frame, body = section('Claude status-line bridge', 'Lets AI Manager + Widget see the 5-hour / 7-day allowance that '
                              'Claude Code already passes to your status line. Your current status line keeps '
                              'working unchanged; the current status line is backed up and the change is reversible.')
        self.bridge_state = plain_label('', 'MutedText')
        self.install_btn = QPushButton('Install bridge')
        self.install_btn.setObjectName('PrimaryButton')
        self.uninstall_btn = QPushButton('Remove bridge')
        self.install_btn.clicked.connect(self._install)
        self.uninstall_btn.clicked.connect(self._uninstall)
        body.addWidget(self.bridge_state)
        body.addLayout(row(self.install_btn, self.uninstall_btn, None))
        layout.addWidget(frame)

        frame, body = section('Diagnostics')
        self.diag = QPlainTextEdit()
        self.diag.setReadOnly(True)
        self.diag.setMinimumHeight(220)
        refresh = QPushButton('Run diagnostics')
        refresh.clicked.connect(self.run_diagnostics)
        open_data = QPushButton('Open data folder')
        open_data.clicked.connect(lambda: os.startfile(str(app_paths.data_dir())))
        body.addLayout(row(refresh, open_data, None))
        body.addWidget(self.diag)
        layout.addWidget(frame)
        layout.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll_page(content))
        self.refresh_bridge()

    def refresh_startup(self):
        st = startup.status() if not os.environ.get('AIM_PUBLIC_QA') else dict(
            enabled=False, configured=False, installable=False, matches_this_exe=False, disabled_by_windows=False)
        self.startup_check.blockSignals(True)
        self.startup_check.setChecked(st['configured'] and st['matches_this_exe'])
        self.startup_check.setEnabled(st['installable'])
        self.startup_check.blockSignals(False)
        if not st['installable']:
            text = 'Available in the packaged AIManagerPublic.exe (running from source now).'
        elif not st['configured']:
            text = 'Off — no startup entry.'
        elif not st['matches_this_exe']:
            text = f"A startup entry points elsewhere: {st['command']}. Turn the switch on to point it at this EXE."
        elif st['disabled_by_windows']:
            text = 'Configured, but Windows has it disabled (Task Manager > Startup apps). Enable it there.'
        else:
            text = f"On — starts {st['exe']} in the tray at sign-in."
        self.startup_state.setText(text)

    def _startup_toggled(self, on):
        try:
            if on:
                startup.enable()
                self.status.emit('AI Manager + Widget will start with Windows.')
            else:
                startup.disable()
                self.status.emit('AI Manager + Widget will no longer start with Windows.')
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'Windows startup', str(error))
        self.refresh_startup()

    def _interval_changed(self):
        seconds = int(self.interval.currentData())
        self.settings = update_settings(lambda s: s.setdefault('usage', {}).update(codex_poll_seconds=seconds))
        self.usage.set_poll_interval(seconds)
        self.status.emit(f'Codex refresh: {self.interval.currentText()}.')

    def refresh_bridge(self):
        if config.CLAUDE_KEY not in config.ACTIVE_ACCOUNTS:
            self.install_btn.setEnabled(False)
            self.uninstall_btn.setEnabled(False)
            self.bridge_state.setText('Connect Claude Code in setup to use this integration.')
            return
        st = claude_usage.bridge_status()
        missing = [n for n, ok in (('Git Bash', st['git_bash']), ('jq', st['jq'])) if not ok]
        if st['installed']:
            text = 'Installed. Usage appears after the next response in any Claude Code session.'
        else:
            text = 'Not installed. You can enable this for the selected Claude account.'
        if missing:
            text += '\nMissing prerequisite(s): ' + ', '.join(missing) + ' — installation is disabled.'
        self.bridge_state.setText(text)
        self.install_btn.setEnabled(not st['installed'] and not missing and st['settings_readable'])
        self.uninstall_btn.setEnabled(st['installed'])

    def _install(self):
        if QMessageBox.question(self, 'Install Claude bridge',
                                'AI Manager + Widget will save the selected account’s current status line and put a small bridge in front of '
                                'your status line. Your existing status line output stays the same. Continue?',
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            message = claude_usage.install_bridge()
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'Bridge', str(error))
            return
        self.status.emit(message)
        self.refresh_bridge()
        self.bridge_changed.emit()

    def _uninstall(self):
        try:
            message = claude_usage.uninstall_bridge()
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'Bridge', str(error))
            return
        self.status.emit(message)
        self.refresh_bridge()
        self.bridge_changed.emit()

    def run_diagnostics(self):
        self.diag.setPlainText('Running…')

        def work():
            lines = [f'AI Manager + Widget {APP_VERSION}', f'Data folder: {app_paths.data_dir()}']
            for name, fn in (('Claude Code', cli_resolver.claude_exe), ('node', cli_resolver.node_exe),
                             ('Codex CLI', cli_resolver.codex_js), ('AutoHotkey', cli_resolver.autohotkey_exe),
                             ('PowerShell', cli_resolver.windows_powershell)):
                try:
                    lines.append(f'{name}: {fn()}')
                except cli_resolver.ResolveError as error:
                    lines.append(f'{name}: NOT FOUND — {error}')
            lines.append(f'VS Code: {cli_resolver.vscode_exe() or "not found"}')
            lines.append(f'Git Bash: {cli_resolver.git_bash() or "not found"}')
            if config.CLAUDE_KEY in config.ACTIVE_ACCOUNTS:
                status = claude_usage.auth_status()
                lines.append('Claude sign-in: ' + ('connected' if status.get('logged_in') else 'unavailable'))
                lines.extend(claude_usage.billing_route_warnings())
            return '\n'.join(lines)
        run_async(self, work, self.diag.setPlainText, lambda err: self.diag.setPlainText('Diagnostics failed: ' + err))
