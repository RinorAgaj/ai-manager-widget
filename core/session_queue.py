"""Session Queue: schedule your own message into a Claude or Codex conversation.

What "online" means: the conversation is open right now in a terminal on this
laptop (Claude: the live-session registry; Codex: a running codex.exe that
logged that thread -- see core/live_sessions.py).

Delivery, chosen when the message fires (never twice for one message):
  Codex, open      -> `codex queue --thread <uuid> --message <text>` with that
                      profile's CODEX_HOME. The open terminal runs it right
                      after its current turn (documented same-session queue,
                      verified with codex-cli 0.174.0). The receipt is the
                      queued item leaving <home>/queue_N.sqlite.
  Claude, open     -> typed into that session's own console and submitted
                      with Enter (core/console_input.py), exactly as if you
                      typed it; Claude Code queues it itself while it works.
  "Only press Enter" (either provider, open) -> just the Enter key in that
                      session's console: sends what you already typed there.
  Closed / not open-> optional: open a terminal that resumes the conversation
                      with your message as its prompt (`claude --resume <id>`
                      / `codex resume <id>`), with the same permissions the
                      session last ran with unless you chose otherwise.
Message text is sealed with DPAPI in the jobs database and is only ever a
single argv element or typed keys -- never shell code.
"""
import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core import cli_resolver, live_sessions, winproc
from core.claude_usage import claude_config_dir, scrub_claude_session_env
from core.codex_usage import child_environment
from core.config import (ACTIVE_CODEX_PROFILES, ACTIVE_ACCOUNTS, CLAUDE_KEY, PROFILES, PROVIDER_CLAUDE,
                         PROVIDER_CODEX, profile_display_name)

RECENT_DAYS = 21
RECENT_LIMIT = 60
LIMIT_SCAN_DAYS = 4          # limit badges are looked for in sessions active this recently
LIMIT_TAIL_BYTES = 192 * 1024
LIMIT_SHOW_AFTER_RESET_H = 36
CONTINUE_MIN_OFFSET = 2      # minutes after a reset before "Continue" is sent (never earlier)
CONTINUE_DEFAULT_OFFSET = 3
TAIL_BYTES = 768 * 1024
WIDE_TAIL_BYTES = 8 * 1024 * 1024
MAX_TEXT = 4000
CREATE_NO_WINDOW = 0x08000000
_NOISE = ('<command-name>', '<command-message>', '<local-command', '<system-reminder>', 'Caveat:', '<bash-input>',
          '<bash-stdout>', '[Request interrupted', '<environment_context>', '<user_instructions>', '# AGENTS.md',
          '<turn_aborted>', '<user_shell_command>', '<task-notification>')
CLAUDE_PERMISSION_MODES = {'bypassPermissions': 'bypass', 'acceptEdits': 'acceptEdits', 'auto': 'auto', 'plan': 'plan'}


@dataclass
class QueueSession:
    provider: str
    account: str
    session_id: str
    title: str
    cwd: str = ''
    updated: Optional[float] = None      # epoch seconds of the last activity
    transcript: str = ''
    online: bool = False
    status: str = ''                     # Claude: idle/busy; Codex: '' (see last_messages)
    pid: int = 0
    created: Optional[int] = None        # process creation FILETIME (identity for typing)
    exe: str = ''
    host: str = ''
    console: bool = False                # can be typed into
    background: bool = False
    permission: str = 'default'          # launch permission matching how it last ran
    model: str = ''
    limit: Optional[dict] = None         # {'window', 'resets_at', 'at'} when it stopped at a usage limit
    extra: Dict = field(default_factory=dict)

    @property
    def key(self) -> Tuple[str, str, str]:
        return (self.provider, self.account, self.session_id)

    @property
    def account_label(self) -> str:
        return profile_display_name(self.account) if self.provider == PROVIDER_CLAUDE else 'Codex · ' + profile_display_name(self.account)

    def to_payload(self) -> dict:
        return {'provider': self.provider, 'account': self.account, 'session_id': self.session_id,
                'title': self.title[:200], 'cwd': self.cwd, 'transcript': self.transcript,
                'permission': self.permission, 'pid': self.pid, 'created': self.created, 'exe': self.exe}

    @classmethod
    def from_payload(cls, data: dict) -> 'QueueSession':
        return cls(data['provider'], data['account'], data['session_id'], data.get('title') or data['session_id'][:8],
                   data.get('cwd') or '', None, data.get('transcript') or '',
                   permission=data.get('permission') or 'default')


