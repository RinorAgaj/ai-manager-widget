"""Scheduler semantics with an injected clock: no real waiting, no launches."""
import sqlite3
import time
from datetime import datetime

import pytest

from core import jobs as J


class Clock:
    def __init__(self, wall=1_800_000_000.0, mono=1000.0):
        self.w, self.m = wall, mono

    def wall(self):
        return self.w

    def mono(self):
        return self.m

    def advance(self, seconds, wall_jump=0.0):
        self.w += seconds + wall_jump
        self.m += seconds


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    store = J.JobStore(tmp_path / 'jobs.db')
    core = J.SchedulerCore(store, 'owner-a', clock.wall, clock.mono)
    return clock, store, core


def add(store, core, clock, kind=J.KIND_AGENT, delay=60, mode='duration', durable=True, payload=None):
    job = store.add(kind, clock.w + delay, mode, payload or {'spec': {'prompt': 'Continue'}},
                    duration_s=delay if mode == 'duration' else None, durable=durable, now=clock.w)
    core.register(job)
    return job


def test_fires_once_and_duplicate_ticks_do_not_redispatch(env):
    clock, store, core = env
    job = add(store, core, clock)
    assert core.due_jobs() == []
    clock.advance(61)
    first = core.due_jobs()
    assert [j.id for j in first] == [job.id] and store.get(job.id).state == J.DISPATCHING
    assert core.due_jobs() == []


def test_two_instances_claim_atomically(env, tmp_path):
    clock, store, core = env
    other = J.SchedulerCore(J.JobStore(tmp_path / 'jobs.db'), 'owner-b', clock.wall, clock.mono)
    job = add(store, core, clock, delay=0, mode='now')
    other.register(job)
    got = core.due_jobs() + other.due_jobs()
    assert [j.id for j in got] == [job.id]
    assert store.get(job.id).claimed_by in ('owner-a', 'owner-b')


def test_bounded_concurrency(env):
    clock, store, core = env
    a, b = add(store, core, clock, delay=0, mode='now'), add(store, core, clock, delay=0, mode='now')
    assert len(core.due_jobs()) == 1
    assert len(core.due_jobs()) == 0                     # one still dispatching
    running = next(j for j in (store.get(a.id), store.get(b.id)) if j.state == J.DISPATCHING)
    store.transition(running.id, J.DISPATCHING, J.SPAWNING)
    store.transition(running.id, J.SPAWNING, J.LAUNCHED)
    assert len(core.due_jobs()) == 1


def test_late_jobs_become_missed_instead_of_firing(env):
    clock, store, core = env
    agent = add(store, core, clock, delay=60)
    enter = add(store, core, clock, kind=J.KIND_MESSAGE, delay=60, durable=False)
    power = add(store, core, clock, kind=J.KIND_POWER, delay=60, durable=False)
    clock.advance(60 + 3600)                              # machine slept for an hour
    assert core.due_jobs() == []
    assert {store.get(j.id).state for j in (agent, enter, power)} == {J.MISSED}
    assert 'Approve' in store.get(agent.id).outcome


def test_restart_never_fires_backlog_and_expires_session_scoped_actions(tmp_path):
    clock = Clock()
    store = J.JobStore(tmp_path / 'jobs.db')
    core = J.SchedulerCore(store, 'a', clock.wall, clock.mono)
    agent = add(store, core, clock, delay=60)
    enter = add(store, core, clock, kind=J.KIND_MESSAGE, delay=60, durable=False)
    clock.advance(4 * 3600)
    restarted = J.SchedulerCore(J.JobStore(tmp_path / 'jobs.db'), 'b', clock.wall, clock.mono)
    restarted.recover_on_start()
    assert restarted.due_jobs() == []
    assert store.get(agent.id).state == J.MISSED and store.get(enter.id).state == J.EXPIRED


def test_crash_during_dispatch_becomes_uncertain_and_needs_approval(env, tmp_path):
    clock, store, core = env
    job = add(store, core, clock, delay=0, mode='now')
    core.due_jobs()
    store.transition(job.id, J.DISPATCHING, J.SPAWNING)
    recovered = J.SchedulerCore(J.JobStore(tmp_path / 'jobs.db'), 'b', clock.wall, clock.mono)
    recovered.recover_on_start()
    assert store.get(job.id).state == J.UNCERTAIN
    assert recovered.due_jobs() == []                     # never auto re-sent
    assert recovered.approve_missed(job.id)
    assert [j.id for j in recovered.due_jobs()] == [job.id]


