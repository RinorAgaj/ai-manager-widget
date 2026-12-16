"""Shared automation state: jobs, dispatch, Keep Active, Prevent Sleep.

The main window, widget and tray read this single service; nothing else
schedules or polls. Dispatch of agent jobs (validation needs a process scan)
runs on a worker thread; power actions run on the GUI thread.
"""
import os
import time
import uuid
from typing import Optional

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal

from core import app_paths, jobs as J, launch, power, live_sessions, primer
from core.claude_usage import claude_config_dir
from core import config
from core.config import (PROVIDER_CLAUDE, SESSION_ACCOUNTS, ACTIVE_CODEX_PROFILES, CLAUDE_KEY,
                         profile_display_name)
from core.keep_active import KeepActiveController, PreventSleep

POWER_FINAL_WARNING_SECONDS = 60
PURGE_EVERY_MS = 6 * 3600 * 1000
RECEIPT_CHECK_SECONDS = 5
REPLY_CHECK_SECONDS = 10
REPLY_WATCH_HOURS = 24
LIMIT_WATCH_MS = 120 * 1000
# Job state changes that become in-app notifications (kind, state) -> notification kind.
EVENT_KINDS = {J.COMPLETED: 'sent', J.LAUNCHED: 'sent', J.FAILED: 'failed', J.BLOCKED: 'review', J.MISSED: 'review',
               J.UNCERTAIN: 'review'}


def primer_models(account):
    from core import codex_usage
    return codex_usage.list_models(account)


def primer_registry_path():
    return app_paths.data_dir() / 'primer_sessions.json'


def record_primer_session(result: dict) -> None:
    """Remember any native id a primer produced so Sessions can hide it."""
    import json
    from core.fs_util import atomic_write_text
    sid = (result or {}).get('session_id')
    if not sid:
        return
    path = primer_registry_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = []
    data.append({'provider': result.get('provider'), 'account': result.get('account'), 'session_id': sid.lower(),
                 'at': result.get('finished_at')})
    atomic_write_text(path, json.dumps(data[-500:]))


def primer_session_ids() -> set:
    import json
    try:
        return {(d.get('provider'), d.get('session_id'))
                for d in json.loads(primer_registry_path().read_text(encoding='utf-8'))}
    except (OSError, ValueError):
        return set()


def cwd_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)) if path else ''


def reset_due(quota, window: str, offset_minutes, now: float) -> float:
    """Epoch for "when this account's 5-hour (or weekly) window resets + N min"."""
    if quota is None:
        raise ValueError('Usage for that account has not been read yet.')
    stamp = quota.five_hour_reset_timestamp if window != 'week' else quota.weekly_reset_timestamp
    if not stamp:
        raise ValueError("That account's reset time is not known yet. Refresh usage or pick a time.")
    due = float(stamp) + max(0, int(offset_minutes or 0)) * 60
    if due <= now:
        raise ValueError('That reset time has already passed. Refresh usage or pick a time.')
    return due


class DispatchWorker(QThread):
    finished_job = pyqtSignal(str, str)

    def __init__(self, service, job, parent=None):
        super().__init__(parent)
        self.service, self.job = service, job

    def run(self):
        try:
            if self.job.kind == J.KIND_PRIMER:
                message = self.service.dispatch_primer(self.job)
            elif self.job.kind == J.KIND_MESSAGE:
                message = self.service.dispatch_message(self.job)
            else:
                message = self.service.dispatch_agent(self.job)
        except Exception as error:  # noqa: BLE001 - every failure becomes a visible job outcome
            message = f'Launch failed: {error}'
            self.service.store.transition(self.job.id, (J.DISPATCHING, J.SPAWNING), J.FAILED, outcome=message)
        self.finished_job.emit(self.job.id, message)


class LimitWatchWorker(QThread):
    """Background look at open sessions for a fresh usage-limit stop."""
    found = pyqtSignal(list)

    def run(self):
        from core import session_queue, winproc
        try:
            if not any(exe.lower() in ('claude.exe', 'codex.exe') for _p, exe in winproc.processes().values()):
                return              # no CLI running: nothing can have just stopped
            online, _recent, _errors = session_queue.discover(limit=0)
        except Exception:  # noqa: BLE001 - best effort, every two minutes
            return
        self.found.emit([(s.to_payload(), s.limit) for s in online if s.limit])


