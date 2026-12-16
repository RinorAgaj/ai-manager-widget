"""Agent Control: projects, scheduled agent sessions, Window Primer, agent jobs."""
import os
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit, QComboBox,
                             QPlainTextEdit, QCheckBox, QFileDialog, QMessageBox, QGridLayout)

from core import jobs as J, launch, codex_usage, live_sessions, power, primer
from core.claude_usage import claude_config_dir
from core import config
from core.config import (ACTIVE_ACCOUNTS, ACTIVE_CODEX_PROFILES, CLAUDE_KEY, CLAUDE_COLOR, CODEX_PROVIDER_COLOR,
                         PROVIDER_CLAUDE, PROVIDER_CODEX, profile_display_name, load_settings, update_settings)
from ui.components import section, page_header, scroll_page, row, plain_label, run_async
from ui.jobs_panel import JobsPanel
from ui.when_picker import WhenPicker


def account_label(key):
    return profile_display_name(key) if key == CLAUDE_KEY else 'Codex · ' + profile_display_name(key)


def account_chip(key):
    color = CLAUDE_COLOR if key == CLAUDE_KEY else CODEX_PROVIDER_COLOR
    label = QLabel('● ' + account_label(key))
    label.setStyleSheet(f'color: {color}; font-weight: 700;')
    label.setMinimumWidth(140)
    return label


