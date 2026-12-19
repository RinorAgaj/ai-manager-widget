"""First run and Settings use one staged configuration editor."""
from copy import deepcopy
import os
from pathlib import Path
import subprocess

from PyQt6.QtCore import Qt, QProcess, QProcessEnvironment, QTimer
from PyQt6.QtWidgets import (QDialog, QWidget, QLabel, QVBoxLayout, QPushButton,
    QCheckBox, QComboBox, QMessageBox, QFileDialog, QGridLayout, QStackedWidget, QFormLayout, QLineEdit,
    QListWidget, QDialogButtonBox, QPlainTextEdit, QSpinBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QInputDialog)
from core import config as c, tools, startup, app_paths, environment
from ui.components import row, plain_label, scroll_page, run_async
from ui.styles import DARK_STYLESHEET


def button(name, fn, primary=False):
    b = QPushButton(name)
    b.setAutoDefault(False)
    b.clicked.connect(lambda: fn())
    if primary:
        b.setObjectName('PrimaryButton')
    return b


def check(name, value):
    w = QCheckBox(name)
    w.setChecked(bool(value))
    return w


def choice(items, current=None):
    w = QComboBox()
    for label, value in items:
        w.addItem(label, value)
    w.setCurrentIndex(max(0, w.findData(current)))
    return w


def picker(field, folder=False):
    def browse():
        path = (QFileDialog.getExistingDirectory(field, 'Choose folder') if folder else
                QFileDialog.getOpenFileName(field, 'Select executable', '', 'Applications (*.exe)')[0])
        if path:
            field.setText(os.path.normpath(path))
    return row(field, button('Browse…', browse))


def ask(parent, title, text):
    msg = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    msg.setTextFormat(Qt.TextFormat.PlainText)
    msg.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    msg.setDefaultButton(QMessageBox.StandardButton.Cancel)
    return msg.exec() == QMessageBox.StandardButton.Yes