class AutomationService(QObject):
    jobs_changed = pyqtSignal()
    keep_changed = pyqtSignal(dict)
    notice = pyqtSignal(str)
    notification = pyqtSignal(dict)              # in-app notification (core/notifications.py)
    power_warning = pyqtSignal(str, str, float)   # job id, action, deadline epoch
    primer_finished = pyqtSignal(str, bool)       # account key, success

    def __init__(self, db_path=None, parent=None, usage=None):
        super().__init__(parent)
        self.owner = uuid.uuid4().hex
        self.store = J.JobStore(db_path or (app_paths.data_dir() / 'ai_manager.db'))
        self.core = J.SchedulerCore(self.store, self.owner)
        self.core.recover_on_start()
        self.review_targets()
        self.usage = usage
        self.keep = KeepActiveController()
        self.prevent_sleep = PreventSleep()
        self._workers = []
        self._closing = False
        self._signature = None
        self._power_pending = {}
        self.claude_status = {}
        self._keep_sig = None
        self._receipts_at = 0.0
        self._replies_at = 0.0
        self._reply_seen = {}                 # job id -> transcript mtime already looked at (memory only)
        self._job_states = None               # id -> state, for notifications on changes
        self._limit_worker = None
        self.purge_history()
        self.tick_timer = QTimer(self)
        self.tick_timer.timeout.connect(self.tick)
        self.tick_timer.start(1000)
        self.purge_timer = QTimer(self)
        self.purge_timer.timeout.connect(self.purge_history)
        self.purge_timer.start(PURGE_EVERY_MS)
        self.limit_timer = QTimer(self)
        self.limit_timer.timeout.connect(self.watch_limits)
        if SESSION_ACCOUNTS:
            self.limit_timer.start(LIMIT_WATCH_MS)
        launch.cleanup_launch_dir()

    def purge_history(self) -> int:
        """Finished jobs older than 30 days are forgotten (history stays fast)."""
        try:
            return self.store.purge_final()
        except Exception:  # noqa: BLE001 - housekeeping never blocks the scheduler
            return 0

    # ------------------------------------------------------------ queries
    def jobs(self, states=None, kinds=None):
        return self.store.list(states, kinds)

    def pending(self):
        return self.store.list({J.SCHEDULED})

    def remaining(self, job) -> float:
        return self.core.remaining(job)

    def recent_writers(self, exclude: str = '') -> dict:
        """Folders with an agent AI Manager launched that has not exited yet."""
        result = {}
        for job in self.store.list(J.ACTIVE_STATES, {J.KIND_AGENT}):
            if job.id != exclude and job.cwd_key:
                result.setdefault(job.cwd_key, []).append(job.title or job.id[:8])
        return result

    def summary(self) -> dict:
        """Compact widget/tray summary (no I/O beyond the local DB)."""
        pending = sorted(self.pending(), key=self.remaining)
        agent = next((j for j in pending if j.kind == J.KIND_AGENT), None)
        pw = next((j for j in pending if j.kind == J.KIND_POWER), None)
        message = next((j for j in pending if j.kind == J.KIND_MESSAGE), None)
        return {'keep': self.keep_state(), 'paused': self.core.paused,
                'agent': (agent, self.remaining(agent)) if agent else None,
                'power': (pw, self.remaining(pw)) if pw else None,
                'message': (message, self.remaining(message)) if message else None,
                'messages': sum(1 for j in pending if j.kind == J.KIND_MESSAGE),
                'review': self.store.count(J.REVIEW_STATES), 'prevent_sleep': self.prevent_sleep.active}

    def keep_state(self) -> dict:
        state = self.keep.status() if self.keep.running() else {}
        return state or {'phase': 'Idle', 'mode': '', 'remainingMs': 0}

    # --------------------------------------------------------- scheduling
    def _due(self, when: dict, now=None):
        now = now or time.time()
        mode = when.get('mode', 'now')
        if mode == 'now':
            return now, 'now', None
        if mode == 'duration':
            minutes = float(when['minutes'])
            if minutes <= 0 or minutes > 5_000_000:
                raise ValueError('Duration must be a positive number of minutes.')
            return now + minutes * 60, 'duration', minutes * 60
        if mode == 'exact':
            return J.next_exact_time(when['time'], now, when.get('date', '')), 'exact', None
        if mode == 'reset':
            quota = (self.usage.latest if self.usage else {}).get(when.get('account'))
            return reset_due(quota, when.get('window', 'five'), when.get('offset', 0), now), 'reset', None
        if mode == 'epoch':           # an exact moment computed by the caller (e.g. Continue at reset)
            return max(now, float(when['epoch'])), 'reset', None
        raise ValueError('Unknown schedule mode.')

    def review_targets(self):
        settings = config.load_settings()
        for job in self.store.list({J.SCHEDULED}):
            if job.kind not in J.GRACE_SECONDS:
                self.store.transition(job.id, J.SCHEDULED, J.EXPIRED, outcome='Unsupported job type')
                continue
            if job.kind == J.KIND_POWER:
                continue
            payload = job.payload
            spec = payload.get('spec', {})
            key = spec.get('profile_key') or payload.get('account') or payload.get('session', {}).get('account')
            try:
                if payload.get('target') == config.fingerprint(settings, key, spec.get('agent_id'), spec.get('project_id')):
                    continue
            except (ValueError, KeyError, IndexError):
                pass
            self.store.transition(job.id, J.SCHEDULED, J.BLOCKED, outcome='Destination changed. Review and schedule again.')

    def _target_ok(self, job, account, agent='', project=''):
        try:
            if job.payload.get('target') == config.fingerprint(config.load_settings(), account, agent, project):
                return True
        except (ValueError, OSError, KeyError):
            pass
        self.store.transition(job.id, J.DISPATCHING, J.BLOCKED,
                              outcome='Destination changed or disabled. Review and schedule again.')
        return False

    def schedule_agent(self, spec: launch.LaunchSpec, when: dict, confirmation='', allow_uncertain=False,
                       allow_shared_folder=False) -> J.Job:
        launch.build_argv(spec)  # structural validation before anything is stored
        if spec.permission in launch.DANGEROUS_PERMISSIONS and not confirmation:
            raise ValueError('Full-access jobs require an explicit saved confirmation.')
        due, mode, duration = self._due(when)
        ref = f'{spec.provider}:{spec.profile_key}:{spec.session_id.lower()}' if spec.session_id else ''
        job = self.store.add(J.KIND_AGENT, due, mode, {'spec': spec.to_dict(),
                                                        'target': config.fingerprint(config.load_settings(),
                                                            spec.profile_key, spec.agent_id, spec.project_id),
                                                        'allow_uncertain': allow_uncertain,
                                                        'allow_shared_folder': allow_shared_folder},
                             title=launch.describe(spec), duration_s=duration, durable=True,
                             confirmation=confirmation, session_ref=ref, cwd_key=cwd_key(spec.cwd))
        self.core.register(job)
        self.jobs_changed.emit()
        return job

    def schedule_power(self, action: str, when: dict) -> J.Job:
        power.power_command(action)
        due, mode, duration = self._due(when)
        job = self.store.add(J.KIND_POWER, due, mode, {'action': action}, title=f'Power: {action}',
                             duration_s=duration, durable=False)
        self.core.register(job)
        self.jobs_changed.emit()
        return job

    def duplicate(self, job_id, when: dict, confirmation: str = '') -> Optional[J.Job]:
        """Copy an agent job. Full access is never inherited: it needs a new
        confirmation from the user for the new run."""
        job = self.store.get(job_id)
        if not job or job.kind != J.KIND_AGENT or job.payload.get('_unreadable'):
            return None
        spec = launch.LaunchSpec.from_dict(job.payload['spec'])
        return self.schedule_agent(spec, when, confirmation if spec.permission in launch.DANGEROUS_PERMISSIONS else '',
                                   job.payload.get('allow_uncertain', False), job.payload.get('allow_shared_folder', False))

    def needs_confirmation(self, job_id) -> bool:
        job = self.store.get(job_id)
        return bool(job and job.kind == J.KIND_AGENT and not job.payload.get('_unreadable') and
                    job.payload['spec'].get('permission') in launch.DANGEROUS_PERMISSIONS)

    # ------------------------------------------------------- session queue
    def schedule_message(self, session: dict, text: str, when: dict, enter_only: bool = False,
                         if_closed: str = 'resume', permission: str = 'default', confirmation: str = '') -> J.Job:
        """Your own message for one conversation at a chosen time (Session Queue)."""
        from core import console_input, session_queue
        text = console_input.clean_text(text).strip('\n')
        if not enter_only and not text.strip():
            raise ValueError('Type a message, or tick "Only press Enter".')
        if len(text) > launch.MAX_PROMPT_CHARS:
            raise ValueError(f'The message is longer than {launch.MAX_PROMPT_CHARS} characters.')
        provider, account, sid = session.get('provider'), session.get('account'), (session.get('session_id') or '').lower()
        if not live_sessions.UUID_RE.fullmatch(sid):
            raise ValueError('Select a valid conversation ID.')
        if account not in config.SESSION_ACCOUNTS or config.provider_of(account) != provider:
            raise ValueError('Unknown account for this conversation.')
        if if_closed not in ('resume', 'hold'):
            raise ValueError('Unknown choice for a closed session.')
        perms = launch.CLAUDE_PERMISSIONS if provider == PROVIDER_CLAUDE else launch.CODEX_PERMISSIONS
        if permission not in perms:
            raise ValueError('Unknown permission mode.')
        if not enter_only and if_closed == 'resume':
            spec = self._resume_spec(dict(session, session_id=sid), text, permission)
            launch.build_argv(spec, resolve=False)        # e.g. a message that starts with "-"
            if permission in launch.DANGEROUS_PERMISSIONS and not confirmation:
                raise ValueError('Full access needs your explicit confirmation.')
        due, mode, duration = self._due(when)
        title = (('Enter in ' if enter_only else 'Message → ') + session_queue.QueueSession(
            provider, account, sid, session.get('title') or sid[:8]).account_label + ' · ' +
            (session.get('title') or sid[:8])[:70])
        payload = {'session': {k: session.get(k) for k in ('provider', 'account', 'title', 'cwd', 'transcript')},
                   'message': '' if enter_only else text, 'enter_only': bool(enter_only), 'if_closed': if_closed,
                   'permission': permission}
        payload['session']['session_id'] = sid
        if session.get('pid'):
            payload['terminal'] = [session[k] for k in ('pid','created','exe')]
        payload['target'] = config.fingerprint(config.load_settings(), account)
        job = self.store.add(J.KIND_MESSAGE, due, mode, payload, title=title, duration_s=duration, durable=True,
                             confirmation=confirmation if permission in launch.DANGEROUS_PERMISSIONS else '',
                             session_ref=f'{provider}:{account}:{sid}', cwd_key=cwd_key(session.get('cwd') or ''))
        self.core.register(job)
        self.jobs_changed.emit()
        return job

    def pending_messages(self, provider: str, account: str, session_id: str):
        ref = f'{provider}:{account}:{session_id.lower()}'
        return [j for j in self.store.list({J.SCHEDULED} | J.REVIEW_STATES, {J.KIND_MESSAGE}) if j.session_ref == ref]

    @staticmethod
    def _resume_spec(session: dict, text: str, permission: str) -> launch.LaunchSpec:
        cwd = session.get('cwd') or ''
        if not cwd or not os.path.isdir(cwd):
            cwd = os.path.expanduser('~')
        title = f"AI Manager - {(session.get('title') or '')[:40]}"
        return launch.LaunchSpec(provider=session['provider'], profile_key=session['account'], action='resume',
                                 session_id=session['session_id'], cwd=cwd, permission=permission, prompt=text,
                                 title=title)

    def dispatch_message(self, job) -> str:
        """Worker thread. Exactly one delivery path; nothing is ever re-sent."""
        from core import console_input, session_queue
        if job.payload.get('_unreadable'):
            self.store.transition(job.id, J.DISPATCHING, J.FAILED, outcome='Stored message could not be decrypted.')
            return 'Stored message could not be decrypted.'
        p = job.payload
        session, text, enter_only = dict(p['session']), p.get('message') or '', bool(p.get('enter_only'))
        provider, account, sid = session['provider'], session['account'], session['session_id']
        name = profile_display_name(account) if provider == PROVIDER_CLAUDE else 'Codex · ' + profile_display_name(account)
        if not self._target_ok(job, account):
            return 'Blocked: account changed.'
        if config.provider_of(account) != provider or job.session_ref != f'{provider}:{account}:{sid}':
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome='Conversation identity changed.')
            return 'Blocked: conversation changed.'
        live = session_queue.live_lookup(provider, account, sid)
        if live and (live.get('ambiguous') or not live.get('created') or not live.get('pid')
                     or live.get('exe') != provider + '.exe' or (p.get('terminal') and
                     p['terminal'] != [live.get(k) for k in ('pid','created','exe')])):
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome='Terminal changed or ambiguous. Review the session.')
            return 'Blocked: terminal changed or ambiguous.'
        when = J.format_local(time.time())
        if live and (enter_only or provider == PROVIDER_CLAUDE) and not live.get('console', True):
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=(
                'The session is open but not in a terminal that can be typed into (background session).'))
            return f'Blocked: {name} session is not in a terminal.'
        if not live and enter_only:
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED,
                                  outcome='The session was not open in a terminal, so there was nothing to press Enter in.')
            return f'Blocked: the {name} session is not open.'
        if not live and p.get('if_closed') != 'resume':
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=(
                'The session was not open at that time. Approve to try again (it resumes only if you chose so).'))
            return f'Blocked: the {name} session is not open.'
        if not live:
            if session.get('cwd') and not os.path.isdir(session['cwd']):
                self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome='Original folder missing.')
                return 'Blocked: project folder missing.'
            spec = self._resume_spec(session, text, p.get('permission') or 'default')
            if spec.permission in launch.DANGEROUS_PERMISSIONS and not job.confirmation:
                self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome='Full access was not confirmed.')
                return 'Blocked: full access was not confirmed.'
            live_claude = live_sessions.claude_live_sessions(claude_config_dir()) if provider == PROVIDER_CLAUDE else {}
            codex_live = live_sessions.codex_live_state() if provider != PROVIDER_CLAUDE else None
            check = launch.preflight(spec, live_claude, codex_live, self.claude_status,
                                     self.usage.latest.get(account) if self.usage else None, unattended=True)
            if not check.ok or check.uncertain:
                self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=check.summary())
                return f'Blocked: {(check.errors or check.uncertain)[0]}'
            if not self.store.transition(job.id, J.DISPATCHING, J.SPAWNING):
                return 'Cancelled before sending.'
            info = launch.spawn(spec, job.id)
            self.store.transition(job.id, J.SPAWNING, J.LAUNCHED, outcome=(
                f'Session was not open: resumed it in a new terminal with your message ({when}).'),
                record_path=info['record'], host_pid=info['host_pid'], payload=self._watching(p))
            return f'{name}: resumed the session in a new terminal with your message.'
        if not self.store.transition(job.id, J.DISPATCHING, J.SPAWNING):
            return 'Cancelled before sending.'
        where = f"{live.get('host') or 'terminal'}, pid {live.get('pid')}"
        try:
            if provider != PROVIDER_CLAUDE and not enter_only:
                item = session_queue.codex_queue(account, sid, text, session.get('cwd') or '')
                payload = dict(self._watching(p), receipt={'item': item, 'queued_at': time.time()})
                self.store.transition(job.id, J.SPAWNING, J.LAUNCHED, payload=payload, outcome=(
                    f'Queued into the open Codex session ({where}) at {when}; waiting for it to pick the message up.'))
                return f'{name}: message queued into the open session.'
            steps = console_input.plan_steps('' if enter_only else text, enter=True)
            console_input.send(int(live['pid']), live.get('created'), live.get('exe') or '', steps)
        except Exception as error:  # noqa: BLE001 - a failed send is final and visible
            self.store.transition(job.id, J.SPAWNING, J.FAILED, outcome=f'Not sent: {error}')
            return f'{name}: message not sent ({error}).'
        what = 'Pressed Enter' if enter_only else 'Typed your message and pressed Enter'
        outcome = f'{what} in the open session ({where}) at {when}. This confirms delivery, not what the agent did.'
        self.store.transition(job.id, J.SPAWNING, J.COMPLETED, outcome=outcome, payload=self._watching(p))
        return f'{name}: {what.lower()} in the open session.'

    @staticmethod
    def _watching(payload: dict) -> dict:
        """Start watching the conversation for the reply to this message."""
        return dict(payload, watch={'since': time.time() - 5, 'until': time.time() + REPLY_WATCH_HOURS * 3600})

    def _track_replies(self):
        """A delivered message's reply (or a usage-limit stop) becomes a notification."""
        from core import session_queue
        now = time.time()
        if now - self._replies_at < REPLY_CHECK_SECONDS:
            return
        self._replies_at = now
        for job in self.store.list({J.LAUNCHED, J.RUNNING, J.COMPLETED, J.EXITED}, {J.KIND_MESSAGE}):
            watch = job.payload.get('watch') or {}
            if not watch or watch.get('done'):
                continue
            session = job.payload.get('session') or {}
            path = session.get('transcript') or ''
            if now > watch.get('until', 0) or not path:
                self.store.update_payload(job.id, dict(job.payload, watch=dict(watch, done=True)))
                continue
            try:
                st = os.stat(path)
                stamp = (st.st_size, st.st_mtime_ns)   # mtime alone lags while the CLI keeps the file open
            except OSError:
                continue
            if stamp == self._reply_seen.get(job.id):
                continue                       # nothing new written since the last look
            self._reply_seen[job.id] = stamp
            try:
                found = session_queue.find_reply(session.get('provider'), path, float(watch.get('since') or 0))
            except OSError:
                continue
            if found:
                self.store.update_payload(job.id, dict(job.payload, watch=dict(watch, done=True)))
                self._reply_seen.pop(job.id, None)
                self._emit_session_event(found, session, job)

    def _emit_session_event(self, found: dict, session: dict, job=None):
        from core import session_queue
        who = session_queue.QueueSession.from_payload(session)
        name = f"{who.account_label} · {(session.get('title') or '')[:60]}"
        if found['kind'] == 'reply':
            self.notification.emit({'kind': 'reply', 'title': f'{name} replied', 'body': found.get('text') or '(no text)',
                             'session': session, 'key': f"reply:{job.id if job else session.get('session_id')}"})
        else:
            limit = found['limit']
            self.notification.emit({'kind': 'limit', 'title': f'{name} stopped at the usage limit',
                             'body': session_queue.limit_text(limit), 'session': session, 'limit': limit,
                             'key': f"limit:{session.get('provider')}:{session.get('account')}:{session.get('session_id')}:{limit.get('resets_at')}"})

    def watch_limits(self):
        """Every two minutes: open sessions that just stopped at a usage limit."""
        if not SESSION_ACCOUNTS or self._closing or (self._limit_worker and self._limit_worker.isRunning()):
            return
        worker = LimitWatchWorker(self)
        worker.found.connect(lambda items: [self._emit_session_event({'kind': 'limit', 'limit': limit}, session)
                                            for session, limit in items if limit.get('resets_at') is None or
                                            float(limit['resets_at']) > time.time()])
        self._limit_worker = worker
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _job_events(self):
        """Turn job state changes into notifications (no polling of their own)."""
        jobs = {j.id: j for j in self.store.list()}
        states = {jid: j.state for jid, j in jobs.items()}
        previous, self._job_states = self._job_states, states
        if previous is None:
            return                              # first look after start: history is not news
        for jid, state in states.items():
            if previous.get(jid) == state:
                continue
            job = jobs[jid]
            kind = EVENT_KINDS.get(state)
            if kind is None or (job.kind == J.KIND_AGENT and state == J.COMPLETED):
                continue
            if job.kind == J.KIND_PRIMER and state == J.COMPLETED:
                kind = 'primer'
            if job.kind == J.KIND_MESSAGE and state == J.COMPLETED and previous.get(jid) == J.LAUNCHED \
                    and not (job.payload.get('receipt') or {}).get('item'):
                continue                        # resumed-terminal exit bookkeeping, not news
            self.notification.emit({'kind': kind, 'title': job.title, 'body': job.outcome or state,
                             'session': (job.payload.get('session') if job.kind == J.KIND_MESSAGE else None),
                             'key': f'job:{jid}:{state}'})

    def _track_receipts(self):
        """Codex queue receipts: the queued item leaving the queue = picked up."""
        from core import session_queue
        now = time.time()
        if now - self._receipts_at < RECEIPT_CHECK_SECONDS:
            return
        self._receipts_at = now
        for job in self.store.list({J.LAUNCHED}, {J.KIND_MESSAGE}):
            receipt = job.payload.get('receipt') or {}
            if not receipt.get('item'):
                continue
            pending = session_queue.queue_item_pending(job.payload['session']['account'], receipt['item'])
            if pending is False:
                self.store.transition(job.id, J.LAUNCHED, J.COMPLETED, outcome=(
                    f'Picked up by the open Codex session at {J.format_local(now)} '
                    f'(queued {J.format_local(receipt.get("queued_at") or job.updated_at)}).'))

    # ------------------------------------------------------------ primers
    def pending_primer(self, account: str):
        """The primer scheduled for later ('Run now' jobs are not schedules)."""
        return next((j for j in self.store.list({J.SCHEDULED}, {J.KIND_PRIMER})
                     if j.payload.get('account') == account and j.mode != 'now'), None)

    def running_primer(self, account: str):
        """A primer that is running, or queued to run now (Run now / approved)."""
        return next((j for j in self.store.list({J.SCHEDULED} | J.ACTIVE_STATES, {J.KIND_PRIMER})
                     if j.payload.get('account') == account and (j.state != J.SCHEDULED or j.mode == 'now')), None)

    def last_primer(self, account: str):
        done = [j for j in self.store.list(J.FINAL_STATES | J.REVIEW_STATES | J.ACTIVE_STATES, {J.KIND_PRIMER})
                if j.payload.get('account') == account]
        return max(done, key=lambda j: j.updated_at) if done else None

    def schedule_primer(self, account: str, when: dict, replace: bool = False, choice: Optional[dict] = None) -> J.Job:
        """One user-chosen tiny request for one account. Independent per account;
        never checks whether a window is already running (the owner decides)."""
        if account not in SESSION_ACCOUNTS:
            raise ValueError('Primers are available for the active accounts only.')
        existing = self.pending_primer(account)
        if existing:
            if not replace:
                raise ValueError('A primer is already scheduled for this account; cancel or replace it.')
            self.core.cancel(existing.id)
        return self._add_primer(account, when, choice)

    def run_primer_now(self, account: str, choice: Optional[dict] = None) -> J.Job:
        """Interactive 'Run now': one primer through the same job path (history,
        outcome, never retried). A primer scheduled for later is left alone."""
        if account not in SESSION_ACCOUNTS:
            raise ValueError('Primers are available for the active accounts only.')
        if self.running_primer(account):
            raise ValueError('A primer for this account is already running.')
        return self._add_primer(account, {'mode': 'now'}, choice)

    def prime_all_codex(self, choices: Optional[dict] = None) -> list:
        """'Prime all Codex': one 'Run now' primer per Codex account, one after
        another (one dispatch at a time). Accounts with a primer already running
        are skipped. Returns [(account, job or None)]."""
        if self.core.paused:
            raise ValueError('Automations are paused. Resume them to run primers.')
        result = []
        for account in ACTIVE_CODEX_PROFILES:
            if self.running_primer(account):
                result.append((account, None))
                continue
            result.append((account, self._add_primer(account, {'mode': 'now'}, (choices or {}).get(account))))
        return result

    def _add_primer(self, account: str, when: dict, choice: Optional[dict] = None) -> J.Job:
        due, mode, duration = self._due(when)
        name = profile_display_name(account) if account == CLAUDE_KEY else 'Codex · ' + profile_display_name(account)
        payload = {'account': account, 'target': config.fingerprint(config.load_settings(), account)}
        if account != CLAUDE_KEY and (choice or {}).get('model'):
            payload['choice'] = {'model': choice['model'], 'effort': choice.get('effort') or ''}
        job = self.store.add(J.KIND_PRIMER, due, mode, payload, title=f'Window Primer · {name}',
                             duration_s=duration, durable=True)
        self.core.register(job)
        self.jobs_changed.emit()
        return job

    def dispatch_primer(self, job) -> str:
        """Worker thread. Exactly one request; the outcome is final (no retry)."""
        account = job.payload.get('account')
        if not self._target_ok(job, account):
            return 'Blocked: account changed.'
        if account not in SESSION_ACCOUNTS:
            self.store.transition(job.id, J.DISPATCHING, J.FAILED, outcome='Unknown account.')
            return 'Primer failed: unknown account.'
        model = effort = None
        if account != CLAUDE_KEY:
            try:
                plan = primer.plan(account, primer_models(account), job.payload.get('choice'))
                model, effort = plan['model'], plan['effort']
            except Exception as error:  # noqa: BLE001
                self.store.transition(job.id, J.DISPATCHING, J.FAILED, outcome=f'Model list unavailable: {error}')
                self.primer_finished.emit(account, False)
                return f'Primer failed: {error}'
        if not self.store.transition(job.id, J.DISPATCHING, J.SPAWNING):
            return 'Primer cancelled before it ran.'
        result = primer.run(account, model, effort)
        record_primer_session(result)
        when = J.format_local(result['finished_at'])
        used = ', '.join(result.get('models_used') or []) or result.get('model_requested')
        detail = used + (f" · effort {result['effort_requested']}" if result.get('effort_requested') else '')
        if result['ok']:
            tokens = (f" · {result.get('input_tokens')}/{result.get('output_tokens')} tokens"
                      if result.get('input_tokens') is not None else '')
            outcome = f"Primed {when} · {detail}{tokens} · reply {result.get('reply')!r}"
            if result.get('persisted'):
                outcome += ' · NOTE: the CLI saved a session file (hidden in Sessions)'
        else:
            outcome = f"Failed {when} · {detail} · {result.get('error') or 'no result'} (not retried)"
        payload = dict(job.payload)
        payload['result'] = {k: result.get(k) for k in ('ok', 'reply', 'session_id', 'models_used', 'model_requested',
                                                         'effort_requested', 'input_tokens', 'output_tokens',
                                                         'started_at', 'finished_at', 'exit_code', 'error', 'persisted')}
        self.store.transition(job.id, J.SPAWNING, J.COMPLETED if result['ok'] else J.FAILED, outcome=outcome,
                              payload=payload)
        self.primer_finished.emit(account, bool(result['ok']))
        return outcome

    def cancel(self, job_id) -> bool:
        ok = self.core.cancel(job_id)
        self._power_pending.pop(job_id, None)
        self.jobs_changed.emit()
        return ok

    def approve(self, job_id) -> bool:
        ok = self.core.approve_missed(job_id)
        self.jobs_changed.emit()
        return ok

    def set_paused(self, paused: bool):
        self.core.set_paused(paused)
        self.jobs_changed.emit()
        self.notice.emit('Automations paused: nothing will be dispatched.' if paused else 'Automations resumed.')

    def cancel_all_pending(self) -> int:
        count = sum(1 for job in self.pending() if self.core.cancel(job.id))
        self.jobs_changed.emit()
        return count

    # ------------------------------------------------------------ dispatch
    def tick(self):
        if self._closing:
            return
        try:
            for job in self.core.due_jobs():
                if job.kind in (J.KIND_AGENT, J.KIND_PRIMER, J.KIND_MESSAGE):
                    worker = DispatchWorker(self, job, self)
                    worker.finished_job.connect(lambda _id, msg: (self.notice.emit(msg), self.jobs_changed.emit()))
                    self._workers.append(worker)
                    worker.finished.connect(lambda w=worker: self._workers.remove(w) if w in self._workers else None)
                    worker.start()
                elif job.kind == J.KIND_POWER:
                    deadline = time.time() + POWER_FINAL_WARNING_SECONDS
                    self._power_pending[job.id] = deadline
                    self.power_warning.emit(job.id, job.payload.get('action', ''), deadline)
                else:
                    self.store.transition(job.id, J.DISPATCHING, J.EXPIRED, outcome='Unsupported job type')
            self._check_power_deadlines()
            self._track_launches()
            self._track_receipts()
            self._track_replies()
            self._emit_keep_if_changed()
            self._emit_if_changed()
        except Exception as error:  # noqa: BLE001 - the timer must keep running
            self.notice.emit(f'Scheduler error: {error}')

    def _emit_keep_if_changed(self):
        """Push Keep Active changes (timed completion, tray, widget) to every view."""
        state = self.keep_state()
        sig = (state.get('phase'), state.get('mode'))
        if sig != self._keep_sig:
            self._keep_sig = sig
            self.keep_changed.emit(state)

    def _emit_if_changed(self):
        sig = self.store.signature()
        if sig != self._signature:
            self._signature = sig
            self._job_events()
            self.jobs_changed.emit()

    def _check_power_deadlines(self):
        now = time.time()
        for job_id, deadline in list(self._power_pending.items()):
            if now < deadline:
                continue
            self._power_pending.pop(job_id, None)
            job = self.store.get(job_id)
            if not job or not self.store.transition(job_id, J.DISPATCHING, J.SPAWNING):
                continue  # cancelled during the final warning
            try:
                message = power.execute_power(job.payload.get('action', ''))
                self.store.transition(job_id, J.SPAWNING, J.COMPLETED, outcome=message)
            except Exception as error:  # noqa: BLE001
                self.store.transition(job_id, J.SPAWNING, J.FAILED, outcome=str(error))
            self.notice.emit(f"Power action {job.payload.get('action')}: {self.store.get(job_id).outcome}")

    def dispatch_agent(self, job) -> str:
        """Runs on a worker thread. Validation again, then exactly one spawn."""
        if job.payload.get('_unreadable'):
            self.store.transition(job.id, J.DISPATCHING, J.FAILED, outcome='Stored job could not be decrypted.')
            return 'Stored job could not be decrypted.'
        spec = launch.LaunchSpec.from_dict(job.payload['spec'])
        if not self._target_ok(job, spec.profile_key, spec.agent_id, spec.project_id):
            return 'Blocked: destination changed.'
        if spec.permission in launch.DANGEROUS_PERMISSIONS and not job.confirmation:
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome='Full access was not confirmed.')
            return 'Blocked: full access was not confirmed.'
        clash = [j for j in self.store.list(J.ACTIVE_STATES) if j.id != job.id and j.session_ref and
                 j.session_ref == job.session_ref and spec.action == 'resume']
        if clash:
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED,
                                  outcome='Another job already launched this session; not starting a second writer.')
            return 'Blocked: session already launched by another job.'
        live_claude = live_sessions.claude_live_sessions(claude_config_dir()) if spec.provider == PROVIDER_CLAUDE else {}
        codex_live = live_sessions.codex_live_state() if (spec.provider == 'codex' and spec.action == 'resume') else None
        writers = {} if job.payload.get('allow_shared_folder') else {
            k: v for k, v in self.recent_writers(exclude=job.id).items() if k == job.cwd_key}
        quota = self.usage.latest.get(spec.profile_key) if self.usage else None
        check = launch.preflight(spec, live_claude, codex_live, self.claude_status, quota, unattended=True,
                                 recent_writers=writers)
        if not check.ok:
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=check.summary())
            return f'Blocked: {(check.errors or check.uncertain)[0]}'
        if check.uncertain and not job.payload.get('allow_uncertain'):
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=check.summary())
            return 'Blocked: live-session state is uncertain. Review the job.'
        if writers:
            self.store.transition(job.id, J.DISPATCHING, J.BLOCKED, outcome=check.summary())
            return 'Blocked: another agent was launched into this folder recently.'
        if not self.store.transition(job.id, J.DISPATCHING, J.SPAWNING):
            return 'Cancelled before launch.'
        info = launch.spawn(spec, job.id)
        self.store.transition(job.id, J.SPAWNING, J.LAUNCHED, outcome='Terminal opened; waiting for the agent to start.',
                              record_path=info['record'], host_pid=info['host_pid'])
        return f'Launched: {profile_display_name(spec.profile_key)} in {spec.cwd}'

    def launch_now(self, spec: launch.LaunchSpec, confirmation='', allow_uncertain=False) -> J.Job:
        """Interactive 'open now' goes through the same job path for history.
        allow_uncertain is set only after the user saw and accepted that warning."""
        return self.schedule_agent(spec, {'mode': 'now'}, confirmation, allow_uncertain=allow_uncertain,
                                   allow_shared_folder=True)

    def _track_launches(self):
        for job in self.store.list({J.LAUNCHED, J.RUNNING}, {J.KIND_AGENT, J.KIND_MESSAGE}):
            if not job.record_path:
                continue          # a queued Codex message has a receipt instead (_track_receipts)
            record = launch.read_record(job.record_path)
            state = record.get('state')
            if state == 'started' and job.state == J.LAUNCHED:
                self.store.transition(job.id, J.LAUNCHED, J.RUNNING, outcome=f"Agent process running (pid {record.get('pid')}).")
            elif state == 'exited':
                self.store.transition(job.id, {J.LAUNCHED, J.RUNNING}, J.EXITED,
                                      outcome=f"Agent exited with code {record.get('exit_code')} (this is not a task-completion signal).")
            elif state == 'failed':
                self.store.transition(job.id, {J.LAUNCHED, J.RUNNING}, J.FAILED, outcome=record.get('error') or 'Launch failed.')
            elif job.host_pid and time.time() - job.updated_at > 20 and live_sessions.process_creation_filetime(job.host_pid) is None:
                self.store.transition(job.id, {J.LAUNCHED, J.RUNNING}, J.EXITED,
                                      outcome='Terminal was closed; agent lifecycle after that is unknown.')

    # --------------------------------------------------------- keep active
    def keep_start(self, timed: bool, minutes=None):
        self.keep.start(timed, minutes)
        self.keep_changed.emit(self.keep_state())

    def keep_pause_resume(self):
        state = self.keep_state().get('phase')
        if state == 'Active':
            self.keep.pause()
        elif state == 'Paused':
            self.keep.resume()
        self.keep_changed.emit(self.keep_state())

    def keep_stop(self):
        self.keep.stop()
        self.keep_changed.emit(self.keep_state())

    # ------------------------------------------------------------ lifetime
    def active_summary_for_exit(self) -> str:
        lines = []
        phase = self.keep_state().get('phase')
        if phase in ('Active', 'Paused'):
            lines.append(f'Keep Active is {phase.lower()} and will stop.')
        if self.prevent_sleep.active:
            lines.append('Prevent Sleep will be released.')
        for job in self.pending():
            if job.kind in (J.KIND_AGENT, J.KIND_MESSAGE, J.KIND_PRIMER):
                lines.append(f'Scheduled {job.kind} stays saved and runs only when AI Manager is open again '
                             f'(if more than {J.GRACE_SECONDS[job.kind]}s late it will wait for approval): {job.title}')
            else:
                lines.append(f'Pending {job.kind} action will be discarded: {job.title}')
        running = self.store.list({J.LAUNCHED, J.RUNNING})
        if running:
            lines.append(f'{len(running)} launched agent terminal(s) keep running; AI Manager never closes them.')
        return '\n'.join(lines)

    def begin_shutdown(self):
        self._closing = True
        self.tick_timer.stop()
        self.limit_timer.stop()
        self.keep.shutdown()
        if self.prevent_sleep.active:
            self.prevent_sleep.set(False)
        for job in self.pending():
            if not job.durable:
                self.store.transition(job.id, J.SCHEDULED, J.EXPIRED, outcome='AI Manager exited.')

    def has_running_workers(self) -> bool:
        limit = self._limit_worker
        try:
            limit_running = bool(limit and limit.isRunning())
        except RuntimeError:                   # already deleted by deleteLater
            limit_running = False
        return limit_running or any(w.isRunning() for w in self._workers)