def clean_path(path: str) -> str:
    path = str(path or '')
    return path[4:] if path.startswith('\\\\?\\') else path


def _first_line(text: str, limit: int = 140) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def codex_homes(show_legacy: bool = False) -> Dict[str, str]:
    keys = [k for k in ACTIVE_CODEX_PROFILES if k in PROFILES]
    return {k: PROFILES[k].home_dir for k in keys}


# --------------------------------------------------------------- discovery
def _codex_permission(approval: str, sandbox: str) -> str:
    try:
        kind = (json.loads(sandbox or '{}') or {}).get('type', '')
    except (ValueError, AttributeError):
        kind = str(sandbox or '')
    if approval == 'never' and kind in ('disabled', 'danger-full-access', 'dangerFullAccess'):
        return 'bypass'
    if kind in ('read-only', 'readOnly'):
        return 'read-only'
    if kind in ('workspace-write', 'workspaceWrite', 'managed'):
        return 'workspace-write'
    return 'default'


def _codex_threads(key: str, home: str, since: float, extra_ids=(), limit: int = RECENT_LIMIT) -> List[QueueSession]:
    path = live_sessions.newest_db(home, 'state')
    if not path:
        return []
    with live_sessions.read_only(path) as db:
        cols = {r[1] for r in db.execute('PRAGMA table_info(threads)')}
        where = ['archived = 0'] if 'archived' in cols else []
        if 'thread_source' in cols:
            where.append("(thread_source IS NULL OR thread_source = 'user')")
        if 'source' in cols:
            where.append("source NOT IN ('exec')")
        base = 'SELECT * FROM threads' + (' WHERE ' + ' AND '.join(where) if where else '')
        rows = db.execute(base + (' AND' if where else ' WHERE') + ' updated_at >= ? ORDER BY updated_at DESC LIMIT ?',
                          (int(since), limit)).fetchall()
        ids = [i for i in extra_ids if i not in {r['id'] for r in rows}]
        if ids:
            rows += db.execute(base + (' AND' if where else ' WHERE') + f' id IN ({",".join("?" for _ in ids)})',
                               ids).fetchall()
    items = []
    for row in rows:
        data = dict(row)
        title = data.get('name') or _first_line(data.get('title') or data.get('first_user_message') or '')
        cwd = clean_path(data.get('cwd') or '')
        items.append(QueueSession(
            PROVIDER_CODEX, key, str(data['id']).lower(), title or f"{Path(cwd).name or 'Session'} · {str(data['id'])[:8]}",
            cwd, float(data.get('updated_at') or 0) or None, clean_path(data.get('rollout_path') or ''),
            permission=_codex_permission(data.get('approval_mode') or '', data.get('sandbox_policy') or ''),
            model=data.get('model') or ''))
    return items


def _claude_sessions(since: float, live: dict, limit: int = RECENT_LIMIT) -> List[QueueSession]:
    from core import claude_sessions
    root = claude_sessions.projects_dir(claude_config_dir())
    if not root.is_dir():
        return []
    files = []
    if not limit:            # open sessions only: look them up directly instead of listing all history
        for sid in live:
            path = claude_sessions.find_transcript(claude_config_dir(), sid)
            if path is not None:
                try:
                    files.append((path.stat().st_mtime, sid, path))
                except OSError:
                    continue
    for path in (root.glob('*/*.jsonl') if limit else ()):
        match = claude_sessions.UUID_FILE.match(path.name)
        if not match:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        sid = match[1].lower()
        if mtime >= since or sid in live:
            files.append((mtime, sid, path))
    files.sort(reverse=True)
    keep = [f for f in files if f[1] in live] + [f for f in files if f[1] not in live][:limit]
    items = []
    for mtime, sid, path in keep:
        try:
            meta = claude_sessions.transcript_metadata(path)
        except OSError:
            continue
        if meta.get('sidechain'):
            continue
        activity = meta.get('last_event')
        title = meta.get('title') or meta.get('first_prompt') or meta.get('last_prompt') or \
            f"{Path(meta.get('cwd') or '').name or 'Session'} · {sid[:8]}"
        items.append(QueueSession(PROVIDER_CLAUDE, CLAUDE_KEY, sid, _first_line(title), meta.get('cwd') or '',
                                  activity.timestamp() if activity else mtime, str(path), model=meta.get('model') or ''))
    return items


