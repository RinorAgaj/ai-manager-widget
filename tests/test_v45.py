"""4.5: Session Queue, terminal typing, Codex live detection, reset timing,
primer model choice + Prime all, flat scheduler cost."""
import json
import sqlite3
import time
from pathlib import Path

import pytest

from core import (automation_service as AS, cli_resolver, console_input as CI, dpapi,
                  jobs as J, launch, live_sessions as LS, primer, session_queue as Q)
from core.config import CLAUDE_KEY, PROFILES, ACTIVE_CODEX_PROFILES
from core.quota_tracker import ProfileQuotaData

T1 = '00000001-1111-4000-8000-000000000001'
T2 = '00000002-1111-4000-8000-000000000002'
T3 = '00000003-1111-4000-8000-000000000003'
C1 = '00000004-1111-4000-8000-000000000004'


# ------------------------------------------------------------ fixtures
def make_state(home, threads):
    path = Path(home) / 'state_5.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, '
                   'updated_at INTEGER, source TEXT, cwd TEXT, title TEXT, sandbox_policy TEXT, approval_mode TEXT, '
                   'archived INTEGER DEFAULT 0, thread_source TEXT, name TEXT, model TEXT, first_user_message TEXT)')
        for t in threads:
            row = {'rollout_path': '', 'created_at': 1, 'updated_at': int(time.time()), 'source': 'cli',
                   'cwd': '\\\\?\\C:\\proj', 'title': 'Title', 'sandbox_policy': '{"type":"disabled"}',
                   'approval_mode': 'never', 'archived': 0, 'thread_source': 'user', 'name': None, 'model': 'gpt-x',
                   'first_user_message': ''}
            row.update(t)
            cols = ','.join(row)
            db.execute(f'INSERT INTO threads ({cols}) VALUES ({",".join("?" for _ in row)})', list(row.values()))
    return path


def make_logs(home, rows):
    path = Path(home) / 'logs_2.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, process_uuid TEXT, '
                   'thread_id TEXT)')
        db.executemany('INSERT INTO logs (ts, process_uuid, thread_id) VALUES (?,?,?)', rows)
    return path


def make_queue(home, items=()):
    path = Path(home) / 'queue_1.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE queued_items (id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, '
                   'queue_order INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)')
        db.executemany('INSERT INTO queued_items VALUES (?,?,?,?,?,?)', [(i, T1, '{}', 0, 0, 0) for i in items])
    return path


def proc(pid, since, argv=('codex.exe',), console=True):
    return {'pid': pid, 'created': int(since * 1e7) + LS.EPOCH_AS_FILETIME, 'since': since, 'cmd': ' '.join(argv),
            'argv': list(argv), 'host': 'Windows Terminal', 'console': console}


@pytest.fixture
def service(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['claude.exe'] + args)
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda args: ['node', 'codex.js'] + args)
    monkeypatch.setattr(AS.live_sessions, 'claude_live_sessions', lambda *a, **k: {})
    monkeypatch.setattr(AS.live_sessions, 'codex_live_state', lambda *a, **k: {'sessions': {}, 'unattributed': 0})
    svc = AS.AutomationService(db_path=tmp_path / 'jobs.db')
    svc.tick_timer.stop()
    spawned = []

    def fake_spawn(spec, job_id='', popen=None):
        spawned.append(spec)
        return {'host_pid': 999999, 'record': str(tmp_path / f'{job_id}.record.json'), 'spec': 'x',
                'launched_at': time.time()}
    monkeypatch.setattr(AS.launch, 'spawn', fake_spawn)
    svc.spawned = spawned
    yield svc
    svc.begin_shutdown()


def session(provider='codex', account='SAMPLE', sid=T1, cwd=None, **kw):
    base = {'provider': provider, 'account': account, 'session_id': sid, 'title': 'Fix the parser',
            'cwd': cwd or str(Path.cwd()), 'transcript': ''}
    base.update(kw)
    return base


def dispatch_due(svc):
    job = svc.core.due_jobs()[0]
    message = svc.dispatch_message(job)
    return svc.store.get(job.id), message


