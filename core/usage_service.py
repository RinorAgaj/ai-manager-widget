"""One shared allowance service for the main window, widget and scheduler.

Cadences are deliberately separate:
  * local redraw      -- views re-render cached objects (widget 30 s, cards 1 s)
  * local observation -- Claude snapshot files: file-watcher + 30 s re-read
  * remote metadata   -- Codex app-server polls (default 300 s, configurable),
                         never overlapping, per-profile backoff, sequential
Claude has no manager-originated remote polling at all.
"""
import threading
import time
from typing import Dict, Optional

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal, QFileSystemWatcher

from core import codex_usage, claude_usage, app_paths
from core.config import (ACTIVE_CODEX_PROFILES, ACTIVE_ACCOUNTS, CLAUDE_KEY, PROFILES, load_settings)
from core.quota_tracker import ProfileQuotaData, _copy_last_known_into

BACKOFF_START, BACKOFF_MAX = 60, 1800

# Serialises manager-owned Codex metadata processes with gated transfers: the
# transfer gate refuses while ANY codex process runs, so a transfer first takes
# this lock (waiting for an in-flight poll) and polls skip while it is held.
metadata_gate = threading.Lock()


class TransferHold:
    """Context manager used around Codex copy/restore/repair operations."""

    def __init__(self, timeout: float = 45.0):
        self.timeout = timeout

    def __enter__(self):
        if not metadata_gate.acquire(timeout=self.timeout):
            raise ValueError('A Codex usage refresh is still running; retry in a moment.')
        return self

    def __exit__(self, *exc):
        metadata_gate.release()


def copy_last_known(quota: ProfileQuotaData, prev: ProfileQuotaData) -> None:
    _copy_last_known_into(quota, prev)
    for name in ('provider', 'source', 'five_hour_window_minutes', 'weekly_window_minutes',
                 'limit_reached', 'ordinary_usage_allowed'):
        setattr(quota, name, getattr(prev, name))


class CodexPollState:
    """Pure per-profile cache/backoff bookkeeping (unit-testable)."""

    def __init__(self):
        self.last_known: Dict[str, ProfileQuotaData] = {}
        self.backoff_until: Dict[str, float] = {}
        self.failures: Dict[str, int] = {}

    def poll(self, key: str, reader=codex_usage.read_profile, now=None) -> ProfileQuotaData:
        now = time.time() if now is None else now
        cfg = PROFILES[key]
        quota = ProfileQuotaData(profile_key=key, display_name=cfg.display_name, color=cfg.color,
                                 provider='codex', source='app-server')
        prev = self.last_known.get(key)
        until = self.backoff_until.get(key, 0)
        if now < until:
            if prev:
                copy_last_known(quota, prev)
                quota.is_stale = True
            quota.status_message = f'Backoff active ({int(until - now)}s)' + (' - showing last successful quota' if prev else '')
            return quota
        try:
            data = reader(key)
            codex_usage.apply_rate_limits(quota, data['rate_limits'], data.get('account'))
        except Exception as error:  # noqa: BLE001 - provider failures stay per-profile
            failures = self.failures.get(key, 0) + 1
            self.failures[key] = failures
            self.backoff_until[key] = now + min(BACKOFF_MAX, BACKOFF_START * (2 ** (failures - 1)))
            quota.is_online = False
            message = str(error) if isinstance(error, (codex_usage.AppServerError, ValueError)) else type(error).__name__
            if prev:
                copy_last_known(quota, prev)
                quota.is_stale = True
                quota.status_message = f'[Stale] {message} - showing last successful quota'
            else:
                quota.status_message = message
            return quota
        if prev and prev.account_id and quota.account_id and prev.account_id != quota.account_id:
            self.last_known.pop(key, None)  # different account: never mix
        self.failures.pop(key, None)
        self.backoff_until.pop(key, None)
        self.last_known[key] = quota
        return quota


class CodexPollWorker(QThread):
    profile_polled = pyqtSignal(str, object)

    def __init__(self, state: CodexPollState, keys, parent=None):
        super().__init__(parent)
        self.state, self.keys = state, list(keys)

    def run(self):
        for key in self.keys:
            if self.isInterruptionRequested():
                return
            # Never overlap a gated transfer; skip this cycle for the profile.
            if not metadata_gate.acquire(blocking=False):
                return
            try:
                data = self.state.poll(key)
            finally:
                metadata_gate.release()
            self.profile_polled.emit(key, data)


class ClaudeAccountWorker(QThread):
    checked = pyqtSignal(dict)

    def run(self):
        status = claude_usage.auth_status()
        record = claude_usage.record_account(status)
        self.checked.emit({'status': status, 'record': record})


