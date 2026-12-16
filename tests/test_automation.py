"""AutomationService dispatch, lifecycle evidence, Keep Active, power."""
import json
import os
import re
import time
from pathlib import Path

import pytest

from core import automation_service as AS, jobs as J, launch, keep_active, power, cli_resolver
from tests.helpers import SID, transcript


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
        record = tmp_path / f'{job_id}.record.json'
        spawned.append((spec, job_id))
        return {'host_pid': 999999, 'record': str(record), 'spec': 'x', 'launched_at': time.time()}
    monkeypatch.setattr(AS.launch, 'spawn', fake_spawn)
    svc.spawned = spawned
    yield svc
    svc.begin_shutdown()


def claude_spec(tmp_path, **kw):
    return launch.LaunchSpec('claude', 'CLAUDE', cwd=str(tmp_path), prompt='Continue', **kw)


def test_full_access_requires_saved_confirmation(service, tmp_path):
    with pytest.raises(ValueError, match='confirmation'):
        service.schedule_agent(claude_spec(tmp_path, permission='bypass'), {'mode': 'now'})
    job = service.schedule_agent(claude_spec(tmp_path, permission='bypass'), {'mode': 'now'}, 'confirmed at x')
    assert job.confirmation == 'confirmed at x'
    with pytest.raises(ValueError, match='confirmation'):
        service.duplicate(job.id, {'mode': 'now'})             # never inherited
    assert service.needs_confirmation(job.id)
    assert service.duplicate(job.id, {'mode': 'now'}, 'again').confirmation == 'again'


def test_dispatch_launches_once_and_tracks_native_lifecycle(service, tmp_path):
    job = service.schedule_agent(claude_spec(tmp_path), {'mode': 'now'})
    due = service.core.due_jobs()
    assert service.dispatch_agent(due[0]).startswith('Launched')
    assert len(service.spawned) == 1 and service.store.get(job.id).state == J.LAUNCHED
    record = Path(service.store.get(job.id).record_path)
    record.write_text(json.dumps({'state': 'started', 'pid': 5}), encoding='utf-8')
    service._track_launches()
    assert service.store.get(job.id).state == J.RUNNING
    record.write_text(json.dumps({'state': 'exited', 'exit_code': 0}), encoding='utf-8')
    service._track_launches()
    final = service.store.get(job.id)
    assert final.state == J.EXITED and 'not a task-completion signal' in final.outcome
    assert service.core.due_jobs() == []


def test_live_claude_session_blocks_resume_at_fire_time(service, tmp_path, monkeypatch):
    projects = Path(os.environ['CLAUDE_CONFIG_DIR']) / 'projects' / 'p'
    projects.mkdir(parents=True)
    (projects / f'{SID}.jsonl').write_text('{}\n', encoding='utf-8')
    job = service.schedule_agent(claude_spec(tmp_path, action='resume', session_id=SID), {'mode': 'now'})
    monkeypatch.setattr(AS.live_sessions, 'claude_live_sessions', lambda *a, **k: {SID: {'pid': 1, 'status': 'busy'}})
    message = service.dispatch_agent(service.core.due_jobs()[0])
    assert message.startswith('Blocked') and service.spawned == []
    assert service.store.get(job.id).state == J.BLOCKED


def test_resumes_the_chosen_id_not_the_latest(service, tmp_path, homes):
    transcript(homes[0])
    transcript(homes[0], sid='99999999-9999-4999-8999-999999999999')
    spec = launch.LaunchSpec('codex', 'SAMPLE', 'resume', SID, str(tmp_path), prompt='Continue')
    service.schedule_agent(spec, {'mode': 'now'})
    service.dispatch_agent(service.core.due_jobs()[0])
    launched = service.spawned[0][0]
    assert launched.session_id == SID and launched.profile_key == 'SAMPLE'
    assert launch.build_argv(launched)[-2:] == [SID, 'Continue']


def test_uncertain_codex_state_blocks_unless_allowed(service, tmp_path, homes, monkeypatch):
    transcript(homes[0])
    monkeypatch.setattr(AS.live_sessions, 'codex_live_state', lambda *a, **k: {'sessions': {}, 'unattributed': 1})
    spec = launch.LaunchSpec('codex', 'SAMPLE', 'resume', SID, str(tmp_path), prompt='Continue')
    blocked = service.schedule_agent(spec, {'mode': 'now'})
    service.dispatch_agent(service.core.due_jobs()[0])
    assert service.store.get(blocked.id).state == J.BLOCKED and service.spawned == []
    allowed = service.schedule_agent(spec, {'mode': 'now'}, allow_uncertain=True)
    service.dispatch_agent(service.core.due_jobs()[0])
    assert service.store.get(allowed.id).state == J.LAUNCHED