# ------------------------------------------------------- console typing
def test_typing_plan_is_text_line_breaks_and_one_final_enter():
    assert CI.plan_steps('hello', True) == [{'type': 'text', 'value': 'hello'}, {'type': 'enter'}]
    steps = CI.plan_steps('one\r\ntwo\n\n', True)          # trailing blank lines never become extra Enters
    assert steps == [{'type': 'text', 'value': 'one'}, {'type': 'text', 'value': '\\'}, {'type': 'enter'},
                     {'type': 'text', 'value': 'two'}, {'type': 'enter'}]
    assert CI.plan_steps('', True) == [{'type': 'enter'}]             # "Only press Enter"
    assert CI.clean_text('a\tb\x07c\x1b[31m') == 'a    bc[31m'          # no control keys, Tab never completes
    with pytest.raises(CI.SendError):
        CI.plan_steps('x' * (CI.MAX_CHARS + 1))


def test_key_records_are_key_down_up_pairs_with_surrogates():
    records = CI._records_for({'type': 'text', 'value': 'a🚀'})
    assert len(records) == 6                                         # 'a' + two UTF-16 units, down+up each
    assert [r.Event.KeyEvent.bKeyDown for r in records] == [1, 0, 1, 0, 1, 0]
    enter = CI._records_for({'type': 'enter'})
    assert enter[0].Event.KeyEvent.wVirtualKeyCode == CI.VK_RETURN and enter[0].Event.KeyEvent.UnicodeChar == '\r'


def test_typing_refuses_a_changed_or_wrong_process(monkeypatch):
    monkeypatch.setattr(LS, 'process_creation_filetime', lambda pid: {5: 111}.get(pid))
    from core import winproc
    monkeypatch.setattr(winproc, 'image_name', lambda pid: 'claude.exe')
    assert CI.identity_problem(5, 111, 'claude.exe') is None
    assert 'changed' in CI.identity_problem(5, 222, 'claude.exe')
    assert 'not codex.exe' in CI.identity_problem(5, 111, 'codex.exe')
    assert 'no longer running' in CI.identity_problem(6, 111, 'claude.exe')
    with pytest.raises(CI.SendError, match='changed'):
        CI.send(5, 222, 'claude.exe', [{'type': 'enter'}], runner=lambda *a, **k: pytest.fail('typed'))


def test_typing_runs_in_a_child_and_leaves_no_message_on_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(CI, 'identity_problem', lambda *a: None)
    seen = {}

    def runner(argv, **kw):
        spec = Path(argv[-1])
        seen['spec'] = json.loads(spec.read_text(encoding='utf-8'))
        seen['argv'] = argv
        spec.unlink()
        Path(str(spec) + '.result').write_text(json.dumps({'ok': True, 'keys': 3}), encoding='utf-8')
    result = CI.send(7, 1, 'claude.exe', CI.plan_steps('hi'), runner=runner)
    assert result['ok'] and seen['argv'][-2] == '--console-send' and seen['spec']['pid'] == 7
    assert seen['spec']['steps'][0] == {'type': 'text', 'value': 'hi'}
    assert not list(Path(seen['argv'][-1]).parent.glob('*.console.json*'))

    def failing(argv, **kw):
        Path(argv[-1] + '.result').write_text(json.dumps({'ok': False, 'error': 'Could not attach'}), encoding='utf-8')
    with pytest.raises(CI.SendError, match='Could not attach'):
        CI.send(7, 1, 'claude.exe', CI.plan_steps('hi'), runner=failing)


def test_child_mode_rechecks_identity_before_typing(monkeypatch, tmp_path):
    spec = tmp_path / 'x.console.json'
    spec.write_text(json.dumps({'pid': 9, 'created': 1, 'exe': 'claude.exe', 'steps': [{'type': 'enter'}]}))
    monkeypatch.setattr(CI, 'identity_problem', lambda *a: 'The session process is no longer running.')
    monkeypatch.setattr(CI, 'write_steps', lambda *a: pytest.fail('typed into a gone process'))
    assert CI.child_main(str(spec)) == 1 and not spec.exists()
    assert 'no longer running' in json.loads(Path(str(spec) + '.result').read_text())['error']


