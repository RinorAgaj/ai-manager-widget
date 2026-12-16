"""Explicit copy/repair operations with durable backups and compensating recovery.

No operation runs on import. No Codex schema, credentials, or history projections
are modified. An interrupted operation blocks further writes until restored.
"""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

from core.config import PROFILES
from core import goal_store, session_safety
from core.session_indexer import (scan_profile_transcripts, read_index,
                                  discover_sessions_for_profile, ROLLOUT_RE)

BACKUPS = '.ai-manager-public-backups'


def fingerprint(path):
    if not Path(path).exists():
        return None
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def safe_path(home, relative):
    home = Path(home).resolve()
    path = home / relative
    if Path(relative).is_absolute() or not path.resolve().is_relative_to(home) or path.resolve() == home:
        raise ValueError('Transfer path is outside the affected home.')
    cursor = path
    while cursor != home:
        if cursor.is_symlink() or (hasattr(cursor, 'is_junction') and cursor.is_junction()):
            raise ValueError('Linked transfer paths are not supported.')
        cursor = cursor.parent
    if path.is_file() and path.stat().st_nlink > 1:
        raise ValueError('Hard-linked transfer files are not supported.')
    return path


def durable_copy(source, target):
    shutil.copy2(source, target)
    with Path(target).open('r+b') as stream:
        os.fsync(stream.fileno())


def validate_journal(home, operation, journal):
    """Recovery records can name only the two file types this feature writes."""
    try:
        sid = str(uuid.UUID(journal['thread_id']))
        if journal['version'] != 1 or journal['kind'] not in ('copy', 'goal-only', 'index-repair'):
            raise ValueError()
        seen = set()
        for item in journal['files']:
            path = safe_path(home, item['target'])
            relative = path.relative_to(Path(home).resolve())
            is_index = relative == Path('session_index.jsonl')
            match = ROLLOUT_RE.fullmatch(path.name)
            is_transcript = relative.parts[0] == 'sessions' and match and match[1].lower() == sid
            label = 'index' if is_index else 'transcript'
            if (not (is_index or is_transcript) or str(relative) in seen or
                    item['backup'] != label + '.bak' or item['stage'] != label + '.staged'):
                raise ValueError()
            seen.add(str(relative))
            safe_path(operation, item['backup'])
            safe_path(operation, item['stage'])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ValueError('Invalid recovery record; no restore attempted.') from None


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def save_journal(operation, journal):
    atomic_bytes(operation / 'operation.json', json.dumps(journal, indent=2).encode('utf-8'))


