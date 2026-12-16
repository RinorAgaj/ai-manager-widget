"""Read-only Claude discovery and live-session detection on synthetic trees."""
import json
from pathlib import Path

from core import claude_sessions as cs, live_sessions
from core.session_service import discover_unified
from tests.helpers import transcript

A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
C = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'


def rec(kind, **kw):
    base = {'type': kind, 'sessionId': A, 'timestamp': '2026-09-20T10:00:00Z', 'cwd': 'C:\\proj'}
    base.update(kw)
    return json.dumps(base)


def write(path, lines, tail=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines) + '\n' + tail, encoding='utf-8')
    return path


def test_titles_timestamps_malformed_and_partial_records(tmp_path):
    projects = tmp_path / 'projects'
    write(projects / 'C--proj' / f'{A}.jsonl', [
        rec('user', message={'role': 'user', 'content': '<command-name>/model</command-name>'}),
        rec('user', message={'role': 'user', 'content': [{'type': 'text', 'text': 'Fix the  login\nbug'}]}),
        '{not json',
        rec('assistant', timestamp='2026-09-21T08:00:00Z', message={'model': 'claude-x', 'content': []}),
        json.dumps({'type': 'ai-title', 'aiTitle': 'Login bug fix', 'sessionId': A}),
    ], tail='{"type":"user","timestamp":"2026-09-22')      # half-written final line
    items = cs.discover(projects)
    assert len(items) == 1
    item = items[0]
    assert item.provider == 'claude' and item.profile_key == 'CLAUDE' and item.session_id == A
    assert item.thread_name == 'Login bug fix' and item.cwd == 'C:\\proj'
    assert item.updated_at_dt.isoformat().startswith('2026-09-21T08:00')
    assert '1 unreadable record' in item.warning


def test_title_precedence_and_fallbacks(tmp_path):
    projects = tmp_path / 'projects'
    write(projects / 'p' / f'{A}.jsonl', [rec('user', message={'content': 'first prompt'}),
                                         json.dumps({'type': 'custom-title', 'customTitle': 'Named by me'}),
                                         json.dumps({'type': 'ai-title', 'aiTitle': 'AI name'})])
    write(projects / 'p' / f'{B}.jsonl', [rec('user', sessionId=B, message={'content': 'only a prompt'})])
    write(projects / 'p' / f'{C}.jsonl', [rec('attachment', sessionId=C),
                                         json.dumps({'type': 'last-prompt', 'lastPrompt': 'resume later'})])
    titles = {i.session_id: i.thread_name for i in cs.discover(projects)}
    assert titles == {A: 'Named by me', B: 'only a prompt', C: 'resume later'}


def test_nested_folders_and_non_uuid_files_are_not_sessions(tmp_path):
    projects = tmp_path / 'projects'
    write(projects / 'p' / f'{A}.jsonl', [rec('user', message={'content': 'main'})])
    write(projects / 'p' / A / 'subagents' / f'{B}.jsonl', [rec('user', sessionId=B, isSidechain=True)])
    write(projects / 'p' / 'memory' / 'MEMORY.md', ['notes'])
    write(projects / 'p' / 'sessions-index.json', ['{}'])
    write(projects / 'p' / 'not-a-session.jsonl', [rec('user')])
    assert [i.session_id for i in cs.discover(projects)] == [A]


def test_sidechain_transcript_is_flagged(tmp_path):
    projects = tmp_path / 'projects'
    write(projects / 'p' / f'{A}.jsonl', [rec('user', isSidechain=True, message={'content': 'sub task'})])
    assert cs.discover(projects)[0].is_subagent


def test_discovery_is_read_only(tmp_path):
    projects = tmp_path / 'projects'
    path = write(projects / 'p' / f'{A}.jsonl', [rec('user', message={'content': 'x'})])
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    cs.discover(projects)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert sorted(p.name for p in (projects / 'p').iterdir()) == [f'{A}.jsonl']


def test_live_registry_requires_matching_process_start(tmp_path):
    reg = tmp_path / 'sessions'
    reg.mkdir()
    (reg / '100.json').write_text(json.dumps({'pid': 100, 'sessionId': A, 'procStart': '555', 'status': 'busy'}))
    (reg / '200.json').write_text(json.dumps({'pid': 200, 'sessionId': B, 'procStart': '777'}))   # pid reused
    (reg / '300.json').write_text('{broken')
    (reg / '100.deadbeef.key').write_text('SECRET-PEER-TOKEN')
    opened = []
    real_read = Path.read_text
    def spy(self, *a, **k):
        opened.append(self.name)
        return real_read(self, *a, **k)
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(Path, 'read_text', spy)
    try:
        live = live_sessions.claude_live_sessions(tmp_path, creation_time=lambda pid: {100: 555, 200: 1}.get(pid))
    finally:
        mp.undo()
    assert live == {A: {'pid': 100, 'status': 'busy', 'cwd': '', 'kind': ''}}
    assert not any(name.endswith('.key') for name in opened)


def test_unified_discovery_isolates_provider_failures(homes, monkeypatch, tmp_path):
    transcript(homes[0])
    projects = Path(__import__('os').environ['CLAUDE_CONFIG_DIR']) / 'projects'
    write(projects / 'p' / f'{A}.jsonl', [rec('user', message={'content': 'claude one'})])
    (Path(homes[1]) / 'session_index.jsonl').write_text('{broken\n', encoding='utf-8')   # Lab index malformed
    items, errors = discover_unified()
    providers = sorted({(i.provider, i.profile_key) for i in items})
    assert providers == [('claude', 'CLAUDE'), ('codex', 'SAMPLE')]
    assert len(errors) == 1 and errors[0].startswith('Lab')
    monkeypatch.setattr(cs, 'discover', lambda *a, **k: (_ for _ in ()).throw(OSError('denied')))
    items, errors = discover_unified()
    assert [i.provider for i in items] == ['codex'] and any(e.startswith('Claude') for e in errors)


def test_inactive_codex_home_is_never_listed(homes):
    from core.config import PROFILES
    transcript(Path(PROFILES['CODEX'].home_dir))
    assert all(i.profile_key != 'CODEX' for i in discover_unified()[0])
    assert all(i.profile_key != 'CODEX' for i in discover_unified(show_legacy=True)[0])