# --------------------------------------------------- Codex live detection
def test_codex_subcommand_ignores_option_values_and_prompts():
    assert LS.codex_subcommand(['codex.exe']) == ''
    assert LS.codex_subcommand(['codex.exe', '-m', 'exec', 'please exec this']) == ''
    assert LS.codex_subcommand(['codex.exe', '-c', 'a=b', 'resume', T1]) == 'resume'
    assert LS.codex_subcommand(['codex.exe', 'exec', '--json', 'hi']) == 'exec'
    assert LS.codex_subcommand(['codex.exe', 'app-server']) == 'app-server'


def test_open_codex_thread_is_the_newest_user_thread_logged_by_that_process():
    home = PROFILES['LAB'].home_dir
    now = time.time()
    make_state(home, [{'id': T3}, {'id': T1, 'thread_source': 'subagent'}])
    make_logs(home, [(now - 50, 'pid:27152:abc', T3), (now - 10, 'pid:27152:abc', T1),   # subagent is newer
                     (now - 5000, 'pid:999:old', T3),                                    # an exited process
                     (now - 20, 'pid:27152:abc', None)])
    live = LS.codex_live_sessions({'LAB': home}, procs=[proc(27152, now - 100)])
    assert list(live) == [('LAB', T3)] and live[('LAB', T3)]['pid'] == 27152
    # a reused pid that started after those log lines does not inherit the thread
    assert LS.codex_live_sessions({'LAB': home}, procs=[proc(27152, now - 1)]) == {}


def test_resume_argument_identifies_a_thread_before_it_logs(monkeypatch):
    home = PROFILES['SAMPLE'].home_dir
    make_state(home, [{'id': T1}])
    live = LS.codex_live_sessions({'SAMPLE': home}, procs=[proc(4940, time.time(), ('codex.exe', 'resume', T1, 'go'))])
    assert ('SAMPLE', T1) in live
    monkeypatch.setattr(LS, 'codex_processes', lambda *a: [proc(1, time.time()), proc(2, time.time())])
    monkeypatch.setattr(LS, 'codex_live_sessions', lambda profiles, procs=None, table=None: {('SAMPLE', T1): {'pid': 1}})
    assert LS.codex_live_state({'SAMPLE': home}) == {'sessions': {T1: 1}, 'unattributed': 1, 'error': ''}


# ----------------------------------------------------------- discovery
def claude_transcript(config, sid, cwd='C:\\proj', text='Please fix the login', mode='bypassPermissions', age=0):
    folder = Path(config) / 'projects' / 'C--proj'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'{sid}.jsonl'
    rows = [{'type': 'user', 'sessionId': sid, 'cwd': cwd, 'timestamp': '2026-12-07T10:00:00Z',
             'permissionMode': mode, 'message': {'role': 'user', 'content': text}},
            {'type': 'assistant', 'sessionId': sid, 'cwd': cwd, 'timestamp': '2026-12-07T10:01:00Z',
             'message': {'role': 'assistant', 'model': 'm', 'content': [{'type': 'text', 'text': 'Done.'}]}}]
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    if age:
        import os
        os.utime(path, (time.time() - age, time.time() - age))
    return path


def test_discover_lists_open_sessions_first_then_recent(monkeypatch, tmp_path):
    import os
    config = os.environ['CLAUDE_CONFIG_DIR']
    claude_transcript(config, C1)
    claude_transcript(config, '22222222-3333-4444-5555-666666666666', text='Old work', age=90 * 86400)
    sample = PROFILES['SAMPLE'].home_dir
    make_state(sample, [{'id': T1, 'name': 'Fix the parser', 'approval_mode': 'on-request',
                        'sandbox_policy': '{"type":"read-only"}'},
                       {'id': T2, 'title': 'Archived', 'archived': 1},
                       {'id': T3, 'title': 'Exec run', 'source': 'exec'}])
    monkeypatch.setattr(LS, 'claude_live_sessions', lambda *a, **k: {C1: {'pid': 5, 'status': 'idle', 'kind': 'interactive',
                                                                          'created': 1, 'exe': 'claude.exe',
                                                                          'host': 'Windows Terminal'}})
    monkeypatch.setattr(LS, 'codex_live_sessions', lambda *a, **k: {})
    online, recent, errors = Q.discover()
    assert [s.session_id for s in online] == [C1] and online[0].console and online[0].status == 'idle'
    assert [(s.account, s.session_id) for s in recent] == [('SAMPLE', T1)]       # archived/exec/old are hidden
    assert recent[0].cwd == 'C:\\proj' and recent[0].permission == 'read-only' and recent[0].title == 'Fix the parser'
    assert not errors
    details = Q.last_messages(online[0])
    assert details['user'] == 'Please fix the login' and details['assistant'] == 'Done.'
    assert online[0].permission == 'bypass'                       # the session last ran with full access


