from contextlib import closing
import json
import sqlite3
import shutil
from pathlib import Path
import pytest
from core import goal_store, session_transfer as transfer, session_safety
from core.session_indexer import copy_session, read_index
from tests.helpers import SID, OTHER, make_db, add_goal, transcript


@pytest.mark.parametrize('status', sorted(goal_store.STATUSES))
@pytest.mark.parametrize('budget', [None, 0, 999999])
@pytest.mark.parametrize('deferred', [False, True])
def test_goal_copy_exact_and_restore(homes, status, budget, deferred):
    source, dest = homes
    make_db(source)
    make_db(dest)
    goal = add_goal(source, status, budget, deferred=deferred)
    unrelated = add_goal(dest, sid=OTHER, goal_id='unrelated')
    src = transcript(source)
    original = src.read_bytes()
    ok, _ = copy_session(SID, 'SAMPLE', 'LAB')
    assert ok
    assert goal_store.inspect_goal(dest, SID) == (goal, deferred)
    assert goal_store.inspect_goal(dest, OTHER)[0] == unrelated
    assert src.read_bytes() == original
    assert not (source / transfer.BACKUPS).exists()
    operation, data = transfer.operations(dest)[0]
    assert data['status'] == 'complete'
    assert (operation / 'goals.before.bak').exists()
    assert (operation / 'transcript.staged').read_bytes() == original
    transfer.restore_operation(dest, operation, confirmed=True)
    assert goal_store.inspect_goal(dest, SID) == (None, False)
    assert goal_store.inspect_goal(dest, OTHER)[0] == unrelated
    assert not (dest / src.relative_to(source)).exists()
    assert not (dest / 'session_index.jsonl').exists()


def test_wal_backup_includes_uncheckpointed_commit(homes, tmp_path):
    source, _ = homes
    path = make_db(source)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?,?)',
                       (SID, 'wal-goal', 'Synthetic WAL task', 'paused', None, 7, 8, 9, 10))
        writer.commit()
        assert Path(str(path) + '-wal').stat().st_size > 0
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as main_only:
            assert main_only.execute('SELECT count(*) FROM thread_goals').fetchone()[0] == 0
        backup = tmp_path / 'wal-safe.bak'
        goal_store.snapshot(path, backup)
        with closing(goal_store.connect(backup)) as snap:
            assert goal_store.read_goal(snap, SID)['tokens_used'] == 7


def test_goal_collision_refused_without_backup(homes):
    source, dest = homes
    make_db(source)
    make_db(dest)
    add_goal(source)
    add_goal(dest, sid=OTHER)
    transcript(source)
    ok, message = copy_session(SID, 'SAMPLE', 'LAB', replace_goal=True)
    assert not ok and 'another destination thread' in message
    assert not (dest / transfer.BACKUPS).exists()


def test_goal_conflict_requires_separate_confirmation(homes):
    source, dest = homes
    make_db(source)
    make_db(dest)
    goal = add_goal(source)
    add_goal(dest, status='paused')
    transcript(source)
    transcript(dest)
    assert not copy_session(SID, 'SAMPLE', 'LAB', overwrite=True)[0]
    assert copy_session(SID, 'SAMPLE', 'LAB', overwrite=True, replace_goal=True)[0]
    assert goal_store.inspect_goal(dest, SID)[0] == goal


def test_newer_or_divergent_destination_never_overwritten(homes):
    source, dest = homes
    transcript(source, messages=1)
    dst = transcript(dest, messages=2)
    before = dst.read_bytes()
    ok, message = copy_session(SID, 'SAMPLE', 'LAB', overwrite=True)
    assert not ok and 'additional or divergent' in message
    assert dst.read_bytes() == before
    assert not (dest / transfer.BACKUPS).exists()


def test_fast_forward_backs_up_transcript_and_index(homes):
    source, dest = homes
    src = transcript(source, messages=2)
    dst = transcript(dest, messages=1)
    before = dst.read_bytes()
    index = dest / 'session_index.jsonl'
    index.write_text(json.dumps({'id': OTHER, 'thread_name': 'Keep me'}) + '\n', encoding='utf-8')
    previous_index = index.read_bytes()
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert copy_session(SID, 'SAMPLE', 'LAB', overwrite=True)[0]
    operation, _ = transfer.operations(dest)[0]
    assert (operation / 'transcript.bak').read_bytes() == before
    assert (operation / 'index.bak').read_bytes() == previous_index
    assert dst.read_bytes() == src.read_bytes()
    assert read_index(index)[OTHER]['thread_name'] == 'Keep me'
    transfer.restore_operation(dest, operation, confirmed=True)
    assert dst.read_bytes() == before and index.read_bytes() == previous_index


def test_failure_after_file_replacement_rolls_back(homes, monkeypatch):
    source, dest = homes
    make_db(source)
    make_db(dest)
    add_goal(source)
    src = transcript(source)
    install = transfer.install_files
    def fail(*args):
        install(*args)
        raise OSError('synthetic disk failure')
    monkeypatch.setattr(transfer, 'install_files', fail)
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert not (dest / src.relative_to(source)).exists()
    assert goal_store.inspect_goal(dest, SID) == (None, False)
    assert transfer.operations(dest)[0][1]['status'] == 'restored'


