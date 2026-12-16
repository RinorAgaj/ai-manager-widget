"""Which conversations are live right now (read-only).

Claude: Claude Code keeps a per-process registry at <config>/sessions/<pid>.json
(pid, sessionId, cwd, status, procStart, kind). An entry counts as live only if
a process with that pid exists AND its creation FILETIME equals procStart, so a
stale file or a reused pid is never mistaken for a live session. The sibling
*.key files hold peer tokens and are never opened.

Codex (CLI 0.174, observed 2026-12-07): every Codex process writes its log
lines to <CODEX_HOME>/logs_N.sqlite with `process_uuid = "pid:<pid>:<uuid>"`
and the `thread_id` it is working on. A running codex.exe is matched to the
newest *user* thread it logged since that process started (subagent and
internal threads are filtered out through the home's state_N.sqlite), and to
a `resume <uuid>` on its command line. Process start time guards against pid
reuse. Everything is read-only (SQLite `mode=ro`), no PowerShell or WMI.
"""
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

from core import winproc

UUID_RE = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
EPOCH_AS_FILETIME = 116444736000000000


def process_creation_filetime(pid: int):
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(winproc.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        created = times[0]
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def filetime_to_epoch(filetime: Optional[int]) -> Optional[float]:
    return None if filetime is None else (int(filetime) - EPOCH_AS_FILETIME) / 1e7


# ------------------------------------------------------------------ Claude
def claude_live_sessions(config_dir, creation_time=process_creation_filetime, table=None) -> Dict[str, dict]:
    result = {}
    registry = Path(config_dir) / 'sessions'
    if not registry.is_dir():
        return result
    for path in registry.glob('*.json'):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            pid = int(data['pid'])
            sid = str(data['sessionId']).lower()
            started = int(data.get('procStart'))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not UUID_RE.fullmatch(sid):
            continue
        if creation_time(pid) != started:
            continue
        info = {'pid': pid, 'status': str(data.get('status') or 'running'), 'cwd': data.get('cwd') or '',
                'kind': data.get('kind') or ''}
        if table is not None:
            info.update(created=started, exe='claude.exe', host=winproc.host_name(pid, table),
                        name=str(data.get('name') or ''))
        if sid in result and result[sid]['pid'] != pid:
            info['ambiguous'] = True
        result[sid] = info
    return result


# ------------------------------------------------------------------- Codex
def newest_db(home, prefix: str) -> Optional[Path]:
    """<home>/<prefix>_<N>.sqlite with the highest N (schema versions move)."""
    best, best_n = None, -1
    try:
        for path in Path(home).glob(f'{prefix}_*.sqlite'):
            match = re.fullmatch(rf'{prefix}_(\d+)\.sqlite', path.name)
            if match and int(match[1]) > best_n:
                best, best_n = path, int(match[1])
    except OSError:
        return None
    return best


def read_only(path: Path, timeout: float = 2.0) -> sqlite3.Connection:
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    return db


# Options of the Codex CLI that take a value (so the value is not mistaken
# for a subcommand), and subcommands that never host an interactive thread.
_VALUE_OPTIONS = {'-m', '--model', '-c', '--config', '-p', '--profile', '-C', '--cd', '-s', '--sandbox', '-a',
                  '--ask-for-approval', '--enable', '--disable', '--remote', '--remote-auth-token-env', '-i', '--image',
                  '--add-dir', '--local-provider'}
ONE_SHOT = {'exec', 'e', 'queue', 'review', 'mcp', 'login', 'logout', 'cloud', 'apply', 'a', 'sandbox', 'debug',
            'doctor', 'features', 'completion', 'exec-server', 'remote-control', 'app', 'plugin', 'archive', 'unarchive',
            'delete', 'update', 'help', 'migrate-rollouts', 'migrate-nfs-db', 'mcp-server', 'agents'}
_SUBCOMMANDS = ONE_SHOT | {'resume', 'fork', 'app-server'}


def codex_subcommand(argv) -> str:
    """'' for the interactive CLI, else its subcommand (e.g. 'exec', 'app-server')."""
    skip = False
    for arg in list(argv)[1:]:
        if skip:
            skip = False
            continue
        if arg.startswith('-'):
            skip = arg in _VALUE_OPTIONS
            continue
        return arg if arg in _SUBCOMMANDS else ''    # the first positional is a prompt or a subcommand
    return ''


def codex_processes(table=None) -> list:
    """Running codex.exe processes that can hold a conversation.

    [{pid, created, since, cmd, argv, host, console}]; one-shot runs
    (primers, `codex queue`, metadata polls without threads) are skipped."""
    table = winproc.processes() if table is None else table
    found = []
    for pid, (_parent, exe) in table.items():
        if exe.lower() != 'codex.exe':
            continue
        created = process_creation_filetime(pid)
        if created is None:
            continue
        cmd = winproc.command_line(pid) or ''
        argv = winproc.split_command_line(cmd)
        sub = codex_subcommand(argv)
        if sub in ONE_SHOT:
            continue
        found.append({'pid': pid, 'created': created, 'since': filetime_to_epoch(created), 'cmd': cmd, 'argv': argv,
                      'host': winproc.host_name(pid, table), 'console': sub != 'app-server'})
    return found


def _user_threads(home, ids: Iterable[str]) -> Dict[str, bool]:
    """{thread id: is a top-level user thread} from the home's state DB."""
    ids = [i for i in ids if i]
    path = newest_db(home, 'state')
    if not ids or not path:
        return {}
    try:
        with read_only(path) as db:
            cols = {r[1] for r in db.execute('PRAGMA table_info(threads)')}
            marks = ','.join('?' for _ in ids)
            rows = db.execute(f'SELECT * FROM threads WHERE id IN ({marks})', ids).fetchall()
    except sqlite3.Error:
        return {}
    result = {}
    for row in rows:
        source = row['thread_source'] if 'thread_source' in cols else 'user'
        result[str(row['id']).lower()] = (source in (None, '', 'user')) and not (
            'archived' in cols and row['archived'])
    return result


def codex_live_sessions(profiles: Dict[str, str], table=None, procs=None) -> Dict[Tuple[str, str], dict]:
    """{(profile key, thread id): {pid, created, host, console, profile}} for open Codex threads.

    `profiles` maps profile key -> CODEX_HOME. A thread counts only when a
    running codex.exe logged it after that process started (or names it in
    a `resume <uuid>` argument)."""
    procs = codex_processes(table) if procs is None else procs
    if not procs:
        return {}
    by_pid = {p['pid']: p for p in procs}
    oldest = min(p['since'] for p in procs) - 5
    live: Dict[Tuple[str, str], dict] = {}
    claimed = set()
    conflicts = set()
    for key, home in profiles.items():
        path = newest_db(home, 'logs')
        if not path:
            continue
        try:
            with read_only(path) as db:
                rows = db.execute('SELECT process_uuid, thread_id, MAX(ts) AS last FROM logs WHERE ts >= ? AND '
                                  'thread_id IS NOT NULL GROUP BY process_uuid, thread_id', (int(oldest),)).fetchall()
        except sqlite3.Error:
            continue
        candidates = {}
        for row in rows:
            match = re.match(r'pid:(\d+):', str(row['process_uuid'] or ''))
            proc = by_pid.get(int(match[1])) if match else None
            if not proc or row['last'] < proc['since'] - 2:
                continue        # an older process that happened to have the same pid
            candidates.setdefault(proc['pid'], []).append((row['last'], str(row['thread_id']).lower()))
        users = _user_threads(home, [t for c in candidates.values() for _, t in c])
        for pid, threads in candidates.items():
            for _last, thread in sorted(threads, reverse=True):
                if users.get(thread):
                    proc = by_pid[pid]
                    if (key, thread) in live or sum(t == _last and users.get(s, False) for t, s in threads) > 1:
                        conflicts.add((key, thread))
                    live[(key, thread)] = {'pid': pid, 'created': proc['created'], 'exe': 'codex.exe',
                                           'host': proc['host'], 'console': proc['console'], 'profile': key}
                    claimed.add(pid)
                    break       # the newest user thread is the one this process shows
    for proc in procs:
        if proc['pid'] in claimed:
            continue
        ids = [a for a in proc.get('argv') or proc['cmd'].split() if UUID_RE.fullmatch(a)]
        for key, home in profiles.items():
            for thread in ids:
                if _user_threads(home, [thread.lower()]).get(thread.lower()):
                    if (key, thread.lower()) in live:
                        conflicts.add((key, thread.lower()))
                    live[(key, thread.lower())] = {'pid': proc['pid'], 'created': proc['created'], 'exe': 'codex.exe',
                                                   'host': proc['host'], 'console': proc['console'], 'profile': key}
                    claimed.add(proc['pid'])
    from collections import Counter
    counts = Counter(info['pid'] for info in live.values())
    for key, info in live.items():
        if key in conflicts or counts[info['pid']] > 1:
            info['ambiguous'] = True
    return live


def codex_live_state(profiles: Optional[Dict[str, str]] = None) -> dict:
    """{'sessions': {uuid: pid}, 'unattributed': n, 'error': str} for launch preflight."""
    if profiles is None:
        from core.config import PROFILES
        profiles = {k: cfg.home_dir for k, cfg in PROFILES.items()}
    try:
        procs = codex_processes()
        live = codex_live_sessions(profiles, procs=procs)
    except Exception:  # noqa: BLE001 - uncertainty is reported, not swallowed
        return {'sessions': {}, 'unattributed': 0, 'error': 'Codex process inspection failed'}
    sessions = {thread: info['pid'] for (_key, thread), info in live.items()}
    attributed = set(sessions.values())
    unattributed = sum(1 for p in procs if p['console'] and p['pid'] not in attributed)
    return {'sessions': sessions, 'unattributed': unattributed, 'error': ''}