def test_codex_last_messages_skip_injected_context_and_track_work(tmp_path):
    path = tmp_path / 'rollout.jsonl'
    rows = [
        {'type': 'response_item', 'timestamp': 't1', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': '<environment_context>cwd</environment_context>'}]}},
        {'type': 'response_item', 'timestamp': 't2', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': 'Run the soak test'}]}},
        {'type': 'event_msg', 'payload': {'type': 'task_started'}},
        {'type': 'response_item', 'timestamp': 't3', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
            {'type': 'output_text', 'text': 'Starting now.'}]}},
        {'type': 'event_msg', 'payload': {'type': 'error', 'message': "You've hit your usage limit."}},
    ]
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    data = Q.codex_last_messages(str(path))
    assert data['user'] == 'Run the soak test' and data['assistant'] == 'Starting now.'
    assert 'usage limit' in data['error'] and data['working'] is False


def test_codex_queue_command_and_receipt(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda args: ['node', 'codex.js'] + args)

    class Done:
        returncode, stderr = 0, ''
        stdout = f'Queued message 00000005-1111-4000-8000-000000000005 for thread {T1}.\n'

    def runner(argv, **kw):
        calls.append((argv, kw))
        return Done()
    item = Q.codex_queue('SAMPLE', T1, '-dash first\nline two', '', runner=runner)
    argv, kw = calls[0]
    assert item == '00000005-1111-4000-8000-000000000005'
    assert argv[2:5] == ['queue', '--thread', T1] and argv[5] == '--message=-dash first\nline two'
    assert kw['env']['CODEX_HOME'] == PROFILES['SAMPLE'].home_dir and 'EXAMPLE_API_TOKEN' not in kw['env']

    class Fail:
        returncode, stdout, stderr = 1, '', 'error: thread not found\n'
    with pytest.raises(RuntimeError, match='thread not found'):
        Q.codex_queue('SAMPLE', T1, 'x', runner=lambda *a, **k: Fail())
    make_queue(PROFILES['SAMPLE'].home_dir, ['item-1'])
    assert Q.queue_item_pending('SAMPLE', 'item-1') is True and Q.queue_item_pending('SAMPLE', 'item-2') is False


# ------------------------------------------------------------- delivery
def test_open_codex_session_gets_the_message_through_codex_queue(service, monkeypatch):
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: {'pid': 5, 'created': 1, 'exe': 'codex.exe', 'console': True,
                                                      'host': 'Windows Terminal'})
    queued = []
    monkeypatch.setattr(Q, 'codex_queue', lambda account, sid, text, cwd='': queued.append((account, sid, text)) or 'item-9')
    monkeypatch.setattr(CI, 'send', lambda *a, **k: pytest.fail('a Codex message must use codex queue'))
    service.schedule_message(session(), 'Continue with step 2', {'mode': 'now'})
    job, _msg = dispatch_due(service)
    assert queued == [('SAMPLE', T1, 'Continue with step 2')]
    assert job.state == J.LAUNCHED and job.payload['receipt']['item'] == 'item-9' and 'waiting' in job.outcome
    pending = {'item-9': True}
    monkeypatch.setattr(Q, 'queue_item_pending', lambda account, item: pending[item])
    service._track_receipts()
    assert service.store.get(job.id).state == J.LAUNCHED
    pending['item-9'] = False
    service._receipts_at = 0
    service._track_receipts()
    assert service.store.get(job.id).state == J.COMPLETED and 'Picked up' in service.store.get(job.id).outcome


