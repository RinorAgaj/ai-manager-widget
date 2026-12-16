"""Read-only discovery of Claude Code conversations.

Local layout observed with Claude Code 2.1.280 (version-sensitive, therefore
parsed defensively):
  <config>/projects/<cwd-slug>/<session-uuid>.jsonl   one conversation each
  <config>/projects/<cwd-slug>/<uuid>/...               session memory, tool
                                                        results, subagents --
                                                        never listed as sessions
Records carry `type`, `timestamp`, `cwd`, `sessionId`, `isSidechain`; titles
come from `custom-title` / `ai-title` records, else the first real user
message. Transcript text is data only: it is displayed as plain text and
never interpreted or executed. Nothing here writes to Claude's files.
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from core.config import CLAUDE_KEY
from core.session_activity import parse_time
from core.session_indexer import SessionItem

UUID_FILE = re.compile(r'^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$')
HEAD_BYTES = 256 * 1024
TAIL_BYTES = 512 * 1024
_CACHE: Dict[str, tuple] = {}
_NOISE_PREFIXES = ('<command-name>', '<command-message>', '<local-command', '<system-reminder>', 'Caveat:',
                   '<bash-input>', '<bash-stdout>', '[Request interrupted')


def _user_text(event) -> Optional[str]:
    if event.get('type') != 'user' or event.get('isMeta') or event.get('isCompactSummary'):
        return None
    message = event.get('message') or {}
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(c, dict) and c.get('type') == 'tool_result' for c in content):
            return None
        text = ' '.join(c.get('text', '') for c in content if isinstance(c, dict) and c.get('type') == 'text')
    else:
        return None
    text = ' '.join(text.split())
    if not text or text.startswith(_NOISE_PREFIXES):
        return None
    return text[:160]


def _records(chunk: bytes, skip_first: bool):
    lines = chunk.split(b'\n')
    if skip_first:
        lines = lines[1:]      # partial record at the chunk boundary
    bad = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            bad += 1           # partial write or corruption: skip, never repair
            continue
        if isinstance(event, dict):
            yield event, 0
    if bad:
        yield None, bad


def transcript_metadata(path: Path) -> dict:
    stat = path.stat()
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(str(path))
    if cached and cached[0] == key:
        return cached[1]
    meta = {'cwd': '', 'first_prompt': '', 'title': '', 'created': None, 'last_event': None,
            'sidechain': False, 'entrypoint': '', 'bad_lines': 0, 'model': '', 'limit': None}
    with path.open('rb') as stream:
        head = stream.read(min(HEAD_BYTES, stat.st_size))
        chunks = [(head, False)]
        if stat.st_size > HEAD_BYTES:
            start = max(HEAD_BYTES, stat.st_size - TAIL_BYTES)
            stream.seek(start)
            chunks.append((stream.read(), True))
    first = True
    for chunk, skip in chunks:
        # A chunk boundary (or the final line of a live transcript being
        # written) can end mid-record: drop that fragment, it is not corruption.
        if chunk and not chunk.endswith(b'\n'):
            chunk = chunk[:chunk.rfind(b'\n') + 1]
        for event, bad in _records(chunk, skip):
            if event is None:
                meta['bad_lines'] += bad
                continue
            etype = event.get('type')
            if etype in ('custom-title',) and isinstance(event.get('customTitle'), str):
                meta['custom_title'] = event['customTitle']
            elif etype == 'ai-title' and isinstance(event.get('aiTitle'), str):
                meta['title'] = event['aiTitle']
            elif etype == 'summary' and isinstance(event.get('summary'), str) and not meta['title']:
                meta['title'] = event['summary']
            elif etype == 'last-prompt' and isinstance(event.get('lastPrompt'), str):
                text = ' '.join(event['lastPrompt'].split())
                if text and not text.startswith(_NOISE_PREFIXES):
                    meta['last_prompt'] = text[:160]
            if etype in ('user', 'assistant', 'attachment', 'system'):
                if first:
                    meta['sidechain'] = bool(event.get('isSidechain'))
                    meta['entrypoint'] = str(event.get('entrypoint') or '')
                    first = False
                if not meta['cwd'] and isinstance(event.get('cwd'), str):
                    meta['cwd'] = event['cwd']
                dt = parse_time(event.get('timestamp'))
                if dt:
                    meta['created'] = meta['created'] or dt
                    if not meta['last_event'] or dt > meta['last_event']:
                        meta['last_event'] = dt
                if not meta['first_prompt']:
                    meta['first_prompt'] = _user_text(event) or ''
                if etype == 'assistant':
                    model = (event.get('message') or {}).get('model') if isinstance(event.get('message'), dict) else None
                    if isinstance(model, str):
                        meta['model'] = model
                    if isinstance(event.get('quotaLimits'), dict):
                        meta['limit'] = {'at': event.get('timestamp'), **{k: event['quotaLimits'].get(k) for k in
                                                                            ('status', 'rateLimitType', 'resetsAt')}}
    if meta.get('custom_title'):
        meta['title'] = meta['custom_title']
    meta['mtime'] = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
    meta['size'] = stat.st_size
    _CACHE[str(path)] = (key, meta)
    return meta


def discover(projects_dir: Path, live: Optional[dict] = None) -> List[SessionItem]:
    projects_dir = Path(projects_dir)
    items: List[SessionItem] = []
    if not projects_dir.is_dir():
        return items
    live = live or {}
    seen = set()
    root = projects_dir.resolve()
    for project in sorted(projects_dir.iterdir()):
        if not project.is_dir() or project.is_symlink():
            continue
        for path in project.iterdir():
            match = UUID_FILE.match(path.name)
            if not match or not path.is_file() or path.is_symlink():
                continue
            if not path.resolve().is_relative_to(root):
                continue
            sid = match[1].lower()
            try:
                meta = transcript_metadata(path)
            except OSError:
                continue
            seen.add(str(path))
            activity = meta['last_event'] or meta['mtime']
            title = (meta['title'] or meta['first_prompt'] or meta.get('last_prompt') or
                     f"{Path(meta['cwd']).name or project.name} · {sid[:8]}")
            warnings = []
            if meta['bad_lines']:
                warnings.append(f"{meta['bad_lines']} unreadable record(s) skipped")
            if meta['entrypoint'] and meta['entrypoint'] not in ('cli',):
                warnings.append(f"Started via {meta['entrypoint']}")
            if meta.get('limit') and meta['limit'].get('status') == 'rejected':
                warnings.append(f"Last recorded rate-limit event: {meta['limit'].get('rateLimitType')} at {meta['limit'].get('at')}")
            tooltip = '\n'.join(filter(None, [
                f"Last event: {meta['last_event'].isoformat()}" if meta['last_event'] else '',
                f"File modified: {meta['mtime'].isoformat()}",
                f"Model: {meta['model']}" if meta['model'] else '']))
            item = SessionItem(sid, CLAUDE_KEY, str(title), activity.isoformat() if activity else '', activity,
                               meta['cwd'], str(path), str(path.relative_to(projects_dir)), meta['size'], True,
                               tooltip, '', meta['sidechain'], '; '.join(warnings))
            item.provider = 'claude'
            info = live.get(sid)
            if info:
                item.live_status = info.get('status') or 'running'
            items.append(item)
    for key in list(_CACHE):
        if key.startswith(str(projects_dir)) and key not in seen:
            del _CACHE[key]
    return items


def projects_dir(config_dir: Path) -> Path:
    return Path(config_dir) / 'projects'


def find_transcript(config_dir: Path, session_id: str) -> Optional[Path]:
    sid = session_id.lower()
    for path in projects_dir(config_dir).glob(f'*/{sid}.jsonl'):
        if path.is_file():
            return path
    return None
