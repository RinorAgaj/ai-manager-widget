"""Codex allowance via the app-server: conversion, isolation, backoff, gating."""
import threading
import time

import pytest

from core import codex_usage
from core.config import PROFILES
from core.quota_tracker import ProfileQuotaData
from core.usage_service import CodexPollState, CodexPollWorker, TransferHold, metadata_gate

RealSession = codex_usage.AppServerSession   # captured before the test guard replaces it


def result(primary=25, secondary=40, account='acct-1', credits=2, allowed=True, minutes=(300, 10080)):
    now = int(time.time())
    return {'accountId': account, 'ordinaryUsageAllowed': allowed,
            'rateLimitResetCredits': {'availableCount': credits},
            'rateLimits': {'planType': 'team',
                           'primary': {'usedPercent': primary, 'windowDurationMins': minutes[0], 'resetsAt': now + 1000},
                           'secondary': None if secondary is None else
                           {'usedPercent': secondary, 'windowDurationMins': minutes[1], 'resetsAt': now + 90000}}}


def quota(key='SAMPLE'):
    return ProfileQuotaData(profile_key=key, display_name=key, color='#fff')


def test_used_to_remaining_and_provider_windows():
    q = quota()
    codex_usage.apply_rate_limits(q, result(primary=25, secondary=40))
    assert q.five_hour_remaining_percent == 75 and q.weekly_remaining_percent == 60
    assert q.primary_label() == '5h' and q.secondary_label() == 'Weekly'
    assert q.banked_resets == 2 and q.source == 'app-server' and q.is_online
    assert 900 < q.get_five_hour_reset_seconds() <= 1000


def test_window_labels_follow_provider_durations():
    q = quota()
    codex_usage.apply_rate_limits(q, result(minutes=(60, 1440)))
    assert (q.primary_label(), q.secondary_label()) == ('1h', '1d')


def test_missing_secondary_is_unknown_not_full():
    q = quota()
    codex_usage.apply_rate_limits(q, result(secondary=None))
    assert not q.has_secondary_window and q.weekly_reset_timestamp is None


@pytest.mark.parametrize('bad', [{'rateLimits': {}}, {'rateLimits': {'primary': {'usedPercent': 140}}},
                                 {'rateLimits': {'primary': {'usedPercent': -1}}}])
def test_invalid_payloads_are_rejected(bad):
    with pytest.raises(ValueError):
        codex_usage.apply_rate_limits(quota(), bad)


def test_limit_reached_is_reported_display_only():
    q = quota()
    codex_usage.apply_rate_limits(q, result(allowed=False))
    assert q.ordinary_usage_allowed is False and 'limit reached' in q.status_message


def test_reset_credit_consumption_can_never_be_requested():
    assert 'account/rateLimitResetCredit/consume' not in codex_usage.READ_METHODS
    assert not any(m.startswith(('thread/', 'turn/')) for m in codex_usage.READ_METHODS)
    session = RealSession.__new__(RealSession)
    session._next_id = 1
    for method in ('account/rateLimitResetCredit/consume', 'turn/start', 'thread/start', 'account/logout'):
        with pytest.raises(codex_usage.AppServerError, match='not permitted'):
            session.request(method)


def test_child_environment_is_profile_isolated():
    env = codex_usage.child_environment('C:/homes/.codex-studio', {'CODEX_HOME': 'C:/other', 'EXAMPLE_API_TOKEN': 's',
                                                                     'EXAMPLE_ORGANIZATION': 'o', 'PATH': '1'})
    managed = {k: env.pop(k) for k in list(env) if k.startswith('CODEX_MANAGED_')}   # what codex.js would add
    assert env == {'CODEX_HOME': 'C:/homes/.codex-studio', 'PATH': '1'}
    assert not managed or managed.get('CODEX_MANAGED_BY_NPM') == '1'