def test_open_claude_session_is_typed_into_exactly(service, monkeypatch):
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: {'pid': 5, 'created': 11, 'exe': 'claude.exe', 'console': True,
                                                      'host': 'Windows Terminal'})
    typed = []
    monkeypatch.setattr(CI, 'send', lambda pid, created, exe, steps: typed.append((pid, created, exe, steps)))
    service.schedule_message(session('claude', CLAUDE_KEY, C1), 'line 1\nline 2', {'mode': 'now'})
    job, _ = dispatch_due(service)
    assert typed == [(5, 11, 'claude.exe', CI.plan_steps('line 1\nline 2'))]
    assert job.state == J.COMPLETED and 'Typed your message' in job.outcome and service.spawned == []


def test_enter_only_presses_enter_and_never_resumes(service, monkeypatch):
    lookups = [{'pid': 5, 'created': 1, 'exe': 'codex.exe', 'console': True}, None]
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: lookups.pop(0))
    typed = []
    monkeypatch.setattr(CI, 'send', lambda pid, created, exe, steps: typed.append(steps))
    service.schedule_message(session(), '', {'mode': 'now'}, enter_only=True)
    job, _ = dispatch_due(service)
    assert typed == [[{'type': 'enter'}]] and job.state == J.COMPLETED and 'Pressed Enter' in job.outcome
    service.schedule_message(session(), '', {'mode': 'now'}, enter_only=True)
    job, _ = dispatch_due(service)
    assert job.state == J.BLOCKED and 'nothing to press Enter in' in job.outcome and service.spawned == []


def test_closed_session_is_resumed_with_the_message_or_held(service, monkeypatch, tmp_path):
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: None)
    monkeypatch.setattr(launch, 'preflight', lambda *a, **k: launch.Preflight())
    with pytest.raises(ValueError, match='confirmation'):
        service.schedule_message(session(cwd=str(tmp_path)), 'go', {'mode': 'now'}, permission='bypass')
    service.schedule_message(session(cwd=str(tmp_path)), 'Continue after the reset', {'mode': 'now'},
                             permission='bypass', confirmation='confirmed in test')
    job, _ = dispatch_due(service)
    spec = service.spawned[0]
    assert (spec.action, spec.session_id, spec.prompt, spec.permission, spec.cwd) == (
        'resume', T1, 'Continue after the reset', 'bypass', str(tmp_path))
    assert job.state == J.LAUNCHED and 'resumed it in a new terminal' in job.outcome
    service.schedule_message(session(cwd=str(tmp_path)), 'later', {'mode': 'now'}, if_closed='hold')
    job, _ = dispatch_due(service)
    assert job.state == J.BLOCKED and len(service.spawned) == 1
    assert service.approve(job.id) and service.store.get(job.id).state == J.SCHEDULED     # Approve = try again


def test_message_validation(service):
    with pytest.raises(ValueError, match='Type a message'):
        service.schedule_message(session(), '   ', {'mode': 'now'})
    with pytest.raises(ValueError, match='may not start with "-"'):
        service.schedule_message(session(), '-rf', {'mode': 'now'})
    with pytest.raises(ValueError, match='Unknown account'):
        service.schedule_message(session(account='NOPE'), 'x', {'mode': 'now'})
    job = service.schedule_message(session(), 'secret plan', {'mode': 'duration', 'minutes': 30})
    with sqlite3.connect(service.store.path) as db:
        stored = db.execute('SELECT payload FROM jobs WHERE id=?', (job.id,)).fetchone()[0]
    assert 'secret plan' not in stored                               # sealed with DPAPI at rest
    assert service.pending_messages('codex', 'SAMPLE', T1)[0].id == job.id
    assert service.summary()['message'][0].id == job.id


def test_reset_time_option_uses_the_account_reset(service):
    quota = ProfileQuotaData('SAMPLE', 'Sample', '#fff')
    quota.five_hour_reset_timestamp = time.time() + 3600
    quota.weekly_reset_timestamp = time.time() + 86400

    class Usage:
        latest = {'SAMPLE': quota}
    service.usage = Usage()
    due, mode, _ = service._due({'mode': 'reset', 'account': 'SAMPLE', 'window': 'five', 'offset': 2})
    assert mode == 'reset' and abs(due - (quota.five_hour_reset_timestamp + 120)) < 1
    due, _m, _ = service._due({'mode': 'reset', 'account': 'SAMPLE', 'window': 'week', 'offset': 0})
    assert abs(due - quota.weekly_reset_timestamp) < 1
    quota.five_hour_reset_timestamp = time.time() - 10
    with pytest.raises(ValueError, match='already passed'):
        service._due({'mode': 'reset', 'account': 'SAMPLE', 'window': 'five', 'offset': 0})
    with pytest.raises(ValueError, match='not been read'):
        service._due({'mode': 'reset', 'account': 'STUDIO', 'window': 'five', 'offset': 0})


