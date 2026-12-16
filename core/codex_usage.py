"""Codex allowance via the documented app-server protocol (metadata only).

Mechanism (verified with codex-cli 0.156.0 on 2026-09-23):
  node codex.js app-server   (stdio, newline-delimited JSON-RPC, no "jsonrpc")
  -> initialize {clientInfo} -> initialized
  -> account/read            (account type / plan; no tokens returned)
  -> account/rateLimits/read (primary/secondary windows, reset credits)

The process runs with CODEX_HOME set to exactly one profile home, so the
native client uses that profile's own sign-in. AI Manager never opens
auth.json, never creates a thread or turn, and never calls any mutating
account method: requests are restricted to READ_METHODS below. In particular
`account/rateLimitResetCredit/consume` (which would redeem a banked reset) is
structurally impossible to send from here.

The server is short-lived (spawned per poll, ~2-4 s) rather than persistent,
so it never lingers as a "Codex process" that would permanently block the
conservative session-transfer gate. UsageService serialises polls with
transfers (see transfer_gate) so a poll never overlaps a gated transfer.
"""
import json
import os
import queue
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from core import cli_resolver
from core.config import PROFILES, APP_VERSION, profile_display_name

READ_METHODS = frozenset({'initialize', 'account/read', 'account/rateLimits/read', 'model/list'})
CREATE_NO_WINDOW = 0x08000000


class AppServerError(Exception):
    pass


def child_environment(home: str, base: Optional[dict] = None) -> dict:
    from core.environment import clean
    env = clean(base)
    env['CODEX_HOME'] = home
    return cli_resolver.codex_package_env(env)


class AppServerSession:
    """One short-lived `codex app-server` over stdio for a single profile."""

    def __init__(self, home: str, timeout: float = 25.0, popen=subprocess.Popen):
        self.home = home
        self.timeout = timeout
        self._popen = popen
        self._proc = None
        self._lines: 'queue.Queue[Optional[bytes]]' = queue.Queue()
        self._next_id = 1

    def __enter__(self):
        argv = cli_resolver.codex_argv(['app-server'])
        self._proc = self._popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=child_environment(self.home),
                                 cwd=self.home, creationflags=CREATE_NO_WINDOW)
        threading.Thread(target=self._pump, daemon=True).start()
        self.request('initialize', {'clientInfo': {'name': 'ai_manager', 'title': 'AI Manager',
                                                   'version': APP_VERSION}})
        self._send({'method': 'initialized'})
        return self

    def __exit__(self, *exc):
        self.close()

    def _pump(self):
        try:
            for line in self._proc.stdout:
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def _send(self, message: dict):
        try:
            self._proc.stdin.write((json.dumps(message) + '\n').encode('utf-8'))
            self._proc.stdin.flush()
        except (OSError, ValueError):
            raise AppServerError('Codex app-server closed its input') from None

    def request(self, method: str, params: Optional[dict] = None) -> dict:
        if method not in READ_METHODS:
            raise AppServerError(f'Method {method!r} is not permitted by AI Manager')
        rid = self._next_id
        self._next_id += 1
        message = {'id': rid, 'method': method}
        if params is not None:
            message['params'] = params
        self._send(message)
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerError(f'Timed out waiting for {method}')
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise AppServerError(f'Timed out waiting for {method}') from None
            if line is None:
                raise AppServerError('Codex app-server exited unexpectedly')
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get('id') != rid:
                continue  # notifications (account/updated, ...) are not needed
            if 'error' in msg:
                err = msg['error'] or {}
                raise AppServerError(f"{method} failed: {err.get('message', 'error')}")
            return msg.get('result') or {}

    def close(self):
        proc, self._proc = self._proc, None
        if not proc:
            return
        try:
            proc.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            kill_tree(proc.pid)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


def kill_tree(pid: int) -> None:
    """Terminate a manager-owned process and its children (codex.exe, or node -> codex.exe)."""
    try:
        subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'], capture_output=True,
                       timeout=10, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass


def _window(raw) -> Optional[dict]:
    if not isinstance(raw, dict) or raw.get('usedPercent') is None:
        return None
    used = float(raw['usedPercent'])
    if not 0 <= used <= 100:
        raise ValueError('Quota percentage is invalid.')
    return {'used': used, 'resets_at': raw.get('resetsAt'), 'minutes': raw.get('windowDurationMins')}


def apply_rate_limits(quota, result: dict, account: Optional[dict] = None) -> None:
    """Fill a ProfileQuotaData from one account/rateLimits/read result."""
    snap = (result or {}).get('rateLimits') or {}
    by_id = (result or {}).get('rateLimitsByLimitId') or {}
    if isinstance(by_id, dict) and isinstance(by_id.get('codex'), dict):
        snap = by_id['codex']
    primary, secondary = _window(snap.get('primary')), _window(snap.get('secondary'))
    if primary is None:
        raise ValueError('Primary quota is unavailable.')
    now = datetime.now(timezone.utc)
    quota.provider, quota.source = 'codex', 'app-server'
    quota.is_online, quota.is_stale, quota.has_primary_window = True, False, True
    quota.plan_type = snap.get('planType') or (account or {}).get('planType') or 'unknown'
    quota.account_id = result.get('accountId') or ''
    quota.email = ''  # never needed for display; not retained
    quota.five_hour_used_percent = primary['used']
    quota.five_hour_window_minutes = primary['minutes']
    quota.five_hour_reset_timestamp = primary['resets_at']
    quota.five_hour_reset_seconds = max(0, int(primary['resets_at']) - int(now.timestamp())) if primary['resets_at'] else 0
    if secondary:
        quota.has_secondary_window = True
        quota.weekly_used_percent = secondary['used']
        quota.weekly_window_minutes = secondary['minutes']
        quota.weekly_reset_timestamp = secondary['resets_at']
        quota.weekly_reset_seconds = max(0, int(secondary['resets_at']) - int(now.timestamp())) if secondary['resets_at'] else 0
    else:
        quota.has_secondary_window, quota.weekly_used_percent = False, 0.0
        quota.weekly_reset_timestamp, quota.weekly_reset_seconds = None, 0
    credits = result.get('rateLimitResetCredits') or {}
    quota.banked_resets = int(credits.get('availableCount') or 0)  # display only
    quota.limit_reached = snap.get('rateLimitReachedType')
    quota.ordinary_usage_allowed = result.get('ordinaryUsageAllowed')
    quota.next_reset_seconds = quota.five_hour_reset_seconds
    quota.next_reset_timestamp = quota.five_hour_reset_timestamp
    quota.last_success = now
    quota.last_updated = now
    state = 'limit reached' if quota.ordinary_usage_allowed is False else 'online'
    quota.status_message = f'App-server metadata ({state}; plan {quota.plan_type})'


def read_profile(profile_key: str, session_factory=AppServerSession) -> dict:
    """Return {'account': ..., 'rate_limits': ...} for one profile (blocking)."""
    cfg = PROFILES[profile_key]
    if not os.path.isdir(cfg.home_dir):
        raise AppServerError('Profile home does not exist')
    with session_factory(cfg.home_dir) as server:
        account = server.request('account/read', {}).get('account')
        if not account:
            raise AppServerError(f'{profile_display_name(profile_key)} is signed out')
        limits = server.request('account/rateLimits/read')
    return {'account': account, 'rate_limits': limits}


def list_models(profile_key: str, session_factory=AppServerSession) -> list:
    """Models the selected profile supports (id, efforts, default effort)."""
    cfg = PROFILES[profile_key]
    with session_factory(cfg.home_dir) as server:
        data = server.request('model/list', {}).get('data') or []
    models = []
    for m in data:
        mid = m.get('id') or m.get('model')
        if not mid:
            continue
        efforts = [o.get('reasoningEffort') for o in (m.get('supportedReasoningEfforts') or [])
                   if isinstance(o, dict) and o.get('reasoningEffort')]
        models.append({'id': mid, 'default': bool(m.get('isDefault')), 'efforts': efforts,
                       'default_effort': m.get('defaultReasoningEffort'), 'hidden': bool(m.get('hidden')),
                       'description': m.get('description') or '', 'displayName': m.get('displayName') or ''})
    return models