def _is_primer(item: QueueSession, folder: str, known: set) -> bool:
    in_folder = bool(item.cwd) and os.path.normcase(os.path.abspath(item.cwd)) == folder
    return in_folder or (item.provider, item.session_id) in known


def discover(days: int = RECENT_DAYS, limit: int = RECENT_LIMIT, show_legacy: bool = False,
             now: Optional[float] = None) -> Tuple[List[QueueSession], List[QueueSession], List[str]]:
    """(online, recent-but-not-open, errors). Read-only; safe off the GUI thread."""
    from core import primer
    from core.automation_service import primer_session_ids
    now = time.time() if now is None else now
    since = now - days * 86400
    table = winproc.processes()
    errors: List[str] = []
    items: List[QueueSession] = []
    try:
        claude_live = live_sessions.claude_live_sessions(claude_config_dir(), table=table) if CLAUDE_KEY in ACTIVE_ACCOUNTS else {}
    except OSError:
        claude_live = {}
    try:
        if CLAUDE_KEY in ACTIVE_ACCOUNTS:
            items += _claude_sessions(since, claude_live, limit)
    except (OSError, sqlite3.Error) as error:
        errors.append(f'Claude: local history could not be read ({error})')
    homes = codex_homes(show_legacy)
    try:
        codex_live = live_sessions.codex_live_sessions(homes, table=table)
    except (OSError, sqlite3.Error):
        codex_live = {}
        errors.append('Codex: open sessions could not be detected')
    for key, home in homes.items():
        try:
            items += _codex_threads(key, home, since, [t for (k, t) in codex_live if k == key], limit)
        except (OSError, sqlite3.Error):
            errors.append(f'{profile_display_name(key)}: session list unavailable')
    folder = os.path.normcase(os.path.abspath(str(primer.primer_dir())))
    known = {(p, (s or '').lower()) for p, s in primer_session_ids()}
    online, recent = [], []
    for item in items:
        if _is_primer(item, folder, known):
            continue
        info = claude_live.get(item.session_id) if item.provider == PROVIDER_CLAUDE else \
            codex_live.get((item.account, item.session_id))
        if info:
            apply_live(item, info)
            online.append(item)
        else:
            recent.append(item)
    online.sort(key=lambda s: -(s.updated or 0))
    recent.sort(key=lambda s: -(s.updated or 0))
    recent = recent[:limit]
    for item in online + recent:
        if item.updated and now - item.updated < LIMIT_SCAN_DAYS * 86400:
            item.limit = limit_state(item, now)
    return online, recent, errors


def apply_live(item: QueueSession, info: dict) -> QueueSession:
    item.online = True
    item.pid, item.created = int(info.get('pid') or 0), info.get('created')
    item.exe, item.host = info.get('exe') or '', info.get('host') or ''
    if item.provider == PROVIDER_CLAUDE:
        item.status = info.get('status') or ''
        item.background = (info.get('kind') or 'interactive') not in ('interactive', '')
        item.console = not item.background
    else:
        item.console = bool(info.get('console', True))
    return item


def live_lookup(provider: str, account: str, session_id: str) -> Optional[dict]:
    """Where this conversation is open right now (at send time), or None."""
    from core.provider_policy import assert_session_matches
    assert_session_matches(provider, account)
    sid = session_id.lower()
    table = winproc.processes()
    if provider == PROVIDER_CLAUDE:
        info = live_sessions.claude_live_sessions(claude_config_dir(), table=table).get(sid)
        if info:
            info = dict(info, console=(info.get('kind') or 'interactive') in ('interactive', ''))
        return info
    home = PROFILES[account].home_dir if account in PROFILES else None
    if not home:
        return None
    info = live_sessions.codex_live_sessions(codex_homes(), table=table).get((account, sid))
    if info:
        from core.console_input import identity_problem
        if identity_problem(info['pid'], info.get('created'), info.get('exe')):
            return dict(info, ambiguous=True)
    return info