def test_cancel_during_validation_wins_but_not_after_spawn(env):
    clock, store, core = env
    job = add(store, core, clock, delay=0, mode='now')
    core.due_jobs()
    assert core.cancel(job.id)
    assert not store.transition(job.id, J.DISPATCHING, J.SPAWNING)   # dispatcher must abort
    second = add(store, core, clock, delay=0, mode='now')
    core.due_jobs()
    store.transition(second.id, J.DISPATCHING, J.SPAWNING)
    assert not core.cancel(second.id) and store.get(second.id).state == J.SPAWNING


def test_pause_turns_due_jobs_into_missed(env):
    clock, store, core = env
    job = add(store, core, clock, delay=10)
    core.set_paused(True)
    clock.advance(11)
    assert core.due_jobs() == [] and store.get(job.id).state == J.MISSED
    core.set_paused(False)
    assert core.approve_missed(job.id) and len(core.due_jobs()) == 1


def test_duration_jobs_use_monotonic_time_across_wall_clock_jumps(env):
    clock, store, core = env
    job = add(store, core, clock, delay=600)
    clock.advance(10, wall_jump=+3600)                    # user moved the clock forward an hour
    assert core.due_jobs() == [] and store.get(job.id).state == J.SCHEDULED
    assert any('Wall clock changed' in n for n in core.clock_notes)
    clock.advance(591)
    assert [j.id for j in core.due_jobs()] == [job.id]


def test_exact_jobs_follow_the_wall_clock(env):
    clock, store, core = env
    job = add(store, core, clock, delay=600, mode='exact')
    clock.advance(10, wall_jump=600)
    assert [j.id for j in core.due_jobs()] == [job.id]


def test_next_exact_time_rolls_to_tomorrow_and_validates():
    now = time.mktime((2026, 9, 23, 10, 0, 0, 0, 0, -1))
    today = J.next_exact_time('10:30', now)
    assert today - now == 1800
    tomorrow = J.next_exact_time('09:00', now)
    assert datetime.fromtimestamp(tomorrow).day == 24 and datetime.fromtimestamp(tomorrow).hour == 9
    for bad in ('24:00', '9', 'aa:bb', '12:60'):
        with pytest.raises(ValueError):
            J.next_exact_time(bad, now)
    with pytest.raises(ValueError, match='past'):
        J.next_exact_time('09:00', now, '2026-09-22')


def test_dst_transitions_produce_real_local_times():
    # Europe/Belgrade: DST ends 2026-10-25 03:00 -> 02:00, starts 2027-03-28 02:00 -> 03:00.
    before = time.mktime((2026, 10, 24, 12, 0, 0, 0, 0, -1))
    if time.localtime(before).tm_gmtoff != 7200:
        pytest.skip('Machine is not on Central European time')
    fall = J.next_exact_time('09:00', before, '2026-10-25')
    assert datetime.fromtimestamp(fall).strftime('%Y-%m-%d %H:%M') == '2026-10-25 09:00'
    assert fall - before == 21 * 3600 + 3600          # 21 wall-clock hours, 22 real hours
    assert J.next_exact_time('09:00', before, '2026-10-26') - fall == 86400
    gap = J.next_exact_time('02:30', before, '2027-03-28')
    shown = J.format_local(gap)
    assert shown.startswith('Sun 2027-03-28') and ('02:30' in shown or '03:30' in shown or '01:30' in shown)


def test_prompts_are_sealed_at_rest(env, tmp_path):
    clock, store, core = env
    job = add(store, core, clock, payload={'spec': {'prompt': 'VERY-PRIVATE-PROMPT'}})
    assert store.get(job.id).payload['spec']['prompt'] == 'VERY-PRIVATE-PROMPT'
    raw = sqlite3.connect(tmp_path / 'jobs.db').execute('SELECT payload FROM jobs').fetchone()[0]
    assert 'VERY-PRIVATE-PROMPT' not in raw and raw.startswith(('dpapi:', 'b64:'))
    db_bytes = b''.join(p.read_bytes() for p in tmp_path.glob('jobs.db*'))
    assert b'VERY-PRIVATE-PROMPT' not in db_bytes


def test_history_records_every_transition(env):
    clock, store, core = env
    job = add(store, core, clock, delay=0, mode='now')
    core.due_jobs()
    core.cancel(job.id)
    events = store.get(job.id).events
    assert len(events) == 3 and 'dispatching' in events[1] and 'cancelled' in events[2]