def test_interrupted_recovery_blocks_retry_and_can_be_restored(homes, monkeypatch):
    source, dest = homes
    src = transcript(source)
    install, restore = transfer.install_files, transfer.restore_operation
    def fail(*args):
        install(*args)
        raise OSError('synthetic interruption')
    monkeypatch.setattr(transfer, 'install_files', fail)
    monkeypatch.setattr(transfer, 'restore_operation', lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert (dest / src.relative_to(source)).exists()
    operation, data = transfer.operations(dest)[0]
    assert data['status'] == 'pending'
    assert 'unresolved' in copy_session(SID, 'SAMPLE', 'LAB')[1]
    monkeypatch.setattr(transfer, 'restore_operation', restore)
    restore(dest, operation, confirmed=True)
    assert not (dest / src.relative_to(source)).exists()


def test_progress_after_copy_prevents_restore(homes):
    source, dest = homes
    transcript(source)
    assert copy_session(SID, 'SAMPLE', 'LAB')[0]
    transcript(dest, messages=2)
    with pytest.raises(ValueError, match='changed since transfer'):
        transfer.restore_operation(dest, transfer.operations(dest)[0][0], confirmed=True)


def test_missing_database_and_opt_out(homes):
    source, dest = homes
    make_db(source)
    add_goal(source)
    transcript(source)
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert copy_session(SID, 'SAMPLE', 'LAB', include_goal=False)[0]
    assert not (dest / 'goals_1.sqlite').exists()


def test_goal_only_repair_does_not_touch_transcript_or_index(homes):
    source, dest = homes
    make_db(source)
    make_db(dest)
    goal = add_goal(source)
    transcript(source)
    dst = transcript(dest)
    before = dst.stat().st_mtime_ns
    assert copy_session(SID, 'SAMPLE', 'LAB', goal_only=True)[0]
    assert dst.stat().st_mtime_ns == before
    assert not (dest / 'session_index.jsonl').exists()
    assert goal_store.inspect_goal(dest, SID)[0] == goal
    assert not copy_session(SID, 'SAMPLE', 'LAB', goal_only=True)[0]


def test_active_gate_and_source_change_refuse(homes, monkeypatch):
    source, dest = homes
    src = transcript(source)
    def busy(*args):
        raise ValueError('Codex is active')
    monkeypatch.setattr(session_safety, 'assert_idle', busy)
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert not (dest / transfer.BACKUPS).exists()
    calls = []
    def changing(*args):
        calls.append(1)
        if len(calls) == 2:
            transcript(source, messages=2)
    monkeypatch.setattr(session_safety, 'assert_idle', changing)
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert not (dest / src.relative_to(source)).exists()


def test_projection_mismatch_refused(homes):
    source, dest = homes
    transcript(source)
    with sqlite3.connect(dest / 'thread_history_1.sqlite') as db:
        db.execute('CREATE TABLE thread_history_projection_state(thread_id TEXT, next_rollout_byte_offset INTEGER, next_rollout_ordinal INTEGER)')
        db.execute('INSERT INTO thread_history_projection_state VALUES (?,100,5)', (SID,))
    assert 'projection' in copy_session(SID, 'SAMPLE', 'LAB')[1]


def test_index_repair_confirm_backup_and_idempotence(homes):
    source, _ = homes
    transcript(source)
    with pytest.raises(ValueError, match='confirmation'):
        transfer.repair_index('SAMPLE', SID, 'Reviewed title')
    transfer.repair_index('SAMPLE', SID, 'Reviewed title', confirmed=True)
    assert read_index(source / 'session_index.jsonl')[SID]['thread_name'] == 'Reviewed title'
    transfer.repair_index('SAMPLE', SID, 'Different', confirmed=True)
    assert len(transfer.operations(source)) == 1


def test_unsupported_schema_and_malformed_index_fail_closed(homes):
    source, dest = homes
    transcript(source)
    make_db(source)
    make_db(dest)
    add_goal(source)
    with sqlite3.connect(dest / 'goals_1.sqlite') as db:
        db.execute('ALTER TABLE thread_goals ADD COLUMN unknown INTEGER')
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    (source / 'session_index.jsonl').write_text('{bad json}\n', encoding='utf-8')
    assert not copy_session(SID, 'SAMPLE', 'LAB', include_goal=False)[0]
    assert not (dest / transfer.BACKUPS).exists()


def test_duplicate_transcripts_fail_closed(homes):
    source, _ = homes
    path = transcript(source)
    shutil.copy2(path, path.with_name(path.name.replace('12-00-00', '13-00-00')))
    assert 'Multiple transcripts' in copy_session(SID, 'SAMPLE', 'LAB')[1]


def test_existing_index_metadata_requires_confirmation(homes):
    source, dest = homes
    transcript(source)
    index = dest / 'session_index.jsonl'
    index.write_text(json.dumps({'id': SID, 'thread_name': 'Destination title'}) + '\n', encoding='utf-8')
    before = index.read_bytes()
    assert not copy_session(SID, 'SAMPLE', 'LAB')[0]
    assert index.read_bytes() == before
    assert copy_session(SID, 'SAMPLE', 'LAB', overwrite=True)[0]
