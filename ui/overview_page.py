"""Overview: four stacked allowance rows, then automation state and what is next.

Sized for a laptop (about 1536x824 logical px available): header, four
account rows and the two bottom panels fit without vertical scrolling.
"""
import time

from PyQt6.QtCore import pyqtSignal, QTimer
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QFrame

from core import config, claude_usage, jobs as J
from core.config import ACTIVE_ACCOUNTS
from ui.components import section, scroll_page, row, plain_label
from ui.quota_widget import QuotaDashboardWidget


class OverviewPage(QWidget):
    navigate = pyqtSignal(str)

    def __init__(self, usage, automation, parent=None):
        super().__init__(parent)
        self.usage, self.automation = usage, automation
        content = QWidget()
        self.content = content
        layout = QVBoxLayout(content)
        layout.setContentsMargins(22, 14, 22, 14)
        layout.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel('Overview')
        title.setObjectName('PageTitle')
        head.addWidget(title)
        self.poll_label = QLabel('')
        self.poll_label.setObjectName('MutedText')
        head.addSpacing(12)
        head.addWidget(self.poll_label, 1)
        self.refresh_btn = QPushButton('Refresh usage')
        self.refresh_btn.setObjectName('PrimaryButton')
        self.refresh_btn.setToolTip('Codex: fresh metadata from OpenAI (no model use).\n'
                                    'Claude: re-reads the last passive observation; Claude cannot be refreshed '
                                    'on demand without a model request.')
        self.refresh_btn.clicked.connect(usage.refresh_all)
        head.addWidget(self.refresh_btn)
        layout.addLayout(head)

        self.banner = QFrame()
        self.banner.setObjectName('Banner')
        banner_lay = QHBoxLayout(self.banner)
        banner_lay.setContentsMargins(12, 6, 12, 6)
        self.banner_text = plain_label('')
        self.banner_action = QPushButton('Open Settings')
        self.banner_action.clicked.connect(lambda: self.navigate.emit('settings'))
        banner_lay.addWidget(self.banner_text, 1)
        banner_lay.addWidget(self.banner_action)
        layout.addWidget(self.banner)

        self.cards = QuotaDashboardWidget(self)
        layout.addWidget(self.cards)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        frame, body = section('Automations at a glance')
        self.keep_label = plain_label('', wrap=False)
        self.keep_btn = QPushButton('Start Keep Active (unlimited)')
        self.keep_btn.clicked.connect(self._keep_toggle)
        body.addLayout(row(self.keep_label, None, self.keep_btn))
        self.review_label = plain_label('', 'WarningText')
        body.addWidget(self.review_label)
        self.pause_btn = QPushButton('Pause all automations')
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(automation.set_paused)
        go = QPushButton('Automations')
        go.clicked.connect(lambda: self.navigate.emit('automations'))
        body.addLayout(row(self.pause_btn, go, None))
        bottom.addWidget(frame, 1)
        frame, body = section('Next scheduled')
        self.next_label = plain_label('', 'MutedText')
        body.addWidget(self.next_label)
        go_agents = QPushButton('Agent Control')
        go_agents.clicked.connect(lambda: self.navigate.emit('agents'))
        body.addStretch()
        body.addLayout(row(go_agents, None))
        bottom.addWidget(frame, 1)
        layout.addLayout(bottom)
        layout.addStretch()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll_page(content))

        usage.account_updated.connect(self.cards.update_profile)
        usage.refresh_state.connect(self._poll_state)
        automation.jobs_changed.connect(self.refresh_automation)
        automation.keep_changed.connect(lambda _s: self.refresh_automation())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(5000)
        self.refresh_banner()
        self.refresh_automation()
        self._tick(force=True)
        for key, data in usage.latest.items():
            self.cards.update_profile(key, data)

    def _poll_state(self, running):
        self.refresh_btn.setEnabled(not running)
        self.refresh_btn.setText('Refreshing…' if running else 'Refresh usage')
        self._tick(force=True)

    def _tick(self, force=False):
        if not force and not self.isVisible():
            return
        started = self.usage.last_poll_started
        interval = self.usage.poll_interval()
        text = 'Codex refreshed ' + (time.strftime('%H:%M', time.localtime(started)) if started else '—')
        text += f' · every {interval // 60} min' if interval else ' · manual'
        text += ' · Claude passive (no polling)'
        if not config.ACTIVE_CODEX_PROFILES:
            text = ''
        if config.CLAUDE_KEY not in ACTIVE_ACCOUNTS:
            text = text.split(' · Claude')[0]
        elif not text:
            text = 'Claude · passive readings'
        self.poll_label.setText(text)
        self.refresh_automation()

    def refresh_banner(self):
        if config.CLAUDE_KEY not in ACTIVE_ACCOUNTS:
            self.banner_text.setText('Get started with a tool or project, or use Notes and Automations offline.')
            self.banner.setVisible(not ACTIVE_ACCOUNTS)
            return
        notes = []
        st = claude_usage.bridge_status()
        if not st['installed']:
            notes.append('Claude usage is not connected yet — install the status-line bridge in Settings '
                         '(your current status line keeps working).')
        record = claude_usage.load_account()
        if record and record.get('logged_in') is False:
            notes.append('Claude Code reports it is signed out. Sign in with the native client.')
        self.banner_text.setText('\n'.join(notes))
        self.banner.setVisible(bool(notes))

    def _keep_toggle(self):
        phase = self.automation.keep_state().get('phase')
        try:
            if phase in ('Active', 'Paused'):
                self.automation.keep_stop()
            else:
                self.automation.keep_start(False)
        except Exception as error:  # noqa: BLE001
            self.keep_label.setText('Keep Active error: ' + str(error))
        self.refresh_automation()

    def refresh_automation(self):
        s = self.automation.summary()
        keep = s['keep']
        phase = keep.get('phase', 'Idle')
        if phase in ('Active', 'Paused'):
            left = ('unlimited' if keep.get('mode') != 'Timed' else
                    J.format_remaining(keep.get('remainingMs', 0) / 1000) + ' left')
            self.keep_label.setText(f'Keep Active: {"ON" if phase == "Active" else "Paused"} ({left})')
            self.keep_btn.setText('Stop Keep Active')
        else:
            self.keep_label.setText('Keep Active: OFF')
            self.keep_btn.setText('Start Keep Active (unlimited)')
        lines = []
        for key, label in (('message', 'Message'), ('agent', 'Agent'), ('power', 'Power')):
            item = s.get(key)
            if item:
                job, remaining = item
                lines.append(f'{label}: {job.title[:70]}\n    {job.local_text} (in {J.format_remaining(remaining)})')
        for account in ACTIVE_ACCOUNTS:
            job = self.automation.pending_primer(account)
            if job:
                lines.append(f'{job.title}: {job.local_text}')
        self.next_label.setText('\n'.join(lines) or 'Nothing scheduled.')
        self.review_label.setText(f"{s['review']} job(s) need your review (missed, blocked or uncertain)." if s['review'] else '')
        self.review_label.setVisible(bool(s['review']))
        self.pause_btn.blockSignals(True)
        self.pause_btn.setChecked(s['paused'])
        self.pause_btn.setText('Automations paused — resume' if s['paused'] else 'Pause all automations')
        self.pause_btn.blockSignals(False)