# ------------------------------------------------------------ last messages
def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and c.get('type') in ('text', 'input_text', 'output_text'):
                parts.append(str(c.get('text') or ''))
        return '\n'.join(p for p in parts if p)
    return ''


def _tail_records(path: str, size: int = TAIL_BYTES):
    p = Path(path)
    with p.open('rb') as stream:
        total = p.stat().st_size
        stream.seek(max(0, total - size))
        chunk = stream.read()
    lines = chunk.split(b'\n')
    if total > size:
        lines = lines[1:]
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def _clip(text: str) -> str:
    text = (text or '').strip()
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT].rstrip() + '\n…'


def codex_last_messages(path: str, size: int = TAIL_BYTES) -> dict:
    result = {'user': '', 'user_at': None, 'assistant': '', 'assistant_at': None, 'working': False, 'error': ''}
    for rec in _tail_records(path, size):
        payload = rec.get('payload') or {}
        kind, ptype, at = rec.get('type'), payload.get('type'), rec.get('timestamp')
        if kind == 'response_item' and ptype == 'message':
            text = _text_of(payload.get('content'))
            if payload.get('role') == 'user' and text and not text.lstrip().startswith(_NOISE):
                result.update(user=text, user_at=at, error='')
            elif payload.get('role') == 'assistant' and text:
                result.update(assistant=text, assistant_at=at)
        elif kind == 'event_msg':
            if ptype == 'user_message' and payload.get('message'):
                text = str(payload['message'])
                if not text.lstrip().startswith(_NOISE):
                    result.update(user=text, user_at=at, error='')
            elif ptype == 'agent_message' and payload.get('message'):
                result.update(assistant=str(payload['message']), assistant_at=at)
            elif ptype == 'task_started':
                result['working'] = True
            elif ptype in ('task_complete', 'turn_aborted'):
                result['working'] = False
                if ptype == 'task_complete' and payload.get('last_agent_message'):
                    result.update(assistant=str(payload['last_agent_message']), assistant_at=at)
            elif ptype in ('error', 'stream_error') and payload.get('message'):
                result['error'] = _first_line(payload['message'], 300)
                if ptype == 'error':
                    result['working'] = False
    if not result['user'] and size < WIDE_TAIL_BYTES and Path(path).stat().st_size > size:
        wide = codex_last_messages(path, WIDE_TAIL_BYTES)    # a long agent turn hid your last message
        result.update(user=wide['user'], user_at=wide['user_at'])
    result['user'], result['assistant'] = _clip(result['user']), _clip(result['assistant'])
    return result


def claude_last_messages(path: str, size: int = TAIL_BYTES) -> dict:
    result = {'user': '', 'user_at': None, 'assistant': '', 'assistant_at': None, 'working': False, 'error': '',
              'permission_mode': ''}
    last_prompt = ''
    for rec in _tail_records(path, size):
        kind, at = rec.get('type'), rec.get('timestamp')
        if kind == 'last-prompt' and isinstance(rec.get('lastPrompt'), str):
            last_prompt = rec['lastPrompt']
        if rec.get('isSidechain'):
            continue
        message = rec.get('message') if isinstance(rec.get('message'), dict) else {}
        if kind == 'user':
            if rec.get('permissionMode'):
                result['permission_mode'] = str(rec['permissionMode'])
            content = message.get('content')
            if rec.get('isMeta') or rec.get('isCompactSummary'):
                continue
            if isinstance(content, list) and any(isinstance(c, dict) and c.get('type') == 'tool_result' for c in content):
                continue
            text = _text_of(content)
            if text and not text.lstrip().startswith(_NOISE):
                result.update(user=text, user_at=at, error='')
        elif kind == 'assistant':
            text = _text_of(message.get('content'))
            if not text:
                continue
            if rec.get('isApiErrorMessage'):
                result['error'] = _first_line(text, 300)
            else:
                result.update(assistant=text, assistant_at=at, error='')
    if (not result['user'] or not result['permission_mode']) and size < WIDE_TAIL_BYTES and             Path(path).stat().st_size > size:
        wide = claude_last_messages(path, WIDE_TAIL_BYTES)   # a long agent turn hid your last message
        result['permission_mode'] = result['permission_mode'] or wide['permission_mode']
        if not result['user']:
            result.update(user=wide['user'], user_at=wide['user_at'])
    if not result['user'] and last_prompt and not last_prompt.lstrip().startswith(_NOISE):
        result['user'] = last_prompt
    result['user'], result['assistant'] = _clip(result['user']), _clip(result['assistant'])
    return result