# --------------------------------------------------- scheduler cost
def test_job_store_filters_in_sql_and_decrypts_each_payload_once(tmp_path, monkeypatch):
    store = J.JobStore(tmp_path / 'j.db')
    for i in range(30):
        store.add(J.KIND_POWER, time.time() + i, 'duration', {'n': i})
    calls = []
    real = dpapi.unprotect
    monkeypatch.setattr(dpapi, 'unprotect', lambda text: calls.append(1) or real(text))
    store._plain.clear()
    for _ in range(5):
        assert len(store.list({J.SCHEDULED}, {J.KIND_POWER})) == 30
    assert len(calls) == 30                                         # memoised after the first pass
    assert store.list(kinds={J.KIND_AGENT}) == [] and store.count({J.SCHEDULED}) == 30
    job = store.list()[0]
    job.payload['n'] = 'changed by a caller'
    assert store.get(job.id).payload['n'] != 'changed by a caller'  # callers get their own copy
    before = store.signature()
    store.transition(job.id, J.SCHEDULED, J.CANCELLED, outcome='x')
    assert store.signature() != before


def test_history_older_than_30_days_is_purged(tmp_path):
    store = J.JobStore(tmp_path / 'j.db')
    old = store.add(J.KIND_POWER, time.time(), 'duration', {})
    store.transition(old.id, J.SCHEDULED, J.COMPLETED, now=time.time() - 31 * 86400)
    recent = store.add(J.KIND_POWER, time.time(), 'duration', {})
    store.transition(recent.id, J.SCHEDULED, J.COMPLETED)
    waiting = store.add(J.KIND_AGENT, time.time(), 'duration', {})
    store.transition(waiting.id, J.SCHEDULED, J.MISSED, now=time.time() - 60 * 86400)   # needs review: kept
    assert store.purge_final() == 1
    assert {j.id for j in store.list()} == {recent.id, waiting.id}
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM events WHERE job_id=?', (old.id,)).fetchone()[0] == 0


# ------------------------------------------------------------ primer
LIST_2026_12 = [
    {'id': 'gpt-6.2-sol', 'default': True, 'efforts': ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
     'description': 'Fast, go-to model for coding and everyday work.'},
    {'id': 'gpt-6.2-astra', 'efforts': ['low', 'medium'], 'description': 'Our most capable model for complex coding.'},
    {'id': 'gpt-6.1-terra', 'efforts': ['low'], 'description': 'Efficient model that excels at visual understanding.'},
    {'id': 'gpt-6-luna', 'efforts': ['low', 'medium', 'high', 'xhigh', 'max'],
     'description': 'Fast and affordable model for easier tasks.'},
    {'id': 'gpt-5.6-luna', 'efforts': ['low'], 'description': 'Legacy fast model for simpler tasks.'},
    {'id': 'gpt-reserve', 'hidden': True, 'efforts': ['low'], 'description': 'Fast and affordable agentic coding model.'},
]


def test_fast_flagship_is_not_mistaken_for_the_light_model():
    assert primer.choose_codex_model(LIST_2026_12)['model'] == 'gpt-6-luna'      # 4.4 picked gpt-6.2-sol here


def test_owner_model_choice_is_used_and_falls_back_visibly():
    plan = primer.plan('SAMPLE', LIST_2026_12, {'model': 'gpt-6.2-sol', 'effort': 'medium'})
    assert (plan['model'], plan['effort']) == ('gpt-6.2-sol', 'medium')
    plan = primer.plan('SAMPLE', LIST_2026_12, {'model': 'gpt-6.2-sol', 'effort': 'nonsense'})
    assert plan['effort'] == 'low'
    plan = primer.plan('SAMPLE', LIST_2026_12, {'model': 'gone', 'effort': 'low'})
    assert plan['model'] == 'gpt-6-luna' and 'no longer offered' in plan['note']


