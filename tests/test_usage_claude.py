"""Claude allowance from status-line observations; bridge install/uninstall."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from core import claude_usage as cu, cli_resolver

SID1 = '11111111-1111-4111-8111-111111111111'
SID2 = '22222222-2222-4222-8222-222222222222'


def write_snap(d, sid, observed, five=None, week=None, transcript=None, **extra):
    record = {'v': 1, 'observed_at': observed, 'session_id': sid, 'transcript_path': transcript,
              'rate_limits': {k: v for k, v in (('five_hour', five), ('seven_day', week)) if v}}
    record.update(extra)
    (Path(d) / f'{sid}.json').write_text(json.dumps(record), encoding='utf-8')


def win(used, resets=None):
    return {'used_percentage': used, 'resets_at': resets or int(time.time()) + 3600}


def test_newest_evidence_wins_and_percentages_are_never_summed(tmp_path):
    now = int(time.time())
    write_snap(tmp_path, SID1, now - 100, win(30), win(50))
    write_snap(tmp_path, SID2, now - 10, win(35), win(52))
    snap = cu.latest_account_snapshot(tmp_path)
    assert snap['session_id'] == SID2
    q = cu.to_quota(snap)
    assert q.five_hour_used_percent == 35 and q.five_hour_remaining_percent == 65
    assert q.weekly_remaining_percent == 48 and q.provider == 'claude'


def test_idle_session_rerender_does_not_look_newer(tmp_path):
    now = int(time.time())
    old_transcript = tmp_path / 'old.jsonl'
    old_transcript.write_text('{}\n', encoding='utf-8')
    os.utime(old_transcript, (now - 5000, now - 5000))
    write_snap(tmp_path, SID1, now - 60, win(20))
    # SID2 re-rendered just now, but its last response was long ago.
    write_snap(tmp_path, SID2, now, win(90), transcript=str(old_transcript))
    assert cu.latest_account_snapshot(tmp_path)['session_id'] == SID1


@pytest.mark.parametrize('content', ['', '{', '{"v": 2}', 'null', '[]',
                                     '{"v":1,"session_id":"%s","observed_at":"x"}' % SID1,
                                     '{"v":1,"session_id":"other","observed_at":1}'])
def test_malformed_or_partial_records_are_ignored(tmp_path, content):
    (tmp_path / f'{SID1}.json').write_text(content, encoding='utf-8')
    (tmp_path / f'.{SID1}.123.tmp').write_text('{"v":1', encoding='utf-8')   # interrupted writer
    assert cu.latest_account_snapshot(tmp_path) is None


@pytest.mark.parametrize('bad', [{'used_percentage': 120, 'resets_at': 5}, {'used_percentage': -3, 'resets_at': 5},
                                 {'used_percentage': 'x', 'resets_at': 5}, {'used_percentage': 10}])
def test_invalid_windows_are_unknown_not_zero(tmp_path, bad):
    write_snap(tmp_path, SID1, int(time.time()), bad)
    assert cu.latest_account_snapshot(tmp_path) is None
    q = cu.to_quota(None)
    assert not q.has_primary_window and not q.primary_available() and 'No Claude' in q.status_message


def test_missing_weekly_window_stays_missing(tmp_path):
    write_snap(tmp_path, SID1, int(time.time()), win(10))
    q = cu.to_quota(cu.latest_account_snapshot(tmp_path))
    assert q.has_primary_window and not q.has_secondary_window


def test_account_change_invalidates_older_observations(tmp_path):
    now = int(time.time())
    write_snap(tmp_path, SID1, now - 100, win(80))
    assert cu.latest_account_snapshot(tmp_path, not_before=now - 50) is None
    record = cu.record_account({'ok': True, 'logged_in': True, 'fingerprint': 'a', 'plan': 'pro'}, tmp_path, now=1)
    assert record['changed_at'] == 0                     # first sight
    record = cu.record_account({'ok': True, 'logged_in': True, 'fingerprint': 'b', 'plan': 'max'}, tmp_path, now=99)
    assert record['changed_at'] == 99 and record['plan'] == 'max'
    same = cu.record_account({'ok': True, 'logged_in': True, 'fingerprint': 'b', 'plan': 'max'}, tmp_path, now=150)
    assert same['changed_at'] == 99


def test_stale_and_expired_windows_are_labelled(tmp_path):
    now = int(time.time())
    write_snap(tmp_path, SID1, now - 3 * 3600, win(40, resets=now - 60))
    q = cu.to_quota(cu.latest_account_snapshot(tmp_path), now=now)
    assert q.is_stale and not q.is_online
    assert q.window_expired('primary')
    assert 'Last observed' in q.freshness_text()


def test_session_extras_are_not_allowance(tmp_path):
    write_snap(tmp_path, SID1, int(time.time()), win(10), context_used_percentage=64, cost_usd=1.25)
    q = cu.to_quota(cu.latest_account_snapshot(tmp_path))
    assert q.context_used_percent == 64 and q.session_cost_estimate_usd == 1.25
    assert q.five_hour_used_percent == 10


def test_prune_bounds_the_cache(tmp_path):
    write_snap(tmp_path, SID1, 1, win(1))
    old = time.time() - 9 * 86400
    os.utime(tmp_path / f'{SID1}.json', (old, old))
    write_snap(tmp_path, SID2, int(time.time()), win(1))
    assert cu.prune_snapshots(tmp_path) == 1
    assert [p.name for p in tmp_path.glob('*.json')] == [f'{SID2}.json']


def test_scrub_removes_parent_claude_session_variables():
    env = cu.scrub_claude_session_env({'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'x', 'CLAUDE_CODE_MESSAGING_TOKEN': 't',
                                       'CLAUDE_PID': '1', 'CLAUDE_CODE_ENTRYPOINT': 'cli', 'CLAUDE_CONFIG_DIR': 'keep',
                                       'CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS': '1', 'PATH': 'p'})
    assert env == {'CLAUDE_CONFIG_DIR': 'keep', 'CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS': '1', 'PATH': 'p'}


def test_billing_route_overrides_are_named_not_printed(tmp_path):
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({'env': {'ANTHROPIC_API_KEY': 'sk-secret'}, 'apiKeyHelper': 'x'}), encoding='utf-8')
    warnings = cu.billing_route_warnings({'ANTHROPIC_BASE_URL': 'http://proxy'}, settings)
    assert len(warnings) == 3 and not any('sk-secret' in w or 'proxy' in w for w in warnings)


# ------------------------------------------------------------------ bridge
@pytest.fixture
def bridge_env(tmp_path):
    settings = tmp_path / 'claude' / 'settings.json'
    settings.parent.mkdir()
    original = {'statusLine': {'type': 'command', 'command': 'jq -rf ~/.claude/statusline.jq', 'padding': 1},
                'theme': 'dark', 'env': {'X': '1'}}
    settings.write_text(json.dumps(original), encoding='utf-8')
    return settings, tmp_path / 'helpers', tmp_path / 'backups', original


def test_install_composes_backs_up_and_uninstall_restores(bridge_env):
    settings, helpers, backups, original = bridge_env
    message = cu.install_bridge(settings, helpers, backups)
    data = json.loads(settings.read_text(encoding='utf-8'))
    assert data['statusLine']['command'].startswith('bash "') and data['statusLine']['padding'] == 1
    assert data['theme'] == 'dark' and data['env'] == {'X': '1'}
    assert (helpers / cu.ORIGINAL_NAME).read_text(encoding='utf-8') == 'jq -rf ~/.claude/statusline.jq'
    assert b'\r\n' not in (helpers / cu.BRIDGE_NAME).read_bytes()
    assert len(list(backups.glob('claude-settings-*.json'))) == 1 and 'Backup' in message
    assert cu.install_bridge(settings, helpers, backups).startswith('Bridge already installed')
    assert cu.bridge_status(settings, helpers)['installed']
    cu.uninstall_bridge(settings, helpers)
    assert json.loads(settings.read_text(encoding='utf-8')) == original


def test_uninstall_never_reverts_a_newer_user_setting(bridge_env):
    settings, helpers, backups, _ = bridge_env
    cu.install_bridge(settings, helpers, backups)
    data = json.loads(settings.read_text(encoding='utf-8'))
    data['statusLine'] = {'type': 'command', 'command': 'my-new-statusline'}
    settings.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError, match='changed after installation'):
        cu.uninstall_bridge(settings, helpers)
    assert json.loads(settings.read_text(encoding='utf-8'))['statusLine']['command'] == 'my-new-statusline'


def test_install_without_existing_status_line(tmp_path):
    settings = tmp_path / 'settings.json'
    settings.write_text('{}', encoding='utf-8')
    cu.install_bridge(settings, tmp_path / 'h', tmp_path / 'b')
    cu.uninstall_bridge(settings, tmp_path / 'h')
    assert json.loads(settings.read_text(encoding='utf-8')) == {}


@pytest.mark.skipif(not (cli_resolver.git_bash() and shutil.which('jq')), reason='Git Bash and jq required')
def test_real_bridge_script_records_and_preserves_output(tmp_path):
    """Native test: real Git Bash + jq, synthetic input, disposable folders."""
    helpers, usage = tmp_path / 'helpers', tmp_path / 'claude-usage'
    helpers.mkdir()
    usage.mkdir()
    shutil.copy(Path(__file__).resolve().parents[1] / 'helpers' / cu.BRIDGE_NAME, helpers / cu.BRIDGE_NAME)
    (helpers / cu.ORIGINAL_NAME).write_text("jq -r '.model.display_name + \" ok\"'", encoding='utf-8')
    payload = {'session_id': SID1, 'model': {'id': 'm', 'display_name': 'Opus'},
               'rate_limits': {'five_hour': {'used_percentage': 12.5, 'resets_at': int(time.time()) + 100}},
               'context_window': {'used_percentage': 9}, 'cost': {'total_cost_usd': 0.5}, 'extra_secret_field': 'x'}
    script = str(helpers / cu.BRIDGE_NAME).replace('\\', '/')
    out = subprocess.run([cli_resolver.git_bash(), script], input=json.dumps(payload), capture_output=True,
                         text=True, timeout=30)
    assert out.stdout.strip() == 'Opus ok'           # the user's status line output is unchanged
    snap = cu.latest_account_snapshot(usage)
    assert snap['windows']['five_hour']['used'] == 12.5
    record = json.loads((usage / f'{SID1}.json').read_text(encoding='utf-8'))
    assert 'extra_secret_field' not in json.dumps(record)   # bounded subset only
    assert not list(usage.glob('.*.tmp'))
    evil = dict(payload, session_id='../../evil')
    subprocess.run([cli_resolver.git_bash(), script], input=json.dumps(evil), capture_output=True, text=True, timeout=30)
    assert sorted(p.name for p in usage.iterdir()) == [f'{SID1}.json']
    assert not (tmp_path / 'evil.json').exists()