def last_messages(session: QueueSession) -> dict:
    """Last thing you said and the last reply (plain text, display only)."""
    if not session.transcript or not Path(session.transcript).is_file():
        return {'user': '', 'assistant': '', 'working': False, 'error': 'Conversation file not found.'}
    try:
        if session.provider == PROVIDER_CLAUDE:
            data = claude_last_messages(session.transcript)
            mode = CLAUDE_PERMISSION_MODES.get(data.get('permission_mode') or '')
            if mode:
                session.permission = mode
            return data
        return codex_last_messages(session.transcript)
    except OSError as error:
        return {'user': '', 'assistant': '', 'working': False, 'error': f'Could not read the conversation ({error}).'}


# ------------------------------------------------------------ usage limits
_LIMIT_CACHE: Dict[str, tuple] = {}


def _scan_limit(provider: str, path: str) -> dict:
    """{'limit': {...} or None, 'permission_mode': str} from a transcript tail.

    Claude writes an API error record when a request is refused:
      {"isApiErrorMessage": true, "error": "rate_limit",
       "quotaLimits": {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": <epoch>}}
    Codex records its account limits after every turn:
      event_msg token_count .rate_limits {primary|secondary: {used_percent, resets_at},
                                          rate_limit_reached_type}
    A later successful reply (Claude) or a later snapshot below 100 % (Codex)
    means the session moved on, so the limit no longer applies."""
    limit, mode = None, ''
    for rec in _tail_records(path, LIMIT_TAIL_BYTES):
        kind, payload = rec.get('type'), rec.get('payload') or {}
        if provider == PROVIDER_CLAUDE:
            if rec.get('isSidechain'):
                continue
            if kind == 'user' and rec.get('permissionMode'):
                mode = str(rec['permissionMode'])
            if kind != 'assistant':
                continue
            quota = rec.get('quotaLimits') if isinstance(rec.get('quotaLimits'), dict) else {}
            if rec.get('isApiErrorMessage') and (quota.get('status') == 'rejected' or rec.get('error') == 'rate_limit'):
                window = 'week' if 'seven' in str(quota.get('rateLimitType') or '') or 'week' in str(
                    quota.get('rateLimitType') or '') else 'five'
                try:
                    resets = float(quota.get('resetsAt') or 0) or None
                except (TypeError, ValueError):
                    resets = None
                limit = {'window': window, 'resets_at': resets, 'at': parse_time(rec.get('timestamp'))}
            elif not rec.get('isApiErrorMessage') and _text_of((rec.get('message') or {}).get('content')):
                limit = None
        elif kind == 'event_msg' and payload.get('type') == 'token_count' and isinstance(payload.get('rate_limits'), dict):
            limit = _scan_codex_limits(payload['rate_limits'], parse_time(rec.get('timestamp')))
    return {'limit': limit, 'permission_mode': mode}


def limit_state(session: QueueSession, now: Optional[float] = None) -> Optional[dict]:
    """The usage limit this session stopped at, if it still matters (cached per file version)."""
    path = session.transcript
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _LIMIT_CACHE.get(path)
    if cached and cached[0] == stamp:
        found = cached[1]
    else:
        try:
            found = _scan_limit(session.provider, path)
        except OSError:
            return None
        if len(_LIMIT_CACHE) > 500:
            _LIMIT_CACHE.clear()
        _LIMIT_CACHE[path] = (stamp, found)
    mode = CLAUDE_PERMISSION_MODES.get(found.get('permission_mode') or '')
    if session.provider == PROVIDER_CLAUDE and mode:
        session.permission = mode
    limit = found.get('limit')
    if not limit:
        return None
    now = time.time() if now is None else now
    resets = limit.get('resets_at')
    if resets and now - resets > LIMIT_SHOW_AFTER_RESET_H * 3600:
        return None              # long over; the badge would only be noise
    return dict(limit)