def test_prime_all_codex_runs_each_account_once_with_its_choice(service, monkeypatch):
    choices = {'SAMPLE': {'model': 'gpt-6.2-sol', 'effort': 'low'}}
    first = service.prime_all_codex(choices)
    assert [a for a, job in first] == list(ACTIVE_CODEX_PROFILES) and all(job for _a, job in first)
    assert first[0][1].payload['choice'] == {'model': 'gpt-6.2-sol', 'effort': 'low'}
    assert 'choice' not in first[1][1].payload
    again = service.prime_all_codex(choices)
    assert all(job is None for _a, job in again)                     # already running: skipped
    ran = []
    monkeypatch.setattr(AS, 'primer_models', lambda account: LIST_2026_12)
    monkeypatch.setattr(AS.primer, 'run', lambda account, model, effort: ran.append((account, model, effort)) or {
        'ok': True, 'reply': 'OK', 'finished_at': time.time(), 'models_used': [model], 'effort_requested': effort})
    job = service.core.due_jobs()[0]
    service.dispatch_primer(job)
    assert ran == [('SAMPLE', 'gpt-6.2-sol', 'low')]
    service.core.set_paused(True)
    with pytest.raises(ValueError, match='paused'):
        service.prime_all_codex()


# ----------------------------------------------------------------- UI
@pytest.fixture
def window(qapp, monkeypatch):
    from core import usage_service
    from ui import main_window
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    monkeypatch.setattr(Q, 'discover', lambda *a, **k: ([], [], []))
    win = main_window.MainWindow()
    win.automation.tick_timer.stop()
    yield win
    win._force_exit = True
    win.quick_notes.shutdown()
    win.queue_window.close()
    win.session_widget.begin_shutdown()
    win.usage.begin_shutdown()
    win.automation.begin_shutdown()
    win.pill.close_pill()
    win.close()


def qs(provider='codex', account='SAMPLE', sid=T1, online=True, **kw):
    item = Q.QueueSession(provider, account, sid, kw.pop('title', 'Fix the parser'), kw.pop('cwd', 'C:\\proj'),
                          time.time() - 120, '', **kw)
    if online:
        Q.apply_live(item, {'pid': 5, 'created': 1, 'exe': f'{provider}.exe', 'host': 'Windows Terminal',
                            'console': True, 'status': 'idle', 'kind': 'interactive'})
    return item


def test_queue_panel_lists_online_then_recent_and_opens_the_dialog(window, qapp, monkeypatch):
    from ui import session_queue as UQ
    panel = window.queue_panel
    panel._loaded(([qs(), qs('claude', CLAUDE_KEY, C1, title='Claude work')],
                   [qs(sid=T2, online=False, title='Yesterday')], []))
    texts = []
    for i in range(panel.list.count()):
        widget = panel.list.itemWidget(panel.list.item(i))
        texts.append(widget.text() if hasattr(widget, 'text') else 'card:' + widget.session.title)
    assert texts == ['ONLINE ON THIS LAPTOP · 2', 'card:Fix the parser', 'card:Claude work',
                     'RECENT — NOT OPEN · 1', 'card:Yesterday']
    panel.search.setText('yesterday')
    assert sum(isinstance(panel.list.itemWidget(panel.list.item(i)), UQ.SessionCard)
               for i in range(panel.list.count())) == 1
    opened = []
    monkeypatch.setattr(UQ.ScheduleMessageDialog, 'exec', lambda self: opened.append(self.session) or 0)
    card = next(panel.list.itemWidget(panel.list.item(i)) for i in range(panel.list.count())
                if isinstance(panel.list.itemWidget(panel.list.item(i)), UQ.SessionCard))
    card.activated.emit(card.session)
    assert opened and opened[0].session_id == T2