class FakeServer:
    calls = []

    def __init__(self, home, *a, **k):
        self.home = home

    def __enter__(self):
        return self

    def __exit__(self, *e):
        pass

    def request(self, method, params=None):
        FakeServer.calls.append((self.home, method))
        if method == 'account/read':
            return {'account': {'type': 'chatgpt', 'planType': 'team'}}
        return result(account='acct-' + self.home[-6:])


def test_read_profile_uses_only_read_methods_with_that_profiles_home():
    FakeServer.calls = []
    for key in ('SAMPLE', 'STUDIO', 'LAB'):
        codex_usage.read_profile(key, session_factory=FakeServer)
    homes = {home for home, _ in FakeServer.calls}
    assert homes == {PROFILES[k].home_dir for k in ('SAMPLE', 'STUDIO', 'LAB')}
    assert {m for _, m in FakeServer.calls} <= codex_usage.READ_METHODS


def test_signed_out_profile_is_an_error_not_zero_usage():
    class SignedOut(FakeServer):
        def request(self, method, params=None):
            return {'account': None}
    with pytest.raises(codex_usage.AppServerError, match='signed out'):
        codex_usage.read_profile('SAMPLE', session_factory=SignedOut)


def test_poll_state_keeps_profiles_distinct_and_stale_on_failure():
    state = CodexPollState()
    good = lambda key: {'account': {}, 'rate_limits': result(primary={'SAMPLE': 10, 'STUDIO': 90}[key], account=key)}
    a, b = state.poll('SAMPLE', good, now=1000), state.poll('STUDIO', good, now=1000)
    assert (a.five_hour_used_percent, b.five_hour_used_percent) == (10, 90)
    def fail(key):
        raise codex_usage.AppServerError('Timed out waiting for account/rateLimits/read')
    stale = state.poll('SAMPLE', fail, now=1100)
    assert stale.is_stale and not stale.is_online and stale.five_hour_used_percent == 10
    assert state.poll('STUDIO', good, now=1100).five_hour_used_percent == 90


def test_backoff_is_bounded_and_makes_no_calls():
    state = CodexPollState()
    calls = []
    def fail(key):
        calls.append(key)
        raise codex_usage.AppServerError('boom')
    state.poll('SAMPLE', fail, now=0)
    state.poll('SAMPLE', fail, now=30)            # inside backoff -> no call
    assert calls == ['SAMPLE']
    delays = []
    t = 0
    for _ in range(8):
        t = state.backoff_until['SAMPLE'] + 1
        state.poll('SAMPLE', fail, now=t)
        delays.append(state.backoff_until['SAMPLE'] - t)
    assert max(delays) == 1800 and delays == sorted(delays)


def test_account_change_drops_cached_values():
    state = CodexPollState()
    state.poll('SAMPLE', lambda k: {'rate_limits': result(primary=70, account='old')}, now=0)
    new = state.poll('SAMPLE', lambda k: {'rate_limits': result(primary=5, account='new')}, now=10)
    assert new.account_id == 'new' and state.last_known['SAMPLE'].five_hour_used_percent == 5
    state.backoff_until['SAMPLE'] = 0
    def fail(key):
        raise codex_usage.AppServerError('x')
    stale = state.poll('SAMPLE', fail, now=20)
    assert stale.five_hour_used_percent == 5     # never the old account's 70


def test_poll_never_overlaps_a_gated_transfer(qapp):
    state = CodexPollState()
    polled = []
    state.poll = lambda key: polled.append(key) or quota(key)
    worker = CodexPollWorker(state, ['SAMPLE', 'STUDIO'])
    with TransferHold():
        worker.run()                             # gate held -> the poll skips entirely
    assert polled == []
    worker.run()
    assert polled == ['SAMPLE', 'STUDIO']


def test_transfer_waits_for_an_in_flight_poll():
    order = []
    metadata_gate.acquire()
    def finish_poll():
        time.sleep(0.2)
        order.append('poll-done')
        metadata_gate.release()
    threading.Thread(target=finish_poll).start()
    with TransferHold(timeout=5):
        order.append('transfer')
    assert order == ['poll-done', 'transfer']