def continue_due(limit: dict, quota=None, offset_minutes: int = CONTINUE_DEFAULT_OFFSET,
                 now: Optional[float] = None) -> Tuple[float, str]:
    """(epoch, explanation) for "Continue" after a usage limit: the reset plus a
    safety offset (never less than CONTINUE_MIN_OFFSET minutes). If the account's
    current data shows a later reset for that window while it is still used up,
    that later reset wins. A reset that already passed means "now"."""
    now = time.time() if now is None else now
    offset = max(CONTINUE_MIN_OFFSET, int(offset_minutes or 0))
    base = float(limit.get('resets_at') or 0)
    window = limit.get('window') or 'five'
    if quota is not None:
        current = quota.weekly_reset_timestamp if window == 'week' else quota.five_hour_reset_timestamp
        used = quota.weekly_used_percent if window == 'week' else quota.five_hour_used_percent
        if current and float(current) > base and (used or 0) >= 99.5:
            base = float(current)
        elif not base and current:
            base = float(current)
    name = 'weekly' if window == 'week' else '5-hour'
    if not base:
        raise ValueError(f'The {name} reset time is not known yet. Refresh usage or pick a time.')
    due = base + offset * 60
    if due <= now:
        return now, f'the {name} limit has already reset'
    return due, f'{name} reset {time.strftime("%H:%M", time.localtime(base))} + {offset} min'


def find_reply(provider: str, path: str, since: float) -> Optional[dict]:
    """What the session produced after `since` (epoch), once its turn is over.

    {'kind': 'reply', 'text', 'at'} when a turn finished with an answer,
    {'kind': 'limit', 'limit': {...}} when it stopped at a usage limit, else None.
    Claude: an assistant text followed by the `system/turn_duration` marker.
    Codex: `task_complete` (its last_agent_message), or a rate-limit snapshot at 100 %."""
    reply = None
    for rec in _tail_records(path):
        at = parse_time(rec.get('timestamp'))
        if at is None or at < since:
            continue
        kind, payload = rec.get('type'), rec.get('payload') or {}
        if provider == PROVIDER_CLAUDE:
            if rec.get('isSidechain'):
                continue
            if kind == 'assistant':
                quota = rec.get('quotaLimits') if isinstance(rec.get('quotaLimits'), dict) else {}
                if rec.get('isApiErrorMessage') and (quota.get('status') == 'rejected' or rec.get('error') == 'rate_limit'):
                    window = 'week' if 'seven' in str(quota.get('rateLimitType') or '') else 'five'
                    return {'kind': 'limit', 'limit': {'window': window, 'resets_at': quota.get('resetsAt'), 'at': at}}
                text = _text_of((rec.get('message') or {}).get('content'))
                if text and not rec.get('isApiErrorMessage'):
                    reply = {'kind': 'reply', 'text': _clip(text), 'at': at}
            elif kind == 'system' and rec.get('subtype') == 'turn_duration' and reply:
                return reply
        elif kind == 'event_msg':
            ptype = payload.get('type')
            if ptype == 'task_complete':
                return {'kind': 'reply', 'text': _clip(str(payload.get('last_agent_message') or '')), 'at': at}
            if ptype == 'token_count' and isinstance(payload.get('rate_limits'), dict):
                found = _scan_codex_limits(payload['rate_limits'], at)
                if found:
                    return {'kind': 'limit', 'limit': found}
            if ptype == 'error' and 'limit' in str(payload.get('message') or '').lower():
                return {'kind': 'limit', 'limit': {'window': 'five', 'resets_at': None, 'at': at}}
    return None


def _scan_codex_limits(limits: dict, at) -> Optional[dict]:
    reached = str(limits.get('rate_limit_reached_type') or '')
    for name, window in (('secondary', 'week'), ('primary', 'five')):
        data = limits.get(name) if isinstance(limits.get(name), dict) else {}
        try:
            used = float(data.get('used_percent') or 0)
            resets = float(data.get('resets_at') or 0) or None
        except (TypeError, ValueError):
            used, resets = 0, None
        if used >= 100 or (reached and name in reached):
            return {'window': window, 'resets_at': resets, 'at': at}
    if reached:
        return {'window': 'five', 'resets_at': None, 'at': at}
    return None