def test_schedule_dialog_creates_the_job_and_explains_delivery(window, qapp, monkeypatch):
    from ui import session_queue as UQ
    monkeypatch.setattr(Q, 'last_messages', lambda s: {'user': 'Fix it', 'assistant': 'Fixed.', 'working': False})
    dialog = UQ.ScheduleMessageDialog(qs(permission='bypass'), window.automation, window.usage)
    dialog._details_loaded({'user': 'Fix it', 'assistant': 'Fixed.', 'working': False})
    assert dialog.you.text.text() == 'Fix it' and dialog.reply.text.text() == 'Fixed.'
    assert 'codex queue' in dialog.how.text() and dialog.enter_only.isEnabled()
    dialog.message.setPlainText('Next step please')
    dialog.when.after.setChecked(True)
    dialog.when.hours.setValue(3)
    dialog.when.minutes.setValue(30)
    assert dialog.schedule_button.text() == 'Schedule message'
    monkeypatch.setattr('ui.setup.ask', lambda *a: False)
    dialog._schedule()
    assert not dialog.job
    monkeypatch.setattr('ui.setup.ask', lambda *a: True)
    dialog._schedule()
    job = dialog.job
    assert job.kind == J.KIND_MESSAGE and job.payload['message'] == 'Next step please'
    assert abs(window.automation.remaining(job) - 3.5 * 3600) < 5
    assert job.payload['permission'] == 'bypass' and job.confirmation      # same as it last ran, recorded
    offline = UQ.ScheduleMessageDialog(qs(sid=T2, online=False), window.automation, window.usage)
    assert not offline.enter_only.isEnabled() and 'resumes it' in offline.how.text()
    assert offline.schedule_button.text() == 'Schedule message'      # "In 1 h" is the default
    offline.when.now.setChecked(True)
    assert offline.schedule_button.text() == 'Send now'
    for d in (dialog, offline):
        d.deleteLater()


def test_widget_queue_button_and_strip_show_the_next_message(window, qapp):
    pill = window.pill
    opened = []
    window.queue_window.open = lambda: opened.append('window')
    pill.queue_button.click()
    assert opened == ['window']                                    # AI Manager is in the tray
    window.automation.schedule_message(session(), 'later', {'mode': 'duration', 'minutes': 90})
    window._push_summary()
    assert 'Msg 1h 3' in pill._strip_text or 'Msg 1h 2' in pill._strip_text
    assert 'Next message' in window.tray_icon.toolTip()


def test_when_picker_hours_minutes_and_reset(qapp):
    from ui.when_picker import WhenPicker
    quota = ProfileQuotaData('SAMPLE', 'Sample', '#fff')
    quota.five_hour_reset_timestamp = time.time() + 1800

    from PyQt6.QtCore import QObject, pyqtSignal

    class FakeUsage(QObject):
        account_updated = pyqtSignal(str, object)
        latest = {'SAMPLE': quota}
    usage = FakeUsage()
    picker = WhenPicker(usage=usage, account='SAMPLE', vertical=True)
    picker.after.setChecked(True)
    picker.hours.setValue(2)
    picker.minutes.setValue(15)
    assert picker.value() == {'mode': 'duration', 'minutes': 135}
    picker.reset.setChecked(True)
    assert picker.value() == {'mode': 'reset', 'account': 'SAMPLE', 'window': 'five', 'offset': 3}   # 2+ min after
    assert abs(picker.fire_time() - (quota.five_hour_reset_timestamp + 180)) < 1
    picker.offset.setValue(0)
    assert picker.offset.value() == 2                        # never at the reset itself
    assert picker.preview.text().startswith('Fires ')


def test_agent_control_primer_model_choice_is_saved_and_prime_all_confirms_once(window, qapp, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from core.config import load_settings
    agents = window.agents
    agents._primer_models('SAMPLE', LIST_2026_12)
    row = agents._primer_rows['SAMPLE']
    assert row['model'].currentData() == 'gpt-6-luna' and row['effort'].currentData() == 'low'
    assert row['model'].findData('gpt-reserve') < 0                       # hidden models are not offered
    row['model'].setCurrentIndex(row['model'].findData('gpt-6.2-sol'))
    row['effort'].setCurrentIndex(row['effort'].findData('medium'))
    assert load_settings()['primer']['SAMPLE'] == {'model': 'gpt-6.2-sol', 'effort': 'medium'}
    asked = []
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    agents.prime_all_button.click()
    assert len(asked) == 1 and 'gpt-6.2-sol · medium' in asked[0]
    jobs = window.automation.store.list(kinds={J.KIND_PRIMER})
    assert len(jobs) == 3
    assert next(j for j in jobs if j.payload['account'] == 'SAMPLE').payload['choice']['model'] == 'gpt-6.2-sol'
