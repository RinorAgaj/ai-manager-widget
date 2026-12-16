import json
import os
from pathlib import Path
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from core.config import PROFILES
from core.session_activity import (parse_time, profile_metadata, transcript_metadata,
                                   resolve_activity, relative_time)

ROLLOUT_RE = re.compile(r'^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-fA-F-]{36})\.jsonl$')


@dataclass
class SessionItem:
    session_id: str
    profile_key: str
    thread_name: str
    updated_at_str: str
    updated_at_dt: Optional[datetime]
    cwd: str
    transcript_path: Optional[str] = None
    relative_transcript_path: Optional[str] = None
    file_size_bytes: int = 0
    is_indexed: bool = True
    activity_tooltip: str = ''
    goal_status: str = ''
    is_subagent: bool = False
    warning: str = ''
    # AI Manager: identity is (provider, profile, native session id). A copied
    # Codex conversation legitimately has the same native id in two profiles.
    provider: str = 'codex'
    live_status: str = ''
    is_primer: bool = False   # created by the Window Primer; hidden in Sessions by default

    def formatted_date(self):
        return relative_time(self.updated_at_dt)

    @property
    def ref(self):
        return (self.provider, self.profile_key, self.session_id)


def read_file_with_retry(file_path, max_retries=3, retry_delay=.05):
    for attempt in range(max_retries):
        try:
            with open(file_path, encoding='utf-8-sig') as stream:
                return stream.readlines()
        except OSError:
            if attempt + 1 == max_retries:
                raise OSError('Session index is unreadable; operation refused.') from None
            time.sleep(retry_delay * (attempt + 1))


def read_index(path, strict=False):
    records = {}
    if not Path(path).exists():
        return records
    for line in read_file_with_retry(path):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            sid = rec['id'].strip().lower()
            if not sid:
                raise ValueError('Empty ID')
            previous = records.get(sid)
            dt = parse_time(rec.get('updated_at'))
            prev_dt = parse_time(previous.get('updated_at')) if previous else None
            if previous is None or (dt and (prev_dt is None or dt >= prev_dt)):
                records[sid] = rec
        except (ValueError, KeyError, TypeError, AttributeError):
            if strict:
                raise ValueError('Malformed session index; repair it before writing.') from None
    return records


def scan_profile_transcripts(profile_dir):
    result = {}
    sessions = Path(profile_dir) / 'sessions'
    if not sessions.exists():
        return result
    def fail(error):
        raise OSError('Session directory could not be inspected.') from None
    for root, dirs, files in os.walk(sessions, onerror=fail):
        for filename in sorted(files):
            match = ROLLOUT_RE.fullmatch(filename)
            if not match:
                continue
            sid = match[1].lower()
            if sid in result:
                raise ValueError('Multiple transcripts have the same session ID; resolve before transfer.')
            path = Path(root) / filename
            if not path.resolve().is_relative_to(Path(profile_dir).resolve()):
                raise ValueError('Transcript resolves outside its profile home.')
            result[sid] = (str(path), str(path.relative_to(profile_dir)), path.stat().st_size)
    return result


def discover_sessions_for_profile(profile_key, include_unindexed=True):
    cfg = PROFILES.get(profile_key)
    if not cfg or not Path(cfg.home_dir).is_dir():
        return []
    transcripts = scan_profile_transcripts(cfg.home_dir)
    records = read_index(Path(cfg.home_dir) / 'session_index.jsonl', strict=True)
    states, goals, warnings = profile_metadata(cfg.home_dir)
    ids = records.keys() | transcripts.keys() if include_unindexed else records.keys()
    items = []
    for sid in ids:
        info = transcripts.get(sid)
        rec, state, goal = records.get(sid, {}), states.get(sid, {}), goals.get(sid, {})
        meta = transcript_metadata(info[0]) if info else {}
        cwd = meta.get('cwd') or state.get('cwd') or ''
        title = state.get('name') or rec.get('thread_name') or state.get('title') or meta.get('title')
        activity, tooltip = resolve_activity(meta, state, goal, rec.get('updated_at'))
        if not title:
            date = meta.get('created')
            title = f"{Path(cwd).name or 'Session'} · {date:%Y-%m-%d} · {sid[:8]}" if date else f"{Path(cwd).name or 'Session'} · {sid[:8]}"
        items.append(SessionItem(sid, profile_key, str(title), activity.isoformat() if activity else '',
                                 activity, cwd, info[0] if info else None, info[1] if info else None,
                                 info[2] if info else 0, sid in records, tooltip,
                                 goal.get('status', ''), meta.get('subagent', False),
                                 '; '.join(warnings + ([] if info else ['Conversation file missing']))))
    return items


def copy_session(session_id, source_profile, target_profile, overwrite=False, include_goal=True,
                 replace_goal=False, goal_only=False):
    from core.session_transfer import transfer_session
    from core.provider_policy import CrossProviderError, assert_codex_to_codex
    try:
        assert_codex_to_codex(source_profile, target_profile)
    except CrossProviderError as error:
        return False, 'Copy refused: ' + str(error)
    try:
        return transfer_session(session_id, source_profile, target_profile, overwrite,
                                include_goal, replace_goal, goal_only)
    except (ValueError, OSError) as error:
        message = str(error) if isinstance(error, ValueError) else 'File access failed; inspect retained recovery backups.'
        return False, 'Copy refused: ' + message
    except Exception:
        return False, 'Copy failed; inspect retained recovery backups before retrying.'
