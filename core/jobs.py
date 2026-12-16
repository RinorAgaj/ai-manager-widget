"""Durable automation jobs and the scheduler core.

Semantics (documented in docs/DECISIONS.md):
  * The manager must be running for jobs to fire. Nothing is installed in
    Windows Task Scheduler, no wake timers, no services.
  * Agent jobs are durable (SQLite, WAL) and survive manager restarts. Their
    prompts are sealed with per-user DPAPI. No account secrets are stored.
  * Delayed-power jobs are session-scoped: a manager restart turns a
    pending one into 'expired' -- never a surprise keystroke or shutdown.
  * Duration jobs count down on the monotonic clock while the manager runs
    (immune to wall-clock changes); exact-time jobs follow the local wall
    clock (DST-aware via the OS). Every job also stores an absolute UTC due
    time for restart recovery.
  * A job that becomes due more than its grace period late (sleep, lock,
    manager closed, automations paused, clock jump) is marked 'missed' and
    waits for explicit approval. Backlogs never fire on startup or unlock.
  * Claiming is atomic (UPDATE ... WHERE state='scheduled'); a job left in
    'dispatching' by a crash becomes 'uncertain' and is never re-sent
    automatically, because the child may already have started.
  * One launch per execution. No retries, loops or keep-alive turns.
  * Cost stays flat as history grows: lists filter by state/kind in SQL,
    each sealed payload is decrypted once per process (memo keyed by the
    sealed text, so a changed payload is decrypted again), and finished jobs
    older than 30 days are purged.
  * The once-a-second scheduler tick normally runs no SQL at all: every write
    goes through this store and bumps `revision`; query results are cached
    per revision. The owning (GUI) thread keeps one connection open; worker
    threads use short-lived ones. A failed transaction is always rolled back.
"""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional

from core import dpapi

KIND_AGENT, KIND_POWER, KIND_PRIMER, KIND_MESSAGE = 'agent', 'power', 'primer', 'message'
SCHEDULED, DISPATCHING, SPAWNING, LAUNCHED, RUNNING, EXITED = (
    'scheduled', 'dispatching', 'spawning', 'launched', 'running', 'exited')
COMPLETED, FAILED, CANCELLED, MISSED, BLOCKED, UNCERTAIN, EXPIRED = (
    'completed', 'failed', 'cancelled', 'missed', 'blocked', 'uncertain', 'expired')
PENDING_STATES = {SCHEDULED}
REVIEW_STATES = {MISSED, BLOCKED, UNCERTAIN}
ACTIVE_STATES = {DISPATCHING, SPAWNING, LAUNCHED, RUNNING}
FINAL_STATES = {EXITED, COMPLETED, FAILED, CANCELLED, EXPIRED}
GRACE_SECONDS = {KIND_AGENT: 120, KIND_POWER: 60, KIND_PRIMER: 120, KIND_MESSAGE: 120}
MAX_CONCURRENT_DISPATCH = 1
HISTORY_DAYS = 30
_MEMO_LIMIT = 4000

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  due_at REAL NOT NULL, mode TEXT NOT NULL, duration_s REAL, local_text TEXT NOT NULL DEFAULT '',
  tz TEXT NOT NULL DEFAULT '', durable INTEGER NOT NULL DEFAULT 1,
  payload TEXT NOT NULL, confirmation TEXT NOT NULL DEFAULT '',
  outcome TEXT NOT NULL DEFAULT '', claimed_by TEXT NOT NULL DEFAULT '', claimed_at REAL,
  record_path TEXT NOT NULL DEFAULT '', host_pid INTEGER, session_ref TEXT NOT NULL DEFAULT '',
  cwd_key TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, at REAL, text TEXT);