class AgentsPage(QWidget):
    status = pyqtSignal(str)

    def __init__(self, automation, usage, parent=None):
        super().__init__(parent)
        self.automation, self.usage = automation, usage
        self.settings = load_settings()
        self._session = None
        self._models_cache = {}
        self._primer_rows = {}
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(14)
        layout.addWidget(page_header('Agent Control', 'Projects, new and resumed agent sessions, the five-hour '
                                     'Window Primer and agent jobs. AI Manager must be running for schedules to fire.'))
        layout.addWidget(self._build_projects())
        layout.addWidget(self._build_agent())
        layout.addWidget(self._build_primer())
        self.jobs = JobsPanel(automation, {J.KIND_AGENT, J.KIND_PRIMER}, 'Agent jobs',
                              'Scheduled, running and recent agent launches and primers. Cancelling never '
                              'closes an agent terminal that is already running.')
        self.jobs.status.connect(self.status.emit)
        layout.addWidget(self.jobs)
        layout.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll_page(content))
        automation.jobs_changed.connect(self.refresh_primers)
        self._primer_timer = QTimer(self)
        self._primer_timer.timeout.connect(lambda: self.isVisible() and self.refresh_primers())
        self._primer_timer.start(5000)
        self._on_account_changed()
        self._choose_project()
        if self.agent_combo.count() == 2 and self.agent_combo.currentIndex() == 0:
            self.agent_combo.setCurrentIndex(1)
            self._choose_agent()
        self.refresh_primers()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self.load_primer_models()
        self.refresh_primers()

    def load_primer_models(self):
        """Each Codex profile's model list (one short app-server call each), once."""
        if self._models_requested:
            return
        self._models_requested = True
        for key in ACTIVE_CODEX_PROFILES:
            run_async(self, lambda k=key: codex_usage.list_models(k), lambda m, k=key: self._primer_models(k, m),
                      lambda err, k=key: self._primer_models(k, []))

    # ============================================================== Projects
    def _build_projects(self):
        frame, body = section('Projects', 'Open your project folder (configurable).')
        self.project_combo = QComboBox()
        self.project_combo.addItem('Choose a project…','')
        for project in self.settings['projects']:
            self.project_combo.addItem(project['name'],project['id'])
        self.project_combo.setCurrentIndex(max(0,self.project_combo.findData(self.settings['default_project'])))
        self.project_combo.activated.connect(self._choose_project)
        body.addLayout(row(QLabel('Project'), self.project_combo, None))
        self.project_dir = QLineEdit(self.settings['paths'].get('project_dir') or '')
        browse = QPushButton('Browse…')
        browse.clicked.connect(self._browse_project)
        save = QPushButton('Save path')
        save.clicked.connect(self._save_project)
        vscode = QPushButton('Open Project in Editor' if self.settings['paths'].get('vscode_exe') else 'Open Project in VS Code')
        terminal = QPushButton('Open Project in Terminal')
        for b in (vscode, terminal):
            b.setObjectName('PrimaryButton')
        vscode.clicked.connect(self.open_project_in_vscode)
        terminal.clicked.connect(self.open_project_in_terminal)
        body.addLayout(row(QLabel('Folder'), self.project_dir, browse, save, vscode, terminal))
        return frame

    def open_project_in_vscode(self):
        self._run(lambda: power.open_in_vscode(self.project_dir.text().strip()))

    def open_project_in_terminal(self):
        self._run(lambda: power.open_terminal(self.project_dir.text().strip(), 'Project Terminal'))

    def _run(self, fn):
        try:
            self.status.emit(fn())
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, 'Project', str(error))

    def _browse_project(self):
        chosen = QFileDialog.getExistingDirectory(self, 'Project folder', self.project_dir.text() or str(Path.home()))
        if chosen:
            self.project_dir.setText(str(Path(chosen)))

    def _save_project(self):
        folder = self.project_dir.text().strip()
        self.settings = update_settings(lambda s: s.setdefault('paths', {}).update(project_dir=folder))
        self.status.emit('Project folder saved.')

    # ========================================================= Window Primer
    def _build_primer(self):
        frame, body = section(
            'Five-hour Window Primer',
            'Deliberately start an account\'s five-hour window at a time you choose, e.g. 04:00 before an 08:00 '
            'start, or right away with Run now. Each primer is ONE tiny real request ("Reply exactly: OK") through '
            'the native CLI without saving a session. Codex accounts use the model and effort you pick here '
            '(default: the lightest model the profile offers, lowest effort). No loops, no retries, no follow-up. '
            'AI Manager does not check whether a window is already running — that is your call.')
        top = QHBoxLayout()
        self.prime_all_button = QPushButton('Prime all Codex now')
        self.prime_all_button.setObjectName('PrimaryButton')
        self.prime_all_button.setToolTip('One primer each for ' + ', '.join(profile_display_name(k) for k in
                                                                           ACTIVE_CODEX_PROFILES) +
                                         ', one after another, with the models chosen below (one confirmation)')
        self.prime_all_button.clicked.connect(lambda: self.prime_all_codex(self))
        top.addWidget(self.prime_all_button)
        top.addStretch()
        body.addLayout(top)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)
        for r, key in enumerate(config.SESSION_ACCOUNTS):
            if key == CLAUDE_KEY:
                plan_label = plain_label('…', 'MutedText', wrap=False)
                model_box = effort_box = None
                plan_cell = plan_label
            else:
                plan_label = None
                model_box, effort_box = QComboBox(), QComboBox()
                model_box.setMinimumWidth(190)
                model_box.addItem('Loading models…', None)
                model_box.setEnabled(False)
                effort_box.setEnabled(False)
                model_box.currentIndexChanged.connect(lambda _i, k=key: self._primer_model_changed(k))
                effort_box.currentIndexChanged.connect(lambda _i, k=key: self._save_primer_choice(k))
                plan_cell = QWidget()
                cell = QHBoxLayout(plan_cell)
                cell.setContentsMargins(0, 0, 0, 0)
                cell.addWidget(model_box, 1)
                cell.addWidget(effort_box)
            date = QLineEdit()
            date.setPlaceholderText('YYYY-MM-DD (optional)')
            date.setMaximumWidth(150)
            clock = QLineEdit('04:00')
            clock.setFixedWidth(78)
            schedule = QPushButton('Schedule')
            run_now = QPushButton('Run now')
            run_now.setToolTip('Send the primer right now instead of scheduling it')
            cancel = QPushButton('Cancel')
            state = plain_label('', 'MutedText', wrap=False)
            schedule.clicked.connect(lambda _c=False, k=key: self._schedule_primer(k))
            run_now.clicked.connect(lambda _c=False, k=key: self._run_primer_now(k))
            cancel.clicked.connect(lambda _c=False, k=key: self._cancel_primer(k))
            for c, w in enumerate((account_chip(key), plan_cell, QLabel('At'), clock, date, schedule, run_now, cancel,
                                   state)):
                grid.addWidget(w, r, c)
            self._primer_rows[key] = {'plan': plan_label, 'model': model_box, 'effort': effort_box, 'date': date,
                                      'time': clock, 'state': state, 'cancel': cancel, 'run_now': run_now}
        grid.setColumnStretch(8, 1)
        body.addLayout(grid)
        note = plain_label('Claude\'s allowance card updates on your next normal Claude Code response (the primer runs '
                           'headless, which renders no status line). Codex cards refresh from app-server metadata '
                           'after the primer. If AI Manager was closed or asleep at the time, the primer waits for '
                           'your approval instead of firing late.', 'MutedText')
        body.addWidget(note)
        self._models_requested = False     # model lists load when Agent Control is first shown
        frame.setVisible(bool(config.SESSION_ACCOUNTS))
        self.prime_all_button.setEnabled(bool(ACTIVE_CODEX_PROFILES))
        if CLAUDE_KEY in self._primer_rows:
            self._primer_rows[CLAUDE_KEY]['plan'].setText(self._plan_text(primer.plan(CLAUDE_KEY)))
        return frame

    @staticmethod
    def _plan_text(plan):
        effort = plan['effort'] or 'no effort (Haiku)'
        return f"{plan['model']} · {effort}"

    def primer_choice(self, key):
        """The owner's model/effort for this Codex account (saved in config.json)."""
        return dict((load_settings().get('primer') or {}).get(key) or {})

    def _primer_models(self, key, models):
        self._models_cache.setdefault(key, models)
        row = self._primer_rows[key]
        box, efforts = row['model'], row['effort']
        box.blockSignals(True)
        box.clear()
        usable = [m for m in models if m.get('id') and not m.get('hidden')]
        if not usable:
            box.addItem('Model list unavailable — the lightest model is chosen when it runs', None)
            box.setEnabled(False)
            efforts.setEnabled(False)
            box.blockSignals(False)
            return
        try:
            lightest = primer.choose_codex_model(models)['model']
        except ValueError:
            lightest = ''
        for m in usable:
            label = m['id'] + ('   (lightest)' if m['id'] == lightest else '') + \
                ('   (profile default)' if m.get('default') else '')
            box.addItem(label, m['id'])
            box.setItemData(box.count() - 1, m.get('description') or '', Qt.ItemDataRole.ToolTipRole)
        plan = primer.plan(key, models, self.primer_choice(key))
        box.setCurrentIndex(max(0, box.findData(plan['model'])))
        box.setEnabled(True)
        box.setToolTip('Model this account primes with. Saved for next time; checked again when the primer runs.')
        box.blockSignals(False)
        self._fill_efforts(key, plan['effort'])

    def _fill_efforts(self, key, wanted=None):
        row = self._primer_rows[key]
        models = self._models_cache.get(key) or []
        spec = next((m for m in models if m.get('id') == row['model'].currentData()), None)
        box = row['effort']
        box.blockSignals(True)
        box.clear()
        options = (spec or {}).get('efforts') or []
        for effort in options:
            box.addItem(effort, effort)
        index = box.findData(wanted) if wanted in options else box.findData(primer.lowest_effort(options))
        box.setCurrentIndex(max(0, index))
        box.setEnabled(bool(options))
        box.blockSignals(False)

    def _primer_model_changed(self, key):
        self._fill_efforts(key)
        self._save_primer_choice(key)

    def _save_primer_choice(self, key):
        row = self._primer_rows[key]
        model = row['model'].currentData()
        if not model:
            return
        choice = {'model': model, 'effort': row['effort'].currentData() or ''}
        try:
            self.settings = update_settings(lambda s: s.__setitem__('primer', dict(s.get('primer') or {}, **{key: choice})))
        except OSError:
            pass

    def _row_plan_text(self, key):
        row = self._primer_rows[key]
        if key == CLAUDE_KEY:
            return row['plan'].text()
        model = row['model'].currentData()
        if not model:
            return 'lightest model and lowest effort, chosen when it runs'
        return f"{model} · {row['effort'].currentData() or 'lowest effort'}"

    def prime_all_codex(self, parent=None):
        """One confirmed 'Run now' primer for every Codex account (in turn)."""
        if self.automation.core.paused:
            QMessageBox.warning(parent, 'Window Primer', 'Automations are paused. Resume them to run primers.')
            return []
        lines = [f'Codex · {profile_display_name(k)}: {self._row_plan_text(k)}' +
                 ('   — already running, skipped' if self.automation.running_primer(k) else '')
                 for k in ACTIVE_CODEX_PROFILES]
        text = ('Prime all Codex accounts NOW — one tiny request each ("' + primer.PROMPT + '"), one after '
                'another:\n\n' + '\n'.join(lines) + '\n\nThis uses a very small amount of each account\'s allowance '
                'and starts its five-hour window if none is running.')
        if QMessageBox.question(parent, 'Prime all Codex now', text,
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return []
        try:
            started = self.automation.prime_all_codex({k: self.primer_choice(k) for k in ACTIVE_CODEX_PROFILES})
        except ValueError as error:
            QMessageBox.warning(parent, 'Window Primer', str(error))
            return []
        count = sum(1 for _k, job in started if job)
        self.status.emit(f'Priming {count} Codex account(s) now, one after another.')
        self.refresh_primers()
        return started

    def _schedule_primer(self, key):
        row_w = self._primer_rows[key]
        when = {'mode': 'exact', 'time': row_w['time'].text().strip(), 'date': row_w['date'].text().strip()}
        try:
            due, _m, _d = self.automation._due(when)
        except ValueError as error:
            QMessageBox.warning(self, 'Window Primer', str(error))
            return
        existing = self.automation.pending_primer(key)
        text = (f'{account_label(key)}: one tiny request at {J.format_local(due)}\n'
                f'Model/effort: {self._row_plan_text(key)}\nPrompt: "{primer.PROMPT}"\n\n'
                'This uses a very small amount of that account\'s allowance and starts its five-hour window if none '
                'is running.')
        if existing:
            text += f'\n\nThis replaces the primer already scheduled for {existing.local_text}.'
        if QMessageBox.question(self, 'Schedule Window Primer', text,
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            job = self.automation.schedule_primer(key, when, replace=True, choice=self.primer_choice(key))
        except ValueError as error:
            QMessageBox.warning(self, 'Window Primer', str(error))
            return
        self.status.emit(f'Primer for {account_label(key)} scheduled for {job.local_text}.')
        self.refresh_primers()

    def _run_primer_now(self, key):
        if self.automation.core.paused:
            QMessageBox.warning(self, 'Window Primer', 'Automations are paused. Resume them to run a primer now.')
            return
        text = (f'{account_label(key)}: one tiny request NOW\n'
                f'Model/effort: {self._row_plan_text(key)}\nPrompt: "{primer.PROMPT}"\n\n'
                'This uses a very small amount of that account\'s allowance and starts its five-hour window if none '
                'is running.')
        existing = self.automation.pending_primer(key)
        if existing:
            text += f'\n\nThe primer scheduled for {existing.local_text} stays scheduled.'
        if QMessageBox.question(self, 'Run Window Primer now', text,
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            self.automation.run_primer_now(key, self.primer_choice(key))
        except ValueError as error:
            QMessageBox.warning(self, 'Window Primer', str(error))
            return
        self.status.emit(f'Primer for {account_label(key)} is running now.')
        self.refresh_primers()

    def _cancel_primer(self, key):
        job = self.automation.pending_primer(key)
        if job and self.automation.cancel(job.id):
            self.status.emit(f'Primer for {account_label(key)} cancelled.')
        self.refresh_primers()

    def refresh_primers(self):
        for key, w in self._primer_rows.items():
            pending = self.automation.pending_primer(key)
            running = self.automation.running_primer(key)
            last = self.automation.last_primer(key)
            w['run_now'].setEnabled(not running)
            if running:
                text = 'Running now…'
                if pending:
                    text += f' · next {pending.local_text}'
                w['state'].setStyleSheet('color: #f9e2af;')
            elif pending:
                text = f'Scheduled {pending.local_text}'
                w['state'].setStyleSheet('color: #89b4fa;')
            elif last:
                text = last.outcome or last.state
                w['state'].setStyleSheet('color: %s;' % ('#a6e3a1' if last.state == J.COMPLETED else '#f38ba8'))
            else:
                text = 'Not scheduled'
                w['state'].setStyleSheet('color: #7f849c;')
            w['state'].setText(self._short_state(last, text) if (last and not running and not pending) else text)
            w['state'].setToolTip(text)
            w['cancel'].setEnabled(bool(pending))

    @staticmethod
    def _short_state(job, full):
        """One short line for the row (the full outcome stays in the tooltip)."""
        when = time.strftime('%a %H:%M', time.localtime(job.updated_at))
        result = (job.payload or {}).get('result') or {}
        model = ', '.join(result.get('models_used') or []) or result.get('model_requested') or ''
        if job.state == J.COMPLETED:
            return f'✓ Primed {when}' + (f' · {model}' if model else '')
        reason = (result.get('error') or full or job.state).split(' · ')[-1]
        return f'✗ {when} · {reason[:60]}'


    # ========================================================== Agent editor
    def _build_agent(self):
        frame, body = section('Scheduled agent session', 'Start a new session, or resume/fork an exact historical '
                                                         'conversation (use "Schedule…" on a Sessions row to prefill).')
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.target_label = plain_label('New session', 'MutedText', wrap=False)
        self.clear_session_btn = QPushButton('Switch to new session')
        self.clear_session_btn.clicked.connect(lambda: self.set_session(None))
        self.action_combo = QComboBox()
        self.agent_combo = QComboBox()
        self.agent_combo.addItem('Configure manually','')
        for agent in self.settings['agents']:
            if agent.get('enabled',True) and agent['account'] in ACTIVE_ACCOUNTS:
                self.agent_combo.addItem(agent['name'],agent['id'])
        self.agent_combo.activated.connect(self._choose_agent)
        self.account_combo = QComboBox()
        for key in ACTIVE_ACCOUNTS:
            self.account_combo.addItem(profile_display_name(key), key)
        if not ACTIVE_ACCOUNTS:
            self.account_combo.addItem('Add an account in Settings', None)
        self.dir_edit = QLineEdit(self.settings['paths'].get('project_dir') or str(Path.home()))
        browse = QPushButton('Browse…')
        browse.clicked.connect(self._browse)
        self.recent_combo = QComboBox()
        self.recent_combo.addItem('Recent folders…', '')
        for d in self.settings.get('recent_directories') or []:
            self.recent_combo.addItem(d, d)
        self.recent_combo.activated.connect(lambda i: self.dir_edit.setText(self.recent_combo.itemData(i)) if self.recent_combo.itemData(i) else None)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(False)
        self.effort_combo = QComboBox()
        self.perm_combo = QComboBox()
        self.perm_warning = plain_label('', 'DangerText')
        self.perm_confirm = QCheckBox('I confirm this job may run unattended with FULL ACCESS (no permission prompts).')
        self.preset_combo = QComboBox()
        self.prompt_edit = QPlainTextEdit()
        self.prompt_edit.setPlaceholderText('Prompt sent as the first message (multiline allowed). '
                                            'Stored encrypted for your Windows user.')
        self.prompt_edit.setFixedHeight(84)
        self.when = WhenPicker(allow_now=True, default_minutes=self.settings['default_minutes'])
        self.allow_shared = QCheckBox('Allow even if another agent was launched into this folder recently')
        self.allow_uncertain = QCheckBox('Allow when live-session state cannot be established')
        self.validation = plain_label('', 'MutedText')
        self.preview_label = plain_label('', 'MutedText')
        check_btn = QPushButton('Validate && preview')
        check_btn.clicked.connect(self._validate)
        self.schedule_btn = QPushButton('Schedule')
        self.schedule_btn.setEnabled(bool(ACTIVE_ACCOUNTS))
        self.schedule_btn.setObjectName('PrimaryButton')
        self.schedule_btn.clicked.connect(self._schedule_agent)
        r = 0
        self.google_id = QLineEdit()
        self.google_id.setPlaceholderText('Optional conversation UUID')
        self.google_list = QPushButton('List Gemini sessions')
        self.google_list.clicked.connect(self._gemini_list)
        grid.addWidget(QLabel('Agent'),r,0)
        grid.addLayout(row(self.agent_combo,self.google_id,self.google_list,None),r,1)
        r += 1
        grid.addWidget(QLabel('Conversation'), r, 0)
        grid.addLayout(row(self.target_label, self.clear_session_btn, None), r, 1)
        r += 1
        grid.addWidget(QLabel('Action'), r, 0)
        grid.addLayout(row(self.action_combo, QLabel('Account'), self.account_combo, None), r, 1)
        r += 1
        grid.addWidget(QLabel('Directory'), r, 0)
        grid.addLayout(row(self.dir_edit, browse, self.recent_combo), r, 1)
        r += 1
        grid.addWidget(QLabel('Model'), r, 0, Qt.AlignmentFlag.AlignTop)
        model_cell = QVBoxLayout()
        model_cell.setSpacing(6)
        model_cell.addLayout(row(self.model_combo, QLabel('Effort'), self.effort_combo, QLabel('Permissions'),
                                 self.perm_combo, None))
        model_cell.addWidget(self.perm_warning)   # hidden widgets in a box take no space
        model_cell.addWidget(self.perm_confirm)
        grid.addLayout(model_cell, r, 1)
        r += 1
        grid.addWidget(QLabel('Prompt'), r, 0)
        grid.addLayout(row(QLabel('Preset'), self.preset_combo, None), r, 1)
        r += 1
        grid.addWidget(QLabel(''), r, 0)
        grid.addWidget(self.prompt_edit, r, 1)
        r += 1
        grid.addWidget(QLabel('When'), r, 0)
        grid.addWidget(self.when, r, 1)
        r += 1
        grid.addWidget(QLabel('Safety'), r, 0)
        grid.addLayout(row(self.allow_shared, self.allow_uncertain, None), r, 1)
        grid.setColumnStretch(1, 1)
        body.addLayout(grid)
        body.addLayout(row(check_btn, self.schedule_btn, None))
        body.addWidget(self.validation)
        body.addWidget(self.preview_label)
        self.account_combo.activated.connect(lambda _: self.agent_combo.setCurrentIndex(0))
        self.account_combo.currentIndexChanged.connect(self._on_account_changed)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.perm_combo.currentIndexChanged.connect(self._on_perm_changed)
        self.preset_combo.activated.connect(self._on_preset)
        self._refresh_presets()
        self.set_session(None)
        return frame

    def _refresh_presets(self):
        self.preset_combo.clear()
        self.preset_combo.addItem('Custom text', None)
        for p in self.settings.get('prompt_presets') or ['Continue']:
            self.preset_combo.addItem(p, p)

    def _on_preset(self, index):
        text = self.preset_combo.itemData(index)
        if text:
            self.prompt_edit.setPlainText(text)

    def _browse(self):
        start = self.dir_edit.text() if Path(self.dir_edit.text()).is_dir() else str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, 'Agent working directory', start)
        if chosen:
            self.dir_edit.setText(os.path.normpath(chosen))

    def set_session(self, session):
        """Prefill from a Sessions row: exact provider, profile, id and folder."""
        self._session = session
        self.agent_combo.setCurrentIndex(0)
        self.agent_combo.setEnabled(session is None)
        self.google_id.clear()
        self.action_combo.blockSignals(True)
        self.action_combo.clear()
        if session is None:
            self.action_combo.addItem('New session', 'new')
            self.target_label.setText('New session (no existing conversation)')
            self.clear_session_btn.hide()
            self.account_combo.setEnabled(True)
        else:
            self.action_combo.addItem('Resume this conversation', 'resume')
            if session.provider in ('codex','claude'):
                self.action_combo.addItem('Fork it (native, new id)', 'fork')
            label = profile_display_name(session.profile_key)
            self.target_label.setText(f'{label} · {session.session_id} · {session.thread_name[:80]}')
            self.clear_session_btn.show()
            index = self.account_combo.findData(session.profile_key)
            if index < 0:  # legacy Codex home: add it explicitly for this job
                self.account_combo.addItem('Codex · ' + profile_display_name(session.profile_key), session.profile_key)
                index = self.account_combo.count() - 1
            self.account_combo.setCurrentIndex(index)
            self.account_combo.setEnabled(False)   # the account belongs to the conversation
            if session.cwd and Path(session.cwd).is_dir():
                self.dir_edit.setText(session.cwd)
        self.action_combo.blockSignals(False)
        self._on_account_changed()

    def _provider(self):
        return config.provider_of(self.account_combo.currentData())

    def _on_account_changed(self, *_):
        provider = self._provider()
        key = self.account_combo.currentData()
        self.google_id.setVisible(not self._session and provider in ('gemini','agy'))
        self.google_list.setVisible(not self._session and provider == 'gemini')
        self.perm_combo.blockSignals(True)
        self.perm_combo.clear()
        perms = launch.CLAUDE_PERMISSIONS if provider == PROVIDER_CLAUDE else launch.CODEX_PERMISSIONS
        if provider not in ('codex','claude'):
            perms = {'default': ('Native defaults', [])}
        for value, (label, _args) in perms.items():
            self.perm_combo.addItem(label, value)
        self.perm_combo.blockSignals(False)
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        if provider == PROVIDER_CLAUDE:
            for m in launch.CLAUDE_MODELS:
                self.model_combo.addItem(m.capitalize() if m != 'default' else 'Default (your setting)', m)
        elif provider == PROVIDER_CODEX:
            self.model_combo.addItem('Default (profile config)', 'default')
            models = self._models_cache.get(key)
            if models is None:
                self.model_combo.addItem('Loading models from this profile…', None)
                run_async(self, lambda k=key: codex_usage.list_models(k), lambda m, k=key: self._models_loaded(k, m),
                          lambda err, k=key: self._models_loaded(k, []))
            for m in models or []:
                self.model_combo.addItem(m['id'] + ('  (profile default)' if m['default'] else ''), m['id'])
        else:
            self.model_combo.addItem('Default', 'default')
        self.model_combo.blockSignals(False)
        self._on_model_changed()
        self._on_perm_changed()
        a = config.find(self.settings,'agents', self.agent_combo.currentData())
        if a and a['account'] == key:
            for box, name in [(self.model_combo,'model'),(self.effort_combo,'effort'),(self.perm_combo,'permission')]:
                value = a.get(name) or 'default'
                if box.findData(value) < 0:
                    box.addItem(value,value)
                box.setCurrentIndex(box.findData(value))

    def _choose_project(self, *_):
        p = config.find(self.settings,'projects',self.project_combo.currentData())
        if not p:
            return
        self.set_session(None)
        self.project_dir.setText(p['path'])
        self.dir_edit.setText(p['path'])
        self.agent_combo.setCurrentIndex(max(0,self.agent_combo.findData(p.get('default_agent'))))
        self._choose_agent()

    def _choose_agent(self, *_):
        a = config.find(self.settings,'agents', self.agent_combo.currentData())
        if not a:
            return
        self.account_combo.setCurrentIndex(self.account_combo.findData(a['account']))
        p = config.find(self.settings,'projects',a.get('project'))
        if p:
            self.project_dir.setText(p['path'])
            self.dir_edit.setText(p['path'])
            self.project_combo.setCurrentIndex(self.project_combo.findData(p['id']))
        self.prompt_edit.setPlainText(a.get('preset',''))
        self._on_account_changed()

    def _gemini_list(self):
        from core import tools, environment
        import subprocess
        cwd = self.dir_edit.text()
        def query():
            argv = tools.command('gemini',self.settings['paths']) + ['--list-sessions']
            p = subprocess.run(argv, cwd=cwd, env=environment.clean(), capture_output=True,
                               timeout=25, creationflags=tools.HIDDEN, encoding='utf8',errors='replace')
            if p.returncode:
                raise ValueError('Unavailable')
            return p.stdout
        def show(text):
            from PyQt6.QtWidgets import QInputDialog
            lines = [l for l in text.splitlines() if l.strip()]
            value,ok = QInputDialog.getItem(self,'Gemini CLI','Choose a session with a UUID',lines,0,False)
            if ok:
                import re
                match = re.search(r'[0-9a-fA-F-]{36}',value)
                if match:
                    self.google_id.setText(match[0])
                else:
                    self.status.emit('Use /resume in Gemini CLI. This version lists changing indices.')
        run_async(self,query,show,lambda _: self.status.emit('Session list unavailable. Check Gemini sign-in.'))

    def _models_loaded(self, key, models):
        self._models_cache[key] = models
        if self.account_combo.currentData() == key:
            self._on_account_changed()
        if not models:
            self.status.emit(f'Could not read the model list for {profile_display_name(key)}; only Default is offered.')

    def _on_model_changed(self, *_):
        provider, model = self._provider(), self.model_combo.currentData()
        self.effort_combo.clear()
        self.effort_combo.addItem('Default', 'default')
        if provider == PROVIDER_CLAUDE:
            if model != 'haiku':
                for e in launch.CLAUDE_EFFORTS[1:]:
                    self.effort_combo.addItem(e, e)
        else:
            models = self._models_cache.get(self.account_combo.currentData()) or []
            spec = next((m for m in models if m['id'] == model), None)
            for e in (spec['efforts'] if spec else []):
                self.effort_combo.addItem(e + (' (model default)' if spec and e == spec.get('default_effort') else ''), e)

    def _on_perm_changed(self, *_):
        dangerous = self.perm_combo.currentData() in launch.DANGEROUS_PERMISSIONS
        flag = ('--dangerously-skip-permissions' if self._provider() == PROVIDER_CLAUDE else
                '--dangerously-bypass-approvals-and-sandbox')
        self.perm_warning.setText(f'⚠ FULL ACCESS uses {flag}: the agent can run any command and modify any file '
                                  'without asking. Use only for folders and prompts you trust.' if dangerous else '')
        self.perm_warning.setVisible(dangerous)
        self.perm_confirm.setVisible(dangerous)
        if not dangerous:
            self.perm_confirm.setChecked(False)

    def _spec(self):
        if self.model_combo.currentData() is None:
            raise ValueError('Models are still loading.')
        if not self._provider():
            raise ValueError('Add an account in Settings first.')
        project = next((p['id'] for p in self.settings['projects'] if Path(p['path'])==Path(self.dir_edit.text())), '')
        google = self.google_id.text().strip() if self._provider() in ('gemini','agy') else ''
        return launch.LaunchSpec(
            agent_id=self.agent_combo.currentData() or '', project_id=project,
            provider=self._provider(), profile_key=self.account_combo.currentData(),
            action='resume' if google else self.action_combo.currentData() or 'new',
            session_id=self._session.session_id if self._session else google,
            cwd=self.dir_edit.text().strip(), model=self.model_combo.currentData() or 'default',
            effort=self.effort_combo.currentData() or 'default', permission=self.perm_combo.currentData() or 'default',
            prompt=self.prompt_edit.toPlainText())

    def _preflight_async(self, spec, then):
        claude_status = self.automation.claude_status or getattr(self.usage, 'claude_status', {})
        quota = self.usage.latest.get(spec.profile_key) if self.usage else None
        writers = {} if self.allow_shared.isChecked() else self.automation.recent_writers()

        def work():
            live_claude = live_sessions.claude_live_sessions(claude_config_dir()) if spec.provider == PROVIDER_CLAUDE else {}
            codex_live = (live_sessions.codex_live_state() if spec.provider == PROVIDER_CODEX and spec.action == 'resume'
                          else None)
            unattended = self.when.value()['mode'] != 'now'
            return launch.preflight(spec, live_claude, codex_live, claude_status, quota, unattended, writers)
        self.validation.setText('Validating…')
        run_async(self, work, then, lambda err: self.validation.setText('Validation failed: ' + err))

    def _show_check(self, spec, result):
        color = '#f38ba8' if result.errors else ('#f9e2af' if (result.warnings or result.uncertain) else '#a6e3a1')
        self.validation.setStyleSheet(f'color: {color};')
        self.validation.setText(result.summary())
        self.preview_label.setText(launch.describe(spec) + '\n' + launch.preview(spec))

    def _validate(self):
        try:
            spec = self._spec()
        except ValueError as error:
            self.validation.setText(str(error))
            return
        self._preflight_async(spec, lambda result: self._show_check(spec, result))

    def _schedule_agent(self):
        try:
            spec = self._spec()
            self.automation._due(self.when.value())   # validates the time before any checks run
        except ValueError as error:
            QMessageBox.warning(self, 'Schedule', str(error))
            return
        dangerous = spec.permission in launch.DANGEROUS_PERMISSIONS
        if dangerous and not self.perm_confirm.isChecked():
            QMessageBox.warning(self, 'Full access not confirmed',
                                'Tick the full-access confirmation to schedule this job with full access.')
            return

        def after_check(result):
            self._show_check(spec, result)
            if result.errors:
                QMessageBox.warning(self, 'Cannot schedule', result.summary())
                return
            text = (f'{launch.describe(spec)}\n\nWhen: {self.when.preview.text()}\n\nPrompt:\n'
                    f'{spec.prompt[:600] or "(none)"}\n\n{result.summary()}')
            box = QMessageBox(QMessageBox.Icon.Warning if dangerous else QMessageBox.Icon.Question,
                              'Confirm scheduled agent', text, parent=self)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
            confirmation = ''
            if dangerous:
                confirmation = f"Full access confirmed by {os.environ.get('USERNAME', 'user')} at {J.format_local(time.time())}"
            try:
                job = self.automation.schedule_agent(spec, self.when.value(), confirmation,
                                                     self.allow_uncertain.isChecked(), self.allow_shared.isChecked())
            except ValueError as error:
                QMessageBox.warning(self, 'Cannot schedule', str(error))
                return
            self._remember_dir(spec.cwd)
            self.status.emit(f'Scheduled: {job.title} — {job.local_text}')
            self.jobs.refresh_jobs()
        self._preflight_async(spec, after_check)

    def _remember_dir(self, path):
        def change(settings):
            recent = [p for p in (settings.get('recent_directories') or []) if p != path]
            settings['recent_directories'] = [path] + recent[:9]
        try:
            self.settings = update_settings(change)
        except OSError:
            pass