def operations(home):
    root = safe_path(home, BACKUPS)
    if not root.exists():
        return []
    found = []
    for path in sorted(root.iterdir()):
        if not path.is_dir() or path.is_symlink():
            continue
        try:
            data = json.loads((path / 'operation.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {'status': 'unreadable'}
        found.append((path, data))
    return found


def assert_no_pending(home):
    if any(data.get('status') not in {'complete', 'restored'} for _, data in operations(home)):
        raise ValueError('An unresolved transfer backup exists. Restore it before another change.')


def validate_transcript(path, sid):
    ordinal, lines = -1, 0
    with Path(path).open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                raise ValueError('Incomplete transcript record; wait for Codex to close cleanly.')
            try:
                event = json.loads(line)
                if lines == 0 and (event.get('payload') or {}).get('id') != sid:
                    raise ValueError('Transcript identity does not match the selected session.')
                value = event.get('ordinal')
                if value is not None:
                    if not isinstance(value, int) or value <= ordinal:
                        raise ValueError('Transcript ordinals are not strictly increasing.')
                    ordinal = value
                lines += 1
            except (json.JSONDecodeError, AttributeError, TypeError):
                raise ValueError('Malformed transcript; transfer refused.') from None
    if not lines:
        raise ValueError('Empty transcript; transfer refused.')
    return ordinal


def is_prefix(shorter, longer):
    if Path(shorter).stat().st_size > Path(longer).stat().st_size:
        return False
    with open(shorter, 'rb') as first, open(longer, 'rb') as second:
        for chunk in iter(lambda: first.read(1024 * 1024), b''):
            if chunk != second.read(len(chunk)):
                return False
    return True


def check_projection(home, sid, transcript, ordinal):
    path = Path(home) / 'thread_history_1.sqlite'
    if not path.exists():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT next_rollout_byte_offset,next_rollout_ordinal '
                         'FROM thread_history_projection_state WHERE thread_id=?', (sid,)).fetchone()
        if row and (transcript is None or row[0] > Path(transcript).stat().st_size or
                    (ordinal >= 0 and row[1] > ordinal + 1)):
            raise ValueError('Destination history projection is incompatible; transfer refused.')


def index_bytes(path, sid, record):
    existing = Path(path).read_bytes() if Path(path).exists() else b''
    records = read_index(path, strict=True)
    if records.get(sid) == record:
        return existing
    # Preserve unrelated lines and order byte-for-byte; replace only this ID.
    kept = []
    for line in existing.splitlines(keepends=True):
        if line.strip() and json.loads(line.decode('utf-8-sig')).get('id', '').strip().lower() == sid:
            continue
        kept.append(line)
    data = b''.join(kept)
    if data and not data.endswith(b'\n'):
        data += b'\n'
    return data + (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')


def new_operation(home, sid, kind):
    name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + '-' + uuid.uuid4().hex[:8]
    operation = safe_path(home, str(Path(BACKUPS) / name))
    operation.mkdir(parents=True, exist_ok=False)
    return operation, {'version': 1, 'thread_id': sid, 'kind': kind, 'status': 'preparing',
                       'created': datetime.now(timezone.utc).isoformat(), 'files': [], 'goal': False}


def stage_file(operation, journal, home, target, after, label):
    target = Path(target)
    relative = str(target.relative_to(home))
    safe_path(home, relative)
    before = fingerprint(target)
    backup = label + '.bak'
    if before is not None:
        durable_copy(target, operation / backup)
        if fingerprint(operation / backup) != before:
            raise ValueError('File changed during backup; retry after closing Codex.')
    stage = label + '.staged'
    if isinstance(after, Path):
        durable_copy(after, operation / stage)
    else:
        atomic_bytes(operation / stage, after)
    journal['files'].append({'target': relative, 'backup': backup, 'stage': stage,
                             'before': before, 'after': fingerprint(operation / stage)})


def install_files(operation, journal, home):
    for item in journal['files']:
        target = safe_path(home, item['target'])
        if fingerprint(target) != item['before']:
            raise ValueError('Destination changed after confirmation; transfer cancelled.')
    for item in journal['files']:
        target = safe_path(home, item['target'])
        # Retain staged bytes for recovery verification; replace via a sibling.
        temp = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(operation / item['stage'], temp)
            with temp.open('r+b') as stream:
                os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()
        if fingerprint(target) != item['after']:
            raise ValueError('Copied file verification failed.')


def restore_operation(home, operation, confirmed=False):
    if not confirmed:
        raise ValueError('Restore requires confirmation.')
    home = Path(home).resolve()
    operation = Path(operation).resolve()
    if operation.parent != safe_path(home, BACKUPS).resolve():
        raise ValueError('Backup is outside this profile.')
    journal = json.loads((operation / 'operation.json').read_text(encoding='utf-8'))
    validate_journal(home, operation, journal)
    if journal.get('version') != 1 or journal.get('status') == 'unreadable':
        raise ValueError('Unsupported recovery record.')
    targets = [safe_path(home, item['target']) for item in journal['files']]
    session_safety.assert_idle([home], targets)
    for item, target in zip(journal['files'], targets):
        if fingerprint(target) not in (item['before'], item['after']):
            raise ValueError('Destination changed since transfer; automatic restore refused.')
        backup = safe_path(operation, item['backup'])
        if item['before'] is not None and fingerprint(backup) != item['before']:
            raise ValueError('Backup verification failed; restore refused.')
    db = None
    try:
        if journal['goal']:
            db = goal_store.connect(home / 'goals_1.sqlite', writable=True)
            db.execute('BEGIN IMMEDIATE')
            with closing(goal_store.connect(operation / 'goals.before.bak')) as before_db:
                before = goal_store.read_state(before_db, journal['thread_id'])
            with closing(goal_store.connect(operation / 'goals.source.bak')) as source_db:
                after = goal_store.read_state(source_db, journal['thread_id'])
            current = goal_store.read_state(db, journal['thread_id'])
            if current not in (before, after):
                raise ValueError('Destination goal progressed since transfer; restore refused.')
            goal_store.put_state(db, journal['thread_id'], *before, replace=True)
        for item, target in zip(journal['files'], targets):
            if item['before'] is None:
                if target.exists():
                    target.unlink()
            else:
                atomic_bytes(target, safe_path(operation, item['backup']).read_bytes())
            if fingerprint(target) != item['before']:
                raise ValueError('Restore verification failed.')
        if db:
            db.commit()
        journal['status'] = 'restored'
        save_journal(operation, journal)
    finally:
        if db:
            db.close()


def transfer_session(sid, source_profile, target_profile, overwrite=False, include_goal=True,
                     replace_goal=False, goal_only=False):
    try:
        sid = str(uuid.UUID(sid.strip()))
    except (ValueError, AttributeError):
        raise ValueError('Invalid session ID.') from None
    from core.provider_policy import assert_codex_to_codex
    assert_codex_to_codex(source_profile, target_profile)  # before any filesystem access
    if source_profile == target_profile:
        raise ValueError('Source and destination are identical.')
    if source_profile not in PROFILES or target_profile not in PROFILES:
        raise ValueError('Invalid profile selected.')
    source = Path(PROFILES[source_profile].home_dir).resolve()
    dest = Path(PROFILES[target_profile].home_dir).resolve()
    if source == dest:
        raise ValueError('Source and destination resolve to the same home.')
    for home in (source, dest):
        for name in ('session_index.jsonl', 'goals_1.sqlite', 'thread_history_1.sqlite'):
            path = safe_path(home, name)
            if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
                raise ValueError('Linked session state is not supported for transfer.')
    src_map, dst_map = scan_profile_transcripts(source), scan_profile_transcripts(dest)
    if sid not in src_map:
        raise ValueError('Source transcript is missing.')
    src = Path(src_map[sid][0])
    dst = Path(dst_map[sid][0]) if sid in dst_map else safe_path(dest, src_map[sid][1])
    src_index, dst_index = source / 'session_index.jsonl', dest / 'session_index.jsonl'
    paths = [src, dst, src_index, dst_index]
    session_safety.assert_idle([source, dest], paths)
    assert_no_pending(dest)
    before_source = fingerprint(src)
    validate_transcript(src, sid)
    dest_ordinal = validate_transcript(dst, sid) if dst.exists() else -1
    check_projection(dest, sid, dst if dst.exists() else None, dest_ordinal)
    identical = dst.exists() and fingerprint(dst) == before_source
    if goal_only:
        if not include_goal or not identical:
            raise ValueError('Goal-only repair requires identical transcripts and a missing destination goal.')
    elif dst.exists() and not identical:
        if not is_prefix(dst, src):
            raise ValueError('Destination has additional or divergent history. It will not be overwritten or merged.')
        if not overwrite:
            raise ValueError('Destination transcript exists; confirm replacement first.')
    src_records = read_index(src_index, strict=True)
    dst_records = read_index(dst_index, strict=True)
    source_goal = goal_store.inspect_goal(source, sid) if include_goal else (None, False)
    dest_goal = goal_store.inspect_goal(dest, sid)
    if goal_only and (dest_goal[0] or not source_goal[0]):
        raise ValueError('Goal-only repair requires a source goal and no destination goal.')
    goal_change = bool(source_goal[0]) and source_goal != dest_goal
    if goal_change and dest_goal[0] and not replace_goal:
        raise ValueError('Destination goal differs; confirm its replacement separately.')
    if not identical and dest_goal[0] and not source_goal[0]:
        raise ValueError('Transcript replacement would leave an unmatched destination goal; refused.')
    if goal_change:
        with closing(goal_store.connect(dest / 'goals_1.sqlite')) as check_db:
            goal_store.validate(check_db)
            if check_db.execute('SELECT 1 FROM thread_goals WHERE goal_id=? AND thread_id<>?',
                                (source_goal[0]['goal_id'], sid)).fetchone():
                raise ValueError('Goal ID belongs to another destination thread; copy refused.')
    item = next(s for s in discover_sessions_for_profile(source_profile) if s.session_id == sid)
    record = src_records.get(sid) or {'id': sid, 'thread_name': item.thread_name,
                                     'updated_at': item.updated_at_str}
    if not goal_only and sid in dst_records and dst_records[sid] != record and not overwrite:
        raise ValueError('Destination index metadata differs; confirm replacement first.')
    after_index = index_bytes(dst_index, sid, record)
    change_index = not goal_only and (not dst_index.exists() or dst_index.read_bytes() != after_index)
    if identical and not goal_change and not change_index:
        return True, 'Conversation and selected goal are already identical; no changes made.'
    operation, journal = new_operation(dest, sid, 'goal-only' if goal_only else 'copy')
    save_journal(operation, journal)
    db = None
    try:
        if not goal_only and not identical:
            stage_file(operation, journal, dest, dst, src, 'transcript')
        if change_index:
            stage_file(operation, journal, dest, dst_index, after_index, 'index')
        if src_index.exists():
            durable_copy(src_index, operation / 'source-index.bak')
        if goal_change:
            goal_store.snapshot(source / 'goals_1.sqlite', operation / 'goals.source.bak')
            goal_store.snapshot(dest / 'goals_1.sqlite', operation / 'goals.before.bak')
            with closing(goal_store.connect(operation / 'goals.source.bak')) as snap:
                if goal_store.read_state(snap, sid) != source_goal:
                    raise ValueError('Source goal changed during preparation; retry.')
            journal['goal'] = True
        journal['status'] = 'pending'
        save_journal(operation, journal)
        session_safety.assert_idle([source, dest], paths)
        if fingerprint(src) != before_source or (include_goal and goal_store.inspect_goal(source, sid) != source_goal):
            raise ValueError('Source changed during preparation; transfer cancelled.')
        if goal_change:
            db = goal_store.connect(dest / 'goals_1.sqlite', writable=True)
            db.execute('BEGIN IMMEDIATE')
            if goal_store.read_state(db, sid) != dest_goal:
                raise ValueError('Destination goal changed after confirmation.')
            before_count = db.execute('SELECT count(*) FROM thread_goals').fetchone()[0]
            goal_store.put_state(db, sid, *source_goal, replace=replace_goal)
            expected = before_count + int(dest_goal[0] is None)
            if db.execute('SELECT count(*) FROM thread_goals').fetchone()[0] != expected:
                raise ValueError('Goal row count verification failed.')
        install_files(operation, journal, dest)
        if db:
            db.commit()
            db.close()
            db = None
            if goal_store.inspect_goal(dest, sid) != source_goal:
                raise ValueError('Committed goal verification failed.')
        journal['status'] = 'complete'
        save_journal(operation, journal)
        return True, 'Session copied. Source preserved. Verified recovery backups: ' + operation.name
    except Exception:
        if db:
            db.rollback()
            db.close()
            db = None
        try:
            # Staging failures have not changed destination data.
            if journal['status'] == 'preparing':
                journal['status'] = 'restored'
                save_journal(operation, journal)
            else:
                restore_operation(dest, operation, confirmed=True)
        except Exception:
            raise ValueError('Transfer interrupted; backups retained. Use Restore transfer before retrying.') from None
        raise


def repair_index(profile_key, sid, title, confirmed=False):
    if not confirmed:
        raise ValueError('Index repair requires confirmation.')
    sid = str(uuid.UUID(sid))
    home = Path(PROFILES[profile_key].home_dir).resolve()
    transcript = scan_profile_transcripts(home).get(sid)
    if not transcript:
        raise ValueError('Conversation file is missing.')
    index = home / 'session_index.jsonl'
    session_safety.assert_idle([home], [transcript[0], index])
    assert_no_pending(home)
    validate_transcript(transcript[0], sid)
    if sid in read_index(index, strict=True):
        return 'Session is already in the index; no changes made.'
    item = next(s for s in discover_sessions_for_profile(profile_key) if s.session_id == sid)
    record = {'id': sid, 'thread_name': title.strip() or item.thread_name, 'updated_at': item.updated_at_str}
    operation, journal = new_operation(home, sid, 'index-repair')
    save_journal(operation, journal)
    try:
        stage_file(operation, journal, home, index, index_bytes(index, sid, record), 'index')
        journal['status'] = 'pending'
        save_journal(operation, journal)
        session_safety.assert_idle([home], [transcript[0], index])
        install_files(operation, journal, home)
        if read_index(index, strict=True).get(sid) != record:
            raise ValueError('Index verification failed.')
        journal['status'] = 'complete'
        save_journal(operation, journal)
        return 'Session added to index; original index backed up.'
    except Exception:
        restore_operation(home, operation, confirmed=True)
        raise


def cleanup_candidates(home, now=None):
    now = now or datetime.now(timezone.utc)
    completed = [(p, d) for p, d in operations(home) if d.get('status') in {'complete', 'restored'}]
    candidates = []
    for path, data in completed[:-10]:
        try:
            if now - datetime.fromisoformat(data['created']) > timedelta(days=30):
                candidates.append(path)
        except (KeyError, ValueError):
            continue
    return candidates


def cleanup_backups(home, selected, confirmed=False):
    if not confirmed:
        raise ValueError('Backup cleanup requires confirmation.')
    session_safety.assert_idle([home])
    allowed = {p.resolve() for p in cleanup_candidates(home)}
    targets = [Path(p).resolve() for p in selected]
    if any(p not in allowed for p in targets):
        raise ValueError('Cleanup selection changed or contains protected backups.')
    for path in targets:
        shutil.rmtree(path)
    return len(targets)