"""


@dataclass
class Job:
    id: str
    kind: str
    state: str
    title: str
    created_at: float
    updated_at: float
    due_at: float
    mode: str
    duration_s: Optional[float]
    local_text: str
    tz: str
    durable: bool
    payload: dict
    confirmation: str = ''
    outcome: str = ''
    claimed_by: str = ''
    claimed_at: Optional[float] = None
    record_path: str = ''
    host_pid: Optional[int] = None
    session_ref: str = ''
    cwd_key: str = ''
    events: List[str] = field(default_factory=list)


# ------------------------------------------------------------------ timing
def local_tz_name(now: Optional[float] = None) -> str:
    return datetime.fromtimestamp(now or time.time()).astimezone().tzname() or 'local time'


def next_exact_time(hhmm: str, now: Optional[float] = None, date_text: str = '') -> float:
    """Epoch for the next local HH:MM (or a given YYYY-MM-DD HH:MM).

    Uses the OS local-time rules (time.mktime), so DST is applied for the
    target date. A non-existent local time (spring-forward gap) is normalised
    by the OS; callers display the resulting full local date/time.
    """
    now = time.time() if now is None else now
    try:
        hour, minute = (int(x) for x in hhmm.strip().split(':'))
    except ValueError:
        raise ValueError('Time must use 24-hour HH:MM format.') from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError('Time must use 24-hour HH:MM format (00:00-23:59).')
    if date_text:
        try:
            day = datetime.strptime(date_text.strip(), '%Y-%m-%d')
        except ValueError:
            raise ValueError('Date must use YYYY-MM-DD.') from None
        target = time.mktime(day.replace(hour=hour, minute=minute).timetuple()[:8] + (-1,))
        if target <= now:
            raise ValueError('That date and time is in the past.')
        return target
    today = datetime.fromtimestamp(now)
    candidate = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
    target = time.mktime(candidate.timetuple()[:8] + (-1,))
    if target <= now:
        candidate = candidate + timedelta(days=1)
        target = time.mktime(candidate.timetuple()[:8] + (-1,))
    return target


def format_local(epoch: float) -> str:
    dt = datetime.fromtimestamp(epoch).astimezone()
    return dt.strftime('%a %Y-%m-%d %H:%M:%S ') + (dt.tzname() or '')


def format_remaining(seconds: float) -> str:
    total = max(0, int(-(-seconds // 1)))
    return f'{total // 3600:02d}:{(total // 60) % 60:02d}:{total % 60:02d}'


# ------------------------------------------------------------------- store
class JobStore:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()
        self._plain = {}          # sealed payload text -> decrypted JSON text
        self._owner = threading.get_ident()
        self._db = None           # the owning thread's persistent connection
        self.revision = 0         # bumped by every write made through this store
        self._cache = {}          # (revision, query) -> rows
        self._data_version = None # SQLite's counter of commits by OTHER connections
        with self._connect() as db:
            db.executescript(SCHEMA)

    def _open(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _connect(self):
        """The owner thread reuses one connection; other threads get a fresh one."""
        if threading.get_ident() == self._owner:
            if self._db is None:
                self._db = self._open()
            db, temporary = self._db, False
        else:
            db, temporary = self._open(), True
        try:
            yield db
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
        finally:
            if temporary:
                db.close()

    def close(self):
        if self._db is not None and threading.get_ident() == self._owner:
            self._db.close()
            self._db = None

    def _changed(self):
        with self._lock:
            self.revision += 1
            self._cache.clear()

    def _query(self, sql, values=()):
        """SELECT rows as dicts; cached on the owner thread until anything changes.

        Writes through this store bump `revision`; commits from any other
        connection (worker threads, another store on the same file) change
        SQLite's `PRAGMA data_version`, which is checked first (no disk I/O)."""
        if threading.get_ident() != self._owner:
            with self._connect() as db:
                return [dict(r) for r in db.execute(sql, values).fetchall()]
        with self._connect() as db:
            version = db.execute('PRAGMA data_version').fetchone()[0]
        if version != self._data_version:
            self._data_version = version
            self._changed()
        key = (self.revision, sql, tuple(values))
        rows = self._cache.get(key)
        if rows is None:
            with self._connect() as db:
                rows = [dict(r) for r in db.execute(sql, values).fetchall()]
            with self._lock:
                if key[0] == self.revision:
                    if len(self._cache) > 64:
                        self._cache.clear()
                    self._cache[key] = rows
        return rows

    @staticmethod
    def _seal(payload: dict) -> str:
        return dpapi.protect(json.dumps(payload))

    def _unseal(self, text: str) -> dict:
        plain = self._plain.get(text)
        if plain is None:
            try:
                plain = dpapi.unprotect(text)
            except (OSError, ValueError):
                return {'_unreadable': True}
            if len(self._plain) >= _MEMO_LIMIT:
                self._plain.clear()
            self._plain[text] = plain
        try:
            return json.loads(plain)      # a fresh dict every time: callers may change it
        except ValueError:
            return {'_unreadable': True}

    def _row(self, row) -> Job:
        data = dict(row)              # a copy: cached rows are never changed
        data['payload'] = self._unseal(data['payload'])
        data['durable'] = bool(data['durable'])
        return Job(**data)

    def add(self, kind, due_at, mode, payload, title='', duration_s=None, durable=True, confirmation='',
            session_ref='', cwd_key='', now=None) -> Job:
        now = time.time() if now is None else now
        job_id = uuid.uuid4().hex
        with self._lock, self._connect() as db:
            db.execute('INSERT INTO jobs (id,kind,state,title,created_at,updated_at,due_at,mode,duration_s,local_text,'
                       'tz,durable,payload,confirmation,session_ref,cwd_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (job_id, kind, SCHEDULED, title, now, now, due_at, mode, duration_s, format_local(due_at),
                        local_tz_name(due_at), int(durable), self._seal(payload), confirmation, session_ref, cwd_key))
            self._event(db, job_id, now, f'Scheduled for {format_local(due_at)}')
        self._changed()
        return self.get(job_id)

    def _event(self, db, job_id, at, text):
        db.execute('INSERT INTO events (job_id, at, text) VALUES (?,?,?)', (job_id, at, text))

    def get(self, job_id, events: bool = True) -> Optional[Job]:
        rows = self._query('SELECT * FROM jobs WHERE id=?', (job_id,))
        if not rows:
            return None
        job = self._row(rows[0])
        if events:
            job.events = [f"{datetime.fromtimestamp(r['at']).strftime('%Y-%m-%d %H:%M:%S')}  {r['text']}"
                          for r in self._query('SELECT at, text FROM events WHERE job_id=? ORDER BY id', (job_id,))]
        return job

    @staticmethod
    def _where(states=None, kinds=None):
        clauses, values = [], []
        for column, wanted in (('state', states), ('kind', kinds)):
            if wanted:
                wanted = [wanted] if isinstance(wanted, str) else list(wanted)
                clauses.append(f'{column} IN ({",".join("?" for _ in wanted)})')
                values += wanted
        return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', values

    def list(self, states=None, kinds=None) -> List[Job]:
        where, values = self._where(sorted(states) if states else None, sorted(kinds) if kinds else None)
        return [self._row(r) for r in self._query(f'SELECT * FROM jobs{where} ORDER BY due_at', values)]

    def count(self, states=None, kinds=None) -> int:
        where, values = self._where(sorted(states) if states else None, sorted(kinds) if kinds else None)
        return int(self._query(f'SELECT COUNT(*) AS n FROM jobs{where}', values)[0]['n'])

    def signature(self) -> int:
        """Change detector for views: bumps with every write (no I/O)."""
        return self.revision

    def transition(self, job_id, expected, new_state, outcome=None, now=None, **fields) -> bool:
        """Atomic compare-and-set; returns False if another actor moved it."""
        now = time.time() if now is None else now
        expected = {expected} if isinstance(expected, str) else set(expected)
        sets, values = ['state=?', 'updated_at=?'], [new_state, now]
        if outcome is not None:
            sets.append('outcome=?')
            values.append(outcome)
        for key, value in fields.items():
            if key == 'payload':
                value = self._seal(value)
            sets.append(f'{key}=?')
            values.append(value)
        marks = ','.join('?' for _ in expected)
        with self._lock, self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute(f'UPDATE jobs SET {", ".join(sets)} WHERE id=? AND state IN ({marks})',
                             values + [job_id] + list(expected))
            if cur.rowcount == 1:
                self._event(db, job_id, now, f'{new_state}' + (f': {outcome}' if outcome else ''))
            db.execute('COMMIT')
            changed = cur.rowcount == 1
        if changed:
            self._changed()
        return changed

    def update_payload(self, job_id, payload: dict) -> None:
        """Replace a job's (sealed) payload without changing its state."""
        sealed = self._seal(payload)
        with self._lock, self._connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (sealed, job_id))
        self._changed()

    def claim(self, job_id, owner, now=None) -> bool:
        now = time.time() if now is None else now
        return self.transition(job_id, SCHEDULED, DISPATCHING, now=now, claimed_by=owner, claimed_at=now)

    def get_meta(self, key, default=''):
        rows = self._query('SELECT value FROM meta WHERE key=?', (key,))
        return rows[0]['value'] if rows else default

    def set_meta(self, key, value):
        with self._lock, self._connect() as db:
            db.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, str(value)))
        self._changed()

    def purge_final(self, older_than_days=HISTORY_DAYS, now=None) -> int:
        """Forget finished jobs (and their events) older than the history window."""
        now = time.time() if now is None else now
        cutoff = now - older_than_days * 86400
        with self._lock, self._connect() as db:
            ids = [r['id'] for r in db.execute('SELECT id FROM jobs WHERE updated_at<? AND state IN (%s)' %
                                               ','.join('?' for _ in FINAL_STATES), [cutoff] + list(FINAL_STATES))]
            db.execute('BEGIN IMMEDIATE')
            for job_id in ids:
                db.execute('DELETE FROM events WHERE job_id=?', (job_id,))
                db.execute('DELETE FROM jobs WHERE id=?', (job_id,))
            db.execute('COMMIT')
        if ids:
            self._changed()
        return len(ids)


