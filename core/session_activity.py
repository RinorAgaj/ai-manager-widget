"""Bounded, cached transcript inspection and optional read-only metadata."""
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
import json
import sqlite3

_CACHE = {}
MAX_CHUNK = 512 * 1024


def parse_time(value):
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value / 1000 if value > 100_000_000_000 else value, timezone.utc)
        else:
            dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def transcript_metadata(path):
    path = Path(path)
    stat = path.stat()
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(str(path))
    if cached and cached[0] == key:
        return cached[1]
    result = {'cwd': '', 'title': '', 'created': None, 'event': None, 'subagent': False,
              'mtime': datetime.fromtimestamp(stat.st_mtime, timezone.utc), 'ordinal': None}
    with path.open('rb') as stream:
        head = stream.read(min(128 * 1024, stat.st_size))
        for i, line in enumerate(head.splitlines()[:256]):
            try:
                event = json.loads(line)
                payload = event.get('payload') or {}
                if i == 0:
                    result['cwd'] = payload.get('cwd') or ''
                    result['created'] = parse_time(payload.get('timestamp') or event.get('timestamp'))
                    source = payload.get('source')
                    result['subagent'] = isinstance(source, dict) and 'subagent' in source
                if not result['title']:
                    msg = None
                    if event.get('type') == 'event_msg' and payload.get('type') == 'user_message':
                        msg = payload.get('message')
                    elif payload.get('type') == 'message' and payload.get('role') == 'user':
                        msg = ' '.join(c.get('text', '') for c in payload.get('content', []) if isinstance(c, dict))
                    if isinstance(msg, str) and msg.strip() and not msg.lstrip().startswith(('<environment_context>', '<INSTRUCTIONS>')):
                        result['title'] = ' '.join(msg.split())[:160]
            except (ValueError, TypeError, AttributeError):
                continue
        start = max(0, stat.st_size - MAX_CHUNK)
        stream.seek(start)
        if start:
            stream.readline()  # discard partial record
        for line in stream:
            try:
                event = json.loads(line)
                payload = event.get('payload') or {}
                ordinal = event.get('ordinal')
                if isinstance(ordinal, int):
                    result['ordinal'] = max(result['ordinal'] or 0, ordinal)
                if event.get('type') == 'response_item' or payload.get('type') in {
                    'user_message', 'agent_message', 'agent_reasoning', 'task_started',
                    'task_complete', 'thread_goal_updated', 'exec_command_end'}:
                    dt = parse_time(event.get('timestamp'))
                    if dt and (not result['event'] or dt > result['event']):
                        result['event'] = dt
            except (ValueError, TypeError, AttributeError):
                continue
    _CACHE[str(path)] = (key, result)
    return result


def prune_cache(paths):
    keep = {str(Path(p)) for p in paths}
    for path in list(_CACHE):
        if path not in keep:
            del _CACHE[path]


def profile_metadata(home):
    """Schema-adaptive SELECTs only; projection ordinals are never timestamps."""
    states, goals, warnings = {}, {}, []
    for filename, table in [('state_5.sqlite', 'threads'), ('goals_1.sqlite', 'thread_goals')]:
        path = Path(home) / filename
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                columns = {r[1] for r in db.execute('PRAGMA table_info(' + table + ')')}
                wanted = ['id', 'name', 'title', 'cwd', 'recency_at_ms', 'recency_at', 'updated_at_ms', 'updated_at'] if table == 'threads' else ['thread_id', 'status', 'updated_at_ms']
                selected = [c for c in wanted if c in columns]
                if wanted[0] not in selected:
                    raise ValueError('Unsupported metadata schema')
                rows = db.execute('SELECT ' + ','.join(selected) + ' FROM ' + table)
                target = states if table == 'threads' else goals
                for row in rows:
                    data = dict(zip(selected, row))
                    target[data[wanted[0]]] = data
        except (sqlite3.Error, ValueError):
            warnings.append(filename + ' metadata unavailable')
    return states, goals, warnings


def resolve_activity(meta, state, goal, index_time, now=None):
    now = now or datetime.now(timezone.utc)
    candidates = {'Conversation': meta.get('event'), 'Goal update': parse_time(goal.get('updated_at_ms')),
                  'Index update': parse_time(index_time),
                  'Saved recency': parse_time(state.get('recency_at_ms') or state.get('recency_at') or
                                             state.get('updated_at_ms') or state.get('updated_at')),
                  'File modified': meta.get('mtime'), 'Created': meta.get('created')}
    valid = {}
    lines = []
    for name, dt in candidates.items():
        if not dt:
            continue
        future = (dt - now).total_seconds() > 300
        lines.append(f'{name}: {dt.isoformat()}' + (' (clock ahead; ignored)' if future else ''))
        if not future:
            valid[name] = dt
    preferred = [valid[n] for n in ('Conversation', 'Goal update') if n in valid]
    fallback = [valid[n] for n in ('Index update', 'Saved recency') if n in valid]
    activity = max(preferred or fallback or [valid[n] for n in ('File modified', 'Created') if n in valid], default=None)
    return activity, '\n'.join(lines) or 'Activity time unavailable'


def relative_time(dt):
    if not dt:
        return 'Unknown'
    seconds = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if seconds < 60:
        return 'Just now'
    if seconds < 3600:
        return f'{seconds // 60}m ago'
    if seconds < 86400:
        return f'{seconds // 3600}h ago'
    return f'{seconds // 86400}d ago'