def test_second_agent_into_same_folder_is_blocked_by_default(service, tmp_path):
    service.schedule_agent(claude_spec(tmp_path), {'mode': 'now'})
    service.dispatch_agent(service.core.due_jobs()[0])
    second = service.schedule_agent(claude_spec(tmp_path), {'mode': 'now'})
    assert service.dispatch_agent(service.core.due_jobs()[0]).startswith('Blocked')
    assert service.store.get(second.id).state == J.BLOCKED
    third = service.schedule_agent(claude_spec(tmp_path), {'mode': 'now'}, allow_shared_folder=True)
    service.dispatch_agent(service.core.due_jobs()[0])
    assert service.store.get(third.id).state == J.LAUNCHED


def test_power_action_has_final_warning_and_cancel_prevents_it(service, monkeypatch):
    executed = []
    monkeypatch.setattr(AS.power, 'execute_power', lambda action: executed.append(action) or 'ok')
    warnings = []
    service.power_warning.connect(lambda *a: warnings.append(a))
    job = service.schedule_power('Shut down', {'mode': 'now'})
    service.tick()
    assert warnings and executed == []
    service.cancel(job.id)
    service._power_pending[job.id] = 0            # deadline passes after cancel
    service._check_power_deadlines()
    assert executed == [] and service.store.get(job.id).state == J.CANCELLED
    other = service.schedule_power('Lock', {'mode': 'now'})
    service.tick()
    service._power_pending[other.id] = 0
    service._check_power_deadlines()
    assert executed == ['Lock']


def test_exit_summary_explains_consequences(service, tmp_path):
    service.schedule_agent(claude_spec(tmp_path), {'mode': 'duration', 'minutes': 30})
    service.schedule_power('Restart', {'mode': 'duration', 'minutes': 30})
    text = service.active_summary_for_exit()
    assert 'stays saved' in text and 'will be discarded' in text
    service.begin_shutdown()
    assert {j.state for j in service.store.list(kinds={J.KIND_POWER})} == {J.EXPIRED}
    assert {j.state for j in service.store.list(kinds={J.KIND_AGENT})} == {J.SCHEDULED}


# ------------------------------------------------------------- Keep Active
ORIGINAL_JIGGLE = """
        MouseGetPos(&originalX, &originalY)
        movementDirection := keepState.direction
        virtualLeft := SysGet(76)
        virtualRight := virtualLeft + SysGet(78) - 1
        targetX := originalX + (KEEP_AWAKE_MOVE_PX * movementDirection)

        if targetX < virtualLeft || targetX > virtualRight {
            movementDirection := -movementDirection
            targetX := originalX + (KEEP_AWAKE_MOVE_PX * movementDirection)
        }

        MouseMove(targetX, originalY, 0)
        Sleep(50)
        MouseMove(originalX, originalY, 0)
        keepState.direction := -movementDirection
"""


def _norm(text):
    return [line.strip() for line in text.strip().splitlines() if line.strip()]


def _helper():
    return (Path(__file__).resolve().parents[1] / 'helpers' / keep_active.HELPER_NAME).read_text(encoding='utf-8')


def test_keep_active_mechanics_are_verbatim_from_the_dashboard():
    helper = _helper()
    assert 'KEEP_AWAKE_INTERVAL_MS := 120000' in helper and 'KEEP_AWAKE_MOVE_PX := 1' in helper
    body = _norm(ORIGINAL_JIGGLE)
    lines = _norm(helper)
    start = lines.index(body[0])
    assert lines[start:start + len(body)] == body
    assert 'SetTimer(KeepAwakeJiggle, KEEP_AWAKE_INTERVAL_MS)' in helper
    assert 'keepState.remainingMs := Max(0, keepState.deadlineTick - NowTick())' in helper   # pause keeps time


@pytest.mark.parametrize('value,ok', [('120', True), ('1', True), ('0', False), ('-5', False), ('1.5', False),
                                      ('abc', False), ('5000001', False), (' 30 ', True)])
def test_keep_active_minutes_validation_matches_dashboard(value, ok):
    if ok:
        assert keep_active.validate_minutes(value) == int(value)
    else:
        with pytest.raises(ValueError):
            keep_active.validate_minutes(value)


def test_keep_active_ignores_foreign_status_and_windows(tmp_path):
    controller = keep_active.KeepActiveController(tmp_path)
    controller.status_path.write_text(json.dumps({'pid': 12345, 'hwnd': 1, 'phase': 'Active'}), encoding='utf-8')
    assert controller.status() == {}               # not our helper process
    with pytest.raises(RuntimeError):
        controller.send('start unlimited')


# ------------------------------------------------------------------- power
def test_shutdown_and_restart_are_never_forced():
    for action in ('Shut down', 'Restart'):
        command = power.power_command(action)
        assert '/f' not in [c.lower() for c in command] and command[-2:] == ['/t', '0']
    with pytest.raises(ValueError):
        power.power_command('Hibernate now')


def test_terminal_title_cannot_become_code(tmp_path):
    calls = []
    power.open_terminal(str(tmp_path), "x'; Remove-Item C:\\ -Recurse; '", popen=lambda a, **k: calls.append(a))
    command = calls[0][-1]
    assert re.fullmatch(r"try \{ \$Host\.UI\.RawUI\.WindowTitle = '(?:[^']|'')*' \} catch \{ \}", command)