class UsageService(QObject):
    account_updated = pyqtSignal(str, object)     # account key, ProfileQuotaData
    refresh_state = pyqtSignal(bool)              # True while a Codex poll runs
    claude_account = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.settings = load_settings()
        self.state = CodexPollState()
        self.latest: Dict[str, ProfileQuotaData] = {}
        self._worker: Optional[CodexPollWorker] = None
        self._account_worker: Optional[ClaudeAccountWorker] = None
        self._closing = False
        self.last_poll_started: Optional[float] = None
        self.claude_status: dict = {}
        self._claude_key = None

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self.refresh_codex)
        self.set_poll_interval(int((self.settings.get('usage') or {}).get('codex_poll_seconds', 300)))

        self.claude_timer = QTimer(self)
        self.claude_timer.timeout.connect(self.refresh_claude_local)
        self.claude_timer.start(30000)
        self.account_timer = QTimer(self)
        self.account_timer.timeout.connect(self.check_claude_account)
        self.account_timer.start(15 * 60 * 1000)
        self.watcher = QFileSystemWatcher(self)
        try:
            self.watcher.addPath(str(app_paths.claude_usage_dir()))
        except Exception:
            pass
        # The status-line bridge rewrites a snapshot on every Claude render;
        # one re-read after the burst settles is enough.
        self._claude_debounce = QTimer(self)
        self._claude_debounce.setSingleShot(True)
        self._claude_debounce.setInterval(1500)
        self._claude_debounce.timeout.connect(self.refresh_claude_local)
        self.watcher.directoryChanged.connect(lambda _p: self._claude_debounce.start())

    # ------------------------------------------------------------ control
    def poll_interval(self) -> int:
        return self._interval

    def set_poll_interval(self, seconds: int) -> None:
        self._interval = max(0, int(seconds))
        if self._interval and ACTIVE_CODEX_PROFILES:
            self.poll_timer.start(max(60, self._interval) * 1000)
        else:
            self.poll_timer.stop()

    def start(self):
        QTimer.singleShot(0, self.refresh_claude_local)
        QTimer.singleShot(200, self.check_claude_account)
        if self._interval:
            QTimer.singleShot(400, self.refresh_codex)

    def is_polling(self) -> bool:
        return bool(self._worker and self._worker.isRunning())

    def refresh_codex(self):
        if self._closing or not ACTIVE_CODEX_PROFILES or self.is_polling():
            return  # no overlapping polls
        worker = CodexPollWorker(self.state, ACTIVE_CODEX_PROFILES, self)
        worker.profile_polled.connect(self._on_codex)
        self._worker = worker
        self.last_poll_started = time.time()
        self.refresh_state.emit(True)

        def done():
            if self._worker is worker:
                self._worker = None
            worker.deleteLater()
            self.refresh_state.emit(False)
        worker.finished.connect(done)
        worker.start()

    def refresh_all(self):
        self.refresh_codex()
        self.refresh_claude_local()

    def _on_codex(self, key, data):
        self.latest[key] = data
        self.account_updated.emit(key, data)

    def refresh_claude_local(self):
        if CLAUDE_KEY not in ACTIVE_ACCOUNTS:
            return
        if self._closing:
            return
        record = claude_usage.load_account()
        not_before = float(record.get('changed_at') or 0)
        try:
            snap = claude_usage.latest_account_snapshot(not_before=not_before)
        except OSError:
            snap = None
        key = (snap or {}).get('session_id'), (snap or {}).get('evidence_at'), record.get('fingerprint'), int(time.time() // 60)
        if key == self._claude_key and CLAUDE_KEY in self.latest:
            return
        self._claude_key = key
        quota = claude_usage.to_quota(snap, {'plan': record.get('plan')})
        if record.get('logged_in') is False:
            quota.status_message = 'Claude Code is signed out. ' + quota.status_message
        self.latest[CLAUDE_KEY] = quota
        self.account_updated.emit(CLAUDE_KEY, quota)

    def check_claude_account(self):
        if CLAUDE_KEY not in ACTIVE_ACCOUNTS:
            return
        if self._closing or (self._account_worker and self._account_worker.isRunning()):
            return
        worker = ClaudeAccountWorker(self)
        worker.checked.connect(self._on_claude_account)
        self._account_worker = worker

        def done():
            if self._account_worker is worker:
                self._account_worker = None
            worker.deleteLater()
        worker.finished.connect(done)
        worker.start()

    def _on_claude_account(self, info):
        self.claude_status = info.get('status') or {}
        self.claude_account.emit(info)
        self._claude_key = None
        self.refresh_claude_local()
        try:
            claude_usage.prune_snapshots()
        except OSError:
            pass

    # ----------------------------------------------------------- shutdown
    def begin_shutdown(self):
        self._closing = True
        for timer in (self.poll_timer, self.claude_timer, self.account_timer, self._claude_debounce):
            timer.stop()
        if self._worker:
            self._worker.requestInterruption()

    def has_running_workers(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self._worker, self._account_worker))