class Setup(QDialog):
    titles = ['Choose tools', 'Accounts and agents', 'Projects and GitHub', 'Desktop preferences', 'Review changes']

    def __init__(self, parent=None, detect=True):
        super().__init__(parent)
        self.setWindowTitle('AI Manager + Widget')
        self.setStyleSheet(DARK_STYLESHEET + '''
            QDialog, QScrollArea > QWidget > QWidget { background-color:#11111b; }
            QTableWidget, QListWidget { background:#1e1e2e; gridline-color:#45475a; border-radius:6px; }
            QHeaderView::section { background:#313244; padding:4px; color:#cdd6f4; }
        ''')
        self.resize(920, 696)
        area = self.screen().availableGeometry()
        self.resize(min(area.width()-32, self.width()), min(area.height()-60, self.height()))
        self.original = c.load_settings()
        self.data = deepcopy(self.original)
        self.info = {}
        self.worker = self.proc = None
        self.closing = False
        self.detect = detect
        self.start_state = startup.status() if detect else {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(26, 22, 26, 20)
        outer.setSpacing(12)
        self.progress = QLabel()
        self.progress.setStyleSheet('font-weight:700; color:#89dceb;')
        self.heading = QLabel()
        self.heading.setStyleSheet('font-weight:700; font-size:23px;')
        outer.addWidget(self.progress)
        outer.addWidget(self.heading)
        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)
        for build in (self.tools_page, self.people_page, self.projects_page, self.desktop_page, self.review_page):
            content = QWidget()
            layout = QVBoxLayout(content)
            layout.setSpacing(10)
            build(layout)
            layout.addStretch()
            self.pages.addWidget(scroll_page(content))
        self.message = plain_label('')
        self.message.setStyleSheet('color:#f9e2af;')
        outer.addWidget(self.message)
        self.back = button('Back', lambda: self.move_to(self.pages.currentIndex()-1))
        self.skip = button('Skip', self.skip_page)
        self.next = button('Next', self.advance, True)
        self.stop = button('Cancel operation', self.cancel_op)
        self.stop.hide()
        outer.addLayout(row(button('Cancel', self.reject), self.stop, None, self.back, self.skip, self.next))
        self.move_to(0)
        self.finish.setCurrentIndex(0)
        if detect:
            QTimer.singleShot(0, self.recheck)

    def tools_page(self, layout):
        layout.addWidget(plain_label('Select any combination, or continue offline with Notes and Automations. '
            'A tool stays optional even if it is missing. Gemini CLI is being replaced by Antigravity.'))
        self.picks, self.states = {}, {}
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        for i, key in enumerate(list(c.PROVIDERS) + ['git','gh','node','autohotkey','jq']):
            if key in c.PROVIDERS:
                item = check(tools.LABELS[key], any(x['provider']==key and x['enabled'] for x in self.data['accounts']))
                self.picks[key] = item
            else:
                item = QLabel(tools.LABELS[key])
            grid.addWidget(item, i, 0)
            label = plain_label('Select an .exe in Agents' if key == 'custom' else 'Unchecked')
            self.states[key] = label
            grid.addWidget(label, i, 1)
            if key != 'custom':
                grid.addWidget(button('Browse…', lambda k=key: self.browse_tool(k)), i, 2)
                grid.addWidget(button('Install / repair', lambda k=key: self.install(k)), i, 3)
        layout.addLayout(grid)
        layout.addLayout(row(button('Recheck', self.recheck), button('Start offline', self.offline), None))
        layout.addWidget(plain_label('Git and GitHub CLI enable repository browsing and cloning. Gemini npm builds need Node.js. '
            'Keep Active uses AutoHotkey v2. The optional Claude usage bridge needs Git Bash and jq.'))
        t = QTableWidget(len(tools.CAPABILITIES), len(tools.HEADERS))
        t.setHorizontalHeaderLabels(tools.HEADERS)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.verticalHeader().hide()
        for i, values in enumerate(tools.CAPABILITIES):
            for j, value in enumerate(values):
                t.setItem(i, j, QTableWidgetItem(value))
        t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        t.horizontalHeader().setStretchLastSection(True)
        t.setMinimumHeight(210)
        layout.addWidget(t)
        layout.addWidget(plain_label('Live delivery needs a verified open session. Custom commands and Google tools '
            'can launch now or on a schedule. Check usage in the native tool when limits are unavailable.'))

    def work(self, fn, done, message):
        if self.worker or self.proc:
            self.message.setText('Another check is running. Please retry in a moment.')
            return
        self.message.setText(message)

        def finish(value, failed=False):
            self.worker = None
            if self.closing:
                super(Setup,self).reject()
                return
            if failed:
                self.message.setText('Check failed. Verify your path, network or login and retry.')
                return
            self.message.clear()
            done(value)
        self.worker = run_async(None, fn, finish, lambda _: finish(None, True))

    def recheck(self):
        paths = dict(self.data['paths'])

        def scan():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(5) as pool:
                return dict(zip(tools.PACKAGES, pool.map(lambda k: tools.detect(k, paths), tools.PACKAGES)))

        def show(results):
            self.info = results
            for key, (ok, version) in results.items():
                self.states[key].setText(('Detected  ' if ok else '') + version)
                self.states[key].setStyleSheet('color:' + ('#a6e3a1' if ok else '#bac2de'))
                self.states[key].setToolTip(paths.get(key+'_exe','Automatic detection'))
            if self.pages.currentIndex() == 4:
                self.review()
        self.work(scan, show, 'Checking installed versions locally…')

    def browse_tool(self, key):
        path = QFileDialog.getOpenFileName(self, 'Choose ' + tools.LABELS[key], '', 'Applications (*.exe)')[0]
        if path:
            self.data['paths'][key+'_exe'] = os.path.normpath(path)
            self.recheck()
        elif self.data['paths'].get(key+'_exe') and ask(self, 'Tool path', 'Restore automatic detection?'):
            self.data['paths'].pop(key+'_exe')
            self.recheck()

    def install(self, key):
        try:
            repair = self.info.get(key, (False,))[0]
            cmd = tools.install_command(key, self.data['paths'], repair)
        except (ValueError, tools.cli.ResolveError) as e:
            self.message.setText(str(e) + ' Install App Installer for WinGet, or select a local executable.')
            return
        source = ('npm registry with package integrity checks' if key == 'gemini' else
                  'WinGet catalog with installer hash verification')
        if ask(self, 'Repair tool' if repair else 'Install optional tool',
               f'{"Reinstall" if repair else "Install"} {tools.PACKAGES[key]} using the {source}?\n\n'
               'This separate installation may change PATH or request elevation. It stays installed if you cancel setup. '
               'Review the publisher and license before continuing.\n\n' + subprocess.list2cmdline(cmd)):
            self.operation(cmd, environment.clean(), self.recheck, 'Installing ' + tools.LABELS[key])

    def operation(self, argv, env, done, title):
        if self.proc or self.worker:
            self.message.setText('Wait for the current operation, then retry.')
            return
        proc = self.proc = QProcess(self)
        pe = QProcessEnvironment()
        for k,v in env.items():
            pe.insert(k,v)
        proc.setProcessEnvironment(pe)
        proc.setWorkingDirectory(str(app_paths.data_dir()))
        proc.setStandardOutputFile(QProcess.nullDevice())
        proc.setStandardErrorFile(QProcess.nullDevice())
        self.stop.show()
        self.message.setText(title + '…')
        self.cancelled = False

        def finish(code):
            if self.proc is not proc:
                return
            self.stop.hide()
            self.proc = None
            proc.deleteLater()
            if code or self.cancelled:
                self.message.setText(('Cancelled.' if self.cancelled else f'{title} failed ({code}).') +
                    ' Check permissions, sign-in and connectivity. Recheck before retrying. Partial files may remain.')
            else:
                try:
                    done()
                except OSError:
                    self.message.setText('Folder changed. The download was kept separately.')
        proc.finished.connect(lambda code, _: finish(code))
        proc.errorOccurred.connect(lambda err: finish(-1) if err == QProcess.ProcessError.FailedToStart else None)
        proc.start(argv[0], argv[1:])

    def cancel_op(self):
        if self.proc:
            self.cancelled = True
            pid = self.proc.processId()
            if pid:
                taskkill = Path(os.environ['SystemRoot']) / 'System32/taskkill.exe'
                try:
                    subprocess.run([str(taskkill),'/PID',str(pid),'/T','/F'],capture_output=True,
                                   env=environment.clean(),creationflags=tools.HIDDEN,timeout=5)
                except (OSError,subprocess.TimeoutExpired):
                    pass
            if self.proc:
                self.proc.kill()

    def reject(self):
        if self.proc:
            self.cancel_op()
            return
        if self.worker and not self.parent():
            self.closing = True
            self.message.setText('Finishing the local check before closing…')
            return
        super().reject()

    def offline(self):
        for w in self.picks.values():
            w.setChecked(False)
        self.sync_picks()
        self.move_to(2)

    def sync_picks(self):
        for provider, w in self.picks.items():
            accounts = [a for a in self.data['accounts'] if a['provider']==provider]
            if w.isChecked() and not accounts:
                a = c.make_account(provider)
                self.data['accounts'].append(a)
                self.data['agents'].append(dict(id=c.uid(), name=a['name'], account=a['id'], enabled=True))
            elif w.isChecked() and not any(a['enabled'] for a in accounts):
                accounts[0]['enabled'] = True
            elif not w.isChecked():
                for a in accounts:
                    a['enabled'] = False


    def list_block(self, layout, key, title, add):
        listing = QListWidget()
        listing.setFixedHeight(100)
        self.lists[key] = listing
        layout.addLayout(row(QLabel(title), None, button(add, lambda: self.edit_item(key, True)),
                             button('Edit', lambda: self.edit_item(key)),
                             button('Remove', lambda: self.remove(key)),
                             button('↑', lambda: self.reorder(key,-1)), button('↓', lambda: self.reorder(key,1))))
        listing.itemDoubleClicked.connect(lambda _: self.edit_item(key))
        layout.addWidget(listing)

    def people_page(self, layout):
        self.lists = {}
        layout.addWidget(plain_label('Choose an account to connect. Sign-in happens in the native application. '
            'Advanced supports separate Codex homes and additional custom commands.'))
        self.list_block(layout, 'accounts', 'Accounts', 'Advanced · add')
        layout.addLayout(row(button('Sign in…', self.login), button('Test connection', self.status), None))
        self.list_block(layout, 'agents', 'Named agents', 'Add agent')
        layout.addWidget(plain_label('Double-click an agent to edit its defaults. Set project assignments on the next page. '
            'Test launches from Agent Control after saving. Never enter passwords, tokens or keys here.'))

    def selected(self, key):
        i = self.lists[key].currentRow()
        return self.data[key][i] if i >= 0 else None

    def login(self, gh=False):
        account = {'provider':'gh'} if gh else self.selected('accounts')
        if not account:
            return
        try:
            tools.login(account, self.data['paths'])
            self.message.setText('Complete native sign-in, then test the connection. No message has been sent.')
        except (OSError, ValueError, tools.cli.ResolveError) as e:
            self.message.setText('Unable to open sign-in. ' + str(e))

    def status(self):
        account = self.selected('accounts')
        if account:
            self.work(lambda: tools.status(account, self.data['paths']), self.message.setText,
                      'Checking native sign-in…')

    def refresh_lists(self):
        for key, w in self.lists.items():
            i = max(0, w.currentRow())
            w.clear()
            for obj in self.data[key]:
                info = obj.get('path') or obj.get('home') or obj.get('exe') or ''
                if key == 'agents':
                    info = (c.find(self.data,'accounts',obj['account']) or {}).get('name','')
                w.addItem(('' if obj.get('enabled',True) else '[Disabled]  ') + obj['name'] + '    ' + info)
            w.setCurrentRow(min(i,w.count()-1))
        for p,w in self.picks.items():
            w.setChecked(any(a['provider']==p and a['enabled'] for a in self.data['accounts']))

    def reorder(self, key, delta):
        i = self.lists[key].currentRow()
        items = self.data[key]
        if i >= 0 and 0 <= i+delta < len(items):
            items.insert(i+delta,items.pop(i))
            self.refresh_lists()
            self.lists[key].setCurrentRow(i+delta)

    def remove(self, key):
        obj = self.selected(key)
        if not obj:
            return
        if not ask(self,'Remove from AI Manager + Widget', 'Remove this entry and its dependent assignments? '
                   'Account removal also removes its agent definitions. Provider files and folders stay in place. '
                   'Affected queued jobs will require review.'):
            return
        self.data[key].remove(obj)
        if key == 'accounts':
            self.data['agents'] = [a for a in self.data['agents'] if a['account'] != obj['id']]
        for a in self.data['agents']:
            if a.get('project') == obj['id']:
                a['project'] = ''
        for p in self.data['projects']:
            if not c.find(self.data, 'agents', p.get('default_agent')):
                p['default_agent'] = ''
        self.refresh_lists()

    def edit_item(self, key, add=False):
        obj = {'id':c.uid()} if add else self.selected(key)
        if obj is None:
            return
        if add and key == 'accounts':
            provider, ok = QInputDialog.getItem(self, 'Advanced', 'Isolated account', ['codex','custom'], 0, False)
            if not ok:
                return
            obj = c.make_account(provider, home=str(app_paths.data_dir() / 'profiles' / obj['id']))
        if key == 'projects' and add:
            path = QFileDialog.getExistingDirectory(self, 'Add project')
            if path:
                self.add_folder(Path(path))
            return
        if key == 'agents' and not self.data['accounts']:
            self.message.setText('Choose a tool first.')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('AI Manager + Widget')
        dialog.setMinimumWidth(565)
        form = QFormLayout(dialog)
        fields = {}
        name = QLineEdit(obj.get('name',''))
        form.addRow('Name',name)
        enabled = check('Enabled', obj.get('enabled',True))
        if key != 'projects':
            form.addRow('', enabled)
        if key == 'accounts':
            form.addRow('Provider', QLabel(tools.LABELS[obj['provider']]))
            fields['color'] = QLineEdit(obj['color'])
            form.addRow('Color',fields['color'])
            if obj['home']:
                fields['home'] = QLineEdit(obj['home'])
                form.addRow('Profile folder',picker(fields['home'],True))
        elif key == 'projects':
            fields['path'] = QLineEdit(obj['path'])
            form.addRow('Folder',picker(fields['path'],True))
            fields['default_agent'] = choice([('Choose at launch','')] +
                [(a['name'],a['id']) for a in self.data['agents'] if a.get('enabled',True) and
                 a.get('project','') in ('',obj['id'])],obj.get('default_agent'))
            form.addRow('Default agent',fields['default_agent'])
        else:
            fields['account'] = choice([(x['name'],x['id']) for x in self.data['accounts']],obj.get('account'))
            form.addRow('Account',fields['account'])
            fields['project'] = choice([('Any project','')] + [(p['name'],p['id']) for p in self.data['projects']],
                                       obj.get('project'))
            form.addRow('Project',fields['project'])
            fields['exe'] = QLineEdit(obj.get('exe',''))
            fields['exe'].setPlaceholderText('Use detected tool · required for custom commands')
            form.addRow('Executable',picker(fields['exe']))
            args = QPlainTextEdit('\n'.join(obj.get('args',[])))
            args.setFixedHeight(74)
            args.setPlaceholderText('One argument per line. Custom placeholders include\n{project}  {prompt}  {model}  {effort}')
            form.addRow('Arguments',args)
            for k in ['model','effort','preset']:
                fields[k] = QLineEdit(obj.get(k,''))
                form.addRow(k.title(),fields[k])
            fields['permission'] = QComboBox()

            def permissions():
                provider = c.find(self.data,'accounts',fields['account'].currentData())['provider']
                fields['permission'].clear()
                perms = {'codex':['default','workspace-write','read-only'],'claude':['default','plan','acceptEdits','auto']}.get(provider,{'default':None})
                fields['permission'].addItems([p for p in perms if p != 'bypass'])
                fields['permission'].setCurrentText(obj.get('permission','default'))
            fields['account'].currentIndexChanged.connect(permissions)
            permissions()
            form.addRow('Permission',fields['permission'])
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        form.addRow(controls)
        while dialog.exec():
            updated = dict(obj, name=name.text().strip(), enabled=enabled.isChecked())
            for k,w in fields.items():
                updated[k] = w.currentData() if isinstance(w,QComboBox) else w.text().strip()
            if key == 'agents':
                updated.update(args=args.toPlainText().splitlines(),permission=fields['permission'].currentText())
            stage = deepcopy(self.data)
            if add:
                stage[key].append(updated)
            else:
                c.find(stage,key,obj['id']).update(updated)
            try:
                c.validate(stage)
                if updated.get('exe'):
                    tools.selected(updated['exe'])
                if key == 'projects' and not Path(updated['path']).is_dir():
                    raise ValueError('Select an existing folder.')
            except ValueError as e:
                QMessageBox.warning(self,'Check entry',str(e))
                continue
            self.data = stage
            self.refresh_lists()
            break

    def projects_page(self, layout):
        layout.addWidget(plain_label('Add local folders without signing in. Edit a project to assign a default agent.'))
        self.list_block(layout, 'projects', 'Project folders', 'Add folder…')
        self.identity = plain_label('Optional GitHub connection through GitHub CLI')
        layout.addWidget(self.identity)
        layout.addLayout(row(button('Browser sign-in…',lambda: self.login(True)),
                             button('Check identity',lambda: self.github(False)),
                             button('Browse repositories',lambda: self.github(True)),None))
        self.repos = QListWidget()
        self.repos.setMinimumHeight(145)
        layout.addWidget(self.repos)
        layout.addLayout(row(button('Clone selected…', self.clone), None))
        layout.addWidget(plain_label('Clone creates a local copy immediately. Cancelling setup will leave it intact.'))

    def add_folder(self, path):
        path = path.resolve()
        if any(Path(p['path']) == path for p in self.data['projects']):
            self.message.setText('That folder is already listed.')
            return
        self.data['projects'].append(dict(id=c.uid(),name=path.name or str(path),path=str(path)))
        self.refresh_lists()

    def github(self, browse):
        self.repos.clear()
        self.identity.setText('No verified identity')
        def show(value):
            user,names = value
            self.identity.setText('Connected as ' + user)
            self.repos.addItems(names)
        self.work(lambda: tools.github(self.data['paths'],browse),show,'Connecting to github.com…')

    def clone(self):
        item = self.repos.currentItem()
        if not item:
            self.message.setText('Browse and select a repository first.')
            return
        folder = QFileDialog.getExistingDirectory(self,'Choose parent folder')
        if not folder:
            return
        dest = Path(folder) / item.text().split('/')[-1]
        try:
            argv,env,tmp = tools.clone_command(self.data['paths'],item.text(),dest)
        except (ValueError, tools.cli.ResolveError) as e:
            self.message.setText(str(e))
            return
        if ask(self,'Confirm clone',f'{self.identity.text()}\nClone {item.text()} into {dest}?'):
            def done():
                tmp.rename(dest)
                self.add_folder(dest)
                self.message.setText('Project cloned and added.')
            self.operation(argv,env,done,'Cloning repository')


    def desktop_page(self, layout):
        form = QFormLayout()
        self.default_project = QComboBox()
        form.addRow('Default project',self.default_project)
        self.paths = {}
        for k, label, hint in [('vscode_exe','Editor','VS Code'), ('terminal_exe','Terminal','Windows PowerShell'),
                               ('notes_dir','Notes folder','AI Manager + Widget data folder')]:
            self.paths[k] = w = QLineEdit(self.data['paths'].get(k) or '')
            w.setPlaceholderText(hint)
            form.addRow(label,picker(w,k=='notes_dir'))
        self.notifications = check('Collect job updates and replies in the widget',self.data['notifications'])
        self.startup = check('Start with Windows',self.start_state.get('configured'))
        self.startup.setEnabled(bool(self.start_state.get('installable')))
        form.addRow('',self.notifications)
        form.addRow('',self.startup)
        self.poll = choice([('Manual',0)] + [(f'{i} minutes',60*i) for i in (2,5,10,15)],
                           self.data['usage']['codex_poll_seconds'])
        form.addRow('Codex refresh',self.poll)
        self.minutes = QSpinBox()
        self.minutes.setRange(1,1440)
        self.minutes.setValue(self.data['default_minutes'])
        form.addRow('Default delay (minutes)',self.minutes)
        self.offset = QSpinBox()
        self.offset.setRange(2,120)
        self.offset.setValue(self.data['continue_offset_min'])
        form.addRow('Continue after reset (minutes)',self.offset)
        layout.addLayout(form)
        layout.addWidget(QLabel('Widget shortcuts'))
        self.actions = {k:check(k.title(),k in self.data['quick_actions']) for k in c.DEFAULT_SETTINGS['quick_actions']}
        layout.addLayout(row(*self.actions.values(),None))
        layout.addWidget(QLabel('Widget accounts'))
        self.rows = QGridLayout()
        self.row_picks = {}
        layout.addLayout(self.rows)

    def desktop_defaults(self):
        self.default_project.clear()
        self.default_project.addItem('No default','')
        for p in self.data['projects']:
            self.default_project.addItem(p['name'],p['id'])
        default = self.data['default_project'] or (self.data['projects'][0]['id'] if self.data['projects'] else '')
        self.default_project.setCurrentIndex(max(0,self.default_project.findData(default)))
        for w in self.row_picks.values():
            self.rows.removeWidget(w)
            w.deleteLater()
        self.row_picks = {}
        visible = self.data['widget_rows']
        for i,a in enumerate(x for x in self.data['accounts'] if x['enabled']):
            self.row_picks[a['id']] = w = check(a['name'],visible is None or a['id'] in visible)
            self.rows.addWidget(w,i//3,i%3)

    def review_page(self, layout):
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setMinimumHeight(242)
        layout.addWidget(self.summary)
        self.finish = choice([('Open Agent Control','agents'),('Show the desktop widget','widget'),
                              ('Open Overview','overview')], 'overview')
        layout.addLayout(row(QLabel('After setup'),self.finish,None))
        layout.addWidget(plain_label('No prompt, primer or automation runs during setup. '
            'Changing a destination blocks its jobs for review. Settings changes restart AI Manager + Widget.'))

    def review(self):
        d = self.data
        lines = ['Enabled tools']
        for a in d['accounts']:
            if not a['enabled']:
                continue
            result = self.info.get(a['provider'],(False,'Check tool and native sign-in'))
            state = result[1] if result[0] else 'Needs attention · ' + result[1]
            if a['provider']=='custom':
                state = 'Check the executable in Agents'
            lines.append(f"  {a['name']}    {state}")
        if len(lines)==1:
            lines.append('  Offline · Notes and local desktop tools available')
        lines += ['', 'Agents']
        for a in d['agents']:
            lines.append('  ' + a['name'] + ('  ·  disabled' if not a.get('enabled',True) else ''))
        lines += ['', 'Project folders'] + ['  ' + p['path'] for p in d['projects']]
        lines += ['', 'Notes    ' + (d['paths'].get('notes_dir') or 'App data'),
                  'Windows startup    ' + ('On' if self.startup.isChecked() else 'Off'),
                  'Widget    ' + ', '.join(d['quick_actions'])]
        self.summary.setPlainText('\n'.join(lines))

    def move_to(self, n):
        self.pages.setCurrentIndex(n)
        self.progress.setText(f'AI Manager + Widget     /     STEP {n+1} OF 5')
        self.heading.setText(self.titles[n])
        self.back.setEnabled(n>0)
        self.skip.setVisible(n<4)
        self.next.setText('Apply and restart' if n==4 and self.parent() else 'Finish' if n==4 else 'Next')
        self.message.clear()
        if n in (1,2):
            self.refresh_lists()
        if n==3:
            self.desktop_defaults()
        if n==4:
            self.review()

    def skip_page(self):
        self.move_to(self.pages.currentIndex()+1)

    def advance(self):
        n = self.pages.currentIndex()
        try:
            if n==0:
                self.sync_picks()
            if n==3:
                for k,w in self.paths.items():
                    v = w.text().strip()
                    if v and k.endswith('_exe'):
                        tools.selected(v)
                    if v and k=='notes_dir' and not Path(v).is_dir():
                        raise ValueError('Select an existing Notes folder or use app storage.')
                    self.data['paths'][k] = v
                self.data.update(default_project=self.default_project.currentData(), notifications=self.notifications.isChecked(),
                    default_minutes=self.minutes.value(), continue_offset_min=self.offset.value(),
                    widget_rows=[k for k,w in self.row_picks.items() if w.isChecked()],
                    quick_actions=[k for k,w in self.actions.items() if w.isChecked()])
                self.data['usage']['codex_poll_seconds'] = self.poll.currentData()
            if n < 4:
                self.move_to(n+1)
                return
            if self.proc or self.worker:
                raise ValueError('Finish or cancel the current operation first.')
            if self.parent() and not self.parent().can_restart():
                return
            self.apply()
            self.accept()
        except (ValueError, OSError, KeyError) as e:
            self.message.setText(str(e))

    def apply(self):
        fresh = c.load_settings()
        for k,v in self.data.items():
            if isinstance(v,dict):
                fresh[k].update({key:value for key,value in v.items() if self.original[k].get(key)!=value})
                for key in self.original[k].keys()-v.keys():
                    fresh[k].pop(key,None)
            elif v != self.original.get(k):
                fresh[k] = v
        project = c.find(fresh,'projects',fresh['default_project'])
        fresh['paths']['project_dir'] = project['path'] if project else ''
        fresh['configured'] = True
        c.validate(fresh)
        for old in self.original['accounts']:
            if old['provider']=='claude' and old['enabled']:
                updated = c.find(fresh,'accounts',old['id'])
                if (not updated or not updated['enabled'] or old['home'] != updated['home'] or
                        any(self.original['paths'].get(k) != fresh['paths'].get(k) for k in ('git_exe','jq_exe'))):
                    from core import claude_usage
                    if claude_usage.bridge_status()['installed']:
                        raise ValueError('Remove the active Claude bridge in Settings before changing its profile.')
        before = self.start_state.get('configured',False)
        change = self.startup.isChecked() != before and self.startup.isEnabled()
        if change:
            (startup.enable if not before else startup.disable)()
        try:
            c.save_settings(fresh)
        except Exception:
            if change:
                (startup.enable if before else startup.disable)()
            raise