# --------------------------------------------------------------- scheduler
class SchedulerCore:
    """Clock-injected decision logic. Dispatchers run elsewhere (threads)."""

    def __init__(self, store: JobStore, owner: str, wall: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.store, self.owner, self.wall, self.mono = store, owner, wall, mono
        self.mono_deadline: Dict[str, float] = {}
        self._last_wall, self._last_mono = wall(), mono()
        self.clock_notes: List[str] = []

    @property
    def paused(self) -> bool:
        return self.store.get_meta('paused', '0') == '1'

    def set_paused(self, paused: bool):
        self.store.set_meta('paused', '1' if paused else '0')

    def recover_on_start(self):
        """Crash/restart reconciliation. Never re-sends anything."""
        now = self.wall()
        for job in self.store.list():
            if job.state in (DISPATCHING, SPAWNING):
                self.store.transition(job.id, (DISPATCHING, SPAWNING), UNCERTAIN, now=now,
                                      outcome='Manager stopped while launching. Check whether a terminal opened '
                                              'before approving a new run.')
            elif job.state == SCHEDULED and not job.durable:
                self.store.transition(job.id, SCHEDULED, EXPIRED, now=now,
                                      outcome='Manager restarted; session-scoped action was not kept.')
            elif job.state == SCHEDULED:
                if job.mode == 'duration' and job.duration_s:
                    # Keep lateness (negative remaining) so an overdue job is
                    # recognised as missed, never fired as a startup backlog.
                    self.mono_deadline[job.id] = self.mono() + (job.due_at - now)

    def register(self, job: Job):
        if job.mode == 'duration' and job.duration_s is not None:
            self.mono_deadline[job.id] = self.mono() + max(0.0, job.due_at - self.wall())

    def remaining(self, job: Job) -> float:
        if job.id in self.mono_deadline:
            return self.mono_deadline[job.id] - self.mono()
        return job.due_at - self.wall()

    def _check_clock(self):
        wall, mono = self.wall(), self.mono()
        drift = (wall - self._last_wall) - (mono - self._last_mono)
        if abs(drift) > 90:
            self.clock_notes.append(f'Wall clock changed by {int(drift)}s at {format_local(wall)}; '
                                    'duration timers kept their monotonic countdown.')
        self._last_wall, self._last_mono = wall, mono

    def due_jobs(self) -> List[Job]:
        """Jobs that should fire now. Late jobs become 'missed' instead."""
        self._check_clock()
        now = self.wall()
        ready = []
        in_flight = self.store.count(states={DISPATCHING})
        for job in self.store.list(states={SCHEDULED}):
            remaining = self.remaining(job)
            if remaining > 0:
                continue
            lateness = -remaining
            if self.paused:
                self.store.transition(job.id, SCHEDULED, MISSED, now=now,
                                      outcome='Became due while automations were paused.')
                self.mono_deadline.pop(job.id, None)
                continue
            if lateness > GRACE_SECONDS.get(job.kind, 60):
                self.store.transition(job.id, SCHEDULED, MISSED, now=now,
                                      outcome=f'Due {format_local(job.due_at)}; {int(lateness)}s late '
                                              '(sleep, lock, clock change or manager closed). Approve to run.')
                self.mono_deadline.pop(job.id, None)
                continue
            if in_flight + len(ready) >= MAX_CONCURRENT_DISPATCH:
                continue  # bounded execution; stays scheduled for the next tick
            if self.store.claim(job.id, self.owner, now=now):
                self.mono_deadline.pop(job.id, None)
                ready.append(self.store.get(job.id))
        return ready

    def approve_missed(self, job_id) -> bool:
        """Explicit user approval: run a missed/blocked/uncertain job now."""
        now = self.wall()
        ok = self.store.transition(job_id, REVIEW_STATES, SCHEDULED, now=now, outcome='Approved by user',
                                   due_at=now, mode='now', local_text=format_local(now))
        if ok:
            self.mono_deadline.pop(job_id, None)
        return ok

    def cancel(self, job_id) -> bool:
        """Cancel pending, review, or still-validating jobs.

        A job in 'dispatching' (pre-launch validation) can still be cancelled:
        the dispatcher must move it to 'spawning' atomically before starting a
        process, which fails once it is cancelled. From 'spawning' on, the
        launch is committed; cancelling never kills a launched agent.
        """
        ok = self.store.transition(job_id, PENDING_STATES | REVIEW_STATES | {DISPATCHING}, CANCELLED,
                                   now=self.wall(), outcome='Cancelled by user')
        self.mono_deadline.pop(job_id, None)
        return ok