def limit_text(limit: Optional[dict], now: Optional[float] = None) -> str:
    if not limit:
        return ''
    now = time.time() if now is None else now
    name = 'weekly' if limit.get('window') == 'week' else '5-hour'
    resets = limit.get('resets_at')
    if not resets:
        return f'Hit the {name} limit'
    when = time.strftime('%a %H:%M' if resets - now > 20 * 3600 else '%H:%M', time.localtime(resets))
    return f'Hit the {name} limit · resets {when}' if resets > now else f'{name.capitalize()} limit has reset'


def parse_time(value) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def ago(epoch: Optional[float], now: Optional[float] = None) -> str:
    if not epoch:
        return 'unknown'
    seconds = max(0, int((now or time.time()) - epoch))
    if seconds < 60:
        return 'just now'
    if seconds < 3600:
        return f'{seconds // 60} min ago'
    if seconds < 86400:
        return f'{seconds // 3600} h ago'
    days = seconds // 86400
    return 'yesterday' if days == 1 else f'{days} days ago'


# ---------------------------------------------------------------- delivery
QUEUED_RE = re.compile(r'Queued message ([0-9a-fA-F-]{36})')


def codex_queue(account: str, thread_id: str, text: str, cwd: str = '', runner=subprocess.run,
                timeout: float = 60) -> str:
    """`codex queue` into the thread; returns the queued item id."""
    home = PROFILES[account].home_dir
    thread = str(uuid.UUID(thread_id))
    argv = cli_resolver.codex_argv(['queue', '--thread', thread, '--message=' + text])
    workdir = cwd if cwd and os.path.isdir(cwd) else home
    proc = runner(argv, cwd=workdir, env=scrub_claude_session_env(child_environment(home)), capture_output=True,
                  text=True, encoding='utf-8', errors='replace', timeout=timeout, creationflags=CREATE_NO_WINDOW,
                  stdin=subprocess.DEVNULL)
    match = QUEUED_RE.search(proc.stdout or '')
    if proc.returncode != 0 or not match:
        detail = 'thread not found' if 'thread not found' in (proc.stderr or '').lower() else f'exit code {proc.returncode}'
        raise RuntimeError(f'codex queue did not accept the message: {detail}')
    return match[1].lower()


def queue_item_pending(account: str, item_id: str) -> Optional[bool]:
    """True while the item waits in <home>/queue_N.sqlite, False once taken."""
    if account not in PROFILES:
        return None
    path = live_sessions.newest_db(PROFILES[account].home_dir, 'queue')
    if not path:
        return None
    try:
        with live_sessions.read_only(path) as db:
            return db.execute('SELECT 1 FROM queued_items WHERE id = ?', (item_id,)).fetchone() is not None
    except sqlite3.Error:
        return None


def delivery_text(session: QueueSession, enter_only: bool, if_closed: str = 'resume') -> str:
    """One sentence for the dialog: how this message will reach the session."""
    name = 'Codex' if session.provider == PROVIDER_CODEX else 'Claude Code'
    where = session.host or 'its terminal'
    if enter_only:
        if session.online and session.console:
            return (f'Presses Enter in this {name} session ({where}), sending whatever is already typed there. '
                    'Works without switching windows, even while the screen is locked.')
        return 'Only works while the session is open in a terminal; it is not open right now.'
    if session.online and session.provider == PROVIDER_CODEX:
        return (f'Queued into this open Codex session with `codex queue`; it runs right after the current turn, '
                f'in the same conversation ({where}).')
    if session.online and session.console:
        return (f'Typed into this open Claude Code session ({where}) and sent with Enter, exactly as if you typed '
                'it. If Claude is busy, Claude Code queues it until the current turn ends.')
    if session.online:
        return 'This session runs in the background; open it in a terminal (claude attach) to send messages.'
    if if_closed == 'resume':
        return (f'The session is not open, so at that time a terminal opens and resumes it with your message '
                f'({"claude --resume" if session.provider == PROVIDER_CLAUDE else "codex resume"}).')
    return 'The session is not open; the message waits for your approval if it is still closed at that time.'


def keep_awake_hint(due: float, keep_on: bool, prevent_sleep: bool, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    if keep_on or prevent_sleep or due - now < 15 * 60:
        return ''
    return 'Your PC can go to sleep before then and the message would wait for approval. Turn on Keep Active.'
