"""Unified, provider-aware session discovery (read-only).

Each provider/profile is scanned independently: a missing installation,
malformed index or unreadable folder yields an error line for that source
only and never hides the other providers' sessions.
"""
from datetime import datetime, timezone

from core import claude_sessions, live_sessions
from core.claude_usage import claude_config_dir
from core.config import ACTIVE_CODEX_PROFILES, PROFILES, profile_display_name
from core.session_activity import prune_cache
from core.session_indexer import discover_sessions_for_profile

_MIN = datetime.min.replace(tzinfo=timezone.utc)


def mark_primer_sessions(items, primer_folder=None, known=None):
    """Tag conversations the Window Primer created (normally none: primers run
    without persistence). Identified by the primer's dedicated working folder
    or by ids the primer recorded; nothing on disk is changed."""
    import os
    from core import primer
    from core.automation_service import primer_session_ids
    folder = os.path.normcase(os.path.abspath(str(primer_folder or primer.primer_dir())))
    known = primer_session_ids() if known is None else known
    for item in items:
        in_folder = bool(item.cwd) and os.path.normcase(os.path.abspath(item.cwd)) == folder
        if in_folder or (item.provider, item.session_id.lower()) in known:
            item.is_primer = True
    return items


def discover_unified(show_legacy=False, include_claude=True, config_dir=None):
    items, errors = [], []
    keys = [k for k in ACTIVE_CODEX_PROFILES if k in PROFILES]
    for key in keys:
        try:
            items.extend(discover_sessions_for_profile(key, True))
        except (OSError, ValueError):
            errors.append(f'{profile_display_name(key)}: session discovery unavailable; check index and file access')
    from core.config import CLAUDE_KEY, ACTIVE_ACCOUNTS
    if include_claude and CLAUDE_KEY in ACTIVE_ACCOUNTS:
        root = config_dir or claude_config_dir()
        try:
            live = live_sessions.claude_live_sessions(root)
        except OSError:
            live = {}
        try:
            items.extend(claude_sessions.discover(claude_sessions.projects_dir(root), live))
        except OSError:
            errors.append('Claude: local history could not be read')
    from core import config
    for key in config.ACTIVE_ACCOUNTS:
        if config.provider_of(key) == 'agy':
            try:
                items.extend(antigravity_sessions(key, config.load_settings()['projects']))
            except (OSError, ValueError, AttributeError):
                errors.append('Antigravity cache unavailable.')
    prune_cache(s.transcript_path for s in items if s.transcript_path and s.provider == 'codex')
    mark_primer_sessions(items)
    items.sort(key=lambda s: (s.updated_at_dt or _MIN, s.provider, s.profile_key, s.session_id), reverse=True)
    return items, errors


def antigravity_sessions(account, projects, cache=None):
    import uuid
    import json
    from pathlib import Path
    from core.session_indexer import SessionItem
    cache = cache or Path.home() / '.gemini/antigravity-cli/cache/last_conversations.json'
    if not cache.is_file():
        return []
    data = json.loads(cache.read_text('utf8'))
    items = []
    for project in projects:
        sid = next((s for root,s in data.items() if Path(root) == Path(project['path'])), '')
        if sid:
            items.append(SessionItem(str(uuid.UUID(str(sid))), account, project['name'] + ' · last conversation',
                                     '', None, project['path'], provider='agy'))
    return items
