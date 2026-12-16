"""Launch specs: exact argv, Windows argument round trip, environment, preflight."""
import ctypes
import json
import os
import subprocess
from pathlib import Path

import pytest

from core import launch, cli_resolver
from core.config import PROFILES
from tests.helpers import SID, transcript

TRICKY = ['Continue', 'say "hi" — it\'s ok', 'line1\nline2\r\n\tend', 'emoji 😀 çë ñ 中文',
          'a & b | c > d < e ^ f % g %PATH% !x!', '$env:PATH `tick` $(calc) ; rm -rf /',
          'trailing backslash \\', 'C:\\path with space\\ "quoted\\"" \\\\"', '   leading spaces kept']


def parse_windows(cmdline):
    """Real Windows parser (CommandLineToArgvW) used by node and claude.exe."""
    argc = ctypes.c_int()
    fn = ctypes.windll.shell32.CommandLineToArgvW
    fn.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = fn('exe ' + cmdline, ctypes.byref(argc))
    try:
        return [argv[i] for i in range(1, argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


@pytest.mark.parametrize('prompt', TRICKY)
def test_prompt_is_one_literal_argument_through_windows_parsing(prompt):
    spec = launch.LaunchSpec('claude', 'CLAUDE', 'resume', SID, 'C:/x', permission='bypass', prompt=prompt)
    argv = launch.build_argv(spec, resolve=False)
    assert argv[-1] == prompt
    if os.name == 'nt':
        assert parse_windows(subprocess.list2cmdline(argv[1:])) == argv[1:]


def test_claude_argv_forms():
    b = lambda **k: launch.build_argv(launch.LaunchSpec('claude', 'CLAUDE', **k), resolve=False)
    assert b(action='new', cwd='C:/x', prompt='go') == ['claude', 'go']
    assert b(action='resume', session_id=SID.upper(), cwd='C:/x', model='opus', effort='xhigh',
             permission='acceptEdits', prompt='Continue') == \
        ['claude', '--resume', SID, '--model', 'opus', '--effort', 'xhigh', '--permission-mode', 'acceptEdits', 'Continue']
    assert b(action='fork', session_id=SID, cwd='C:/x') == ['claude', '--resume', SID, '--fork-session']
    assert '--dangerously-skip-permissions' in b(action='new', cwd='C:/x', permission='bypass')


def test_codex_argv_forms_and_placement():
    b = lambda **k: launch.build_argv(launch.LaunchSpec('codex', 'STUDIO', **k), resolve=False)
    assert b(action='resume', session_id=SID, cwd='C:/x', model='gpt-6-sol', effort='xhigh', permission='bypass',
             prompt='Continue') == ['codex', 'resume', '-m', 'gpt-6-sol', '-c', 'model_reasoning_effort="xhigh"',
                                    '--dangerously-bypass-approvals-and-sandbox', SID, 'Continue']
    assert b(action='new', cwd='C:/x', permission='workspace-write', prompt='p') == \
        ['codex', '-s', 'workspace-write', '-a', 'on-request', 'p']
    assert b(action='fork', session_id=SID, cwd='C:/x') == ['codex', 'fork', SID]


@pytest.mark.parametrize('kwargs,match', [
    ({'prompt': '-rf /'}, 'may not start'), ({'prompt': '  --help'}, 'may not start'),
    ({'action': 'resume', 'session_id': 'latest'}, 'badly formed|UUID|hexadecimal'),
    ({'action': 'resume', 'session_id': SID + '; calc'}, 'badly formed|UUID|hexadecimal'),
    ({'action': 'copy'}, 'Unsupported launch action'), ({'model': 'gpt 5'}, 'Invalid Codex model'),
    ({'model': '--danger'}, 'Invalid Codex model'), ({'effort': 'x;y'}, 'Invalid Codex effort'),
    ({'permission': 'root'}, 'Unsupported Codex permission'), ({'prompt': 'x' * 25000}, 'longer than')])
def test_invalid_codex_specs_rejected(kwargs, match):
    spec = launch.LaunchSpec('codex', 'SAMPLE', cwd='C:/x', **{'action': 'new', **kwargs})
    with pytest.raises(ValueError, match=match):
        launch.build_argv(spec, resolve=False)


def test_claude_haiku_has_no_effort_and_unknown_model_rejected():
    with pytest.raises(ValueError):
        launch.build_argv(launch.LaunchSpec('claude', 'CLAUDE', model='haiku', effort='high', cwd='C:/x'), resolve=False)
    with pytest.raises(ValueError):
        launch.build_argv(launch.LaunchSpec('claude', 'CLAUDE', model='opus-5.5-custom', cwd='C:/x'), resolve=False)


def test_child_environment_per_provider():
    base = {'CODEX_HOME': 'C:/wrong', 'EXAMPLE_API_TOKEN': 't', 'EXAMPLE_ORGANIZATION': 'o', 'CLAUDECODE': '1',
            'CLAUDE_CODE_SESSION_ID': 's', 'PATH': 'p'}
    codex = launch.child_env(launch.LaunchSpec('codex', 'LAB', cwd='C:/x'), base)
    codex = {k: v for k, v in codex.items() if not k.startswith('CODEX_MANAGED_')}   # codex.js variables
    assert codex == {'CODEX_HOME': PROFILES['LAB'].home_dir, 'PATH': 'p'}
    claude = launch.child_env(launch.LaunchSpec('claude', 'CLAUDE', cwd='C:/x'), base)
    assert claude == {'CLAUDE_CONFIG_DIR': os.environ['CLAUDE_CONFIG_DIR'], 'PATH': 'p'}


def test_preflight_blocks_second_writer_on_live_claude_session(tmp_path, monkeypatch):
    projects = Path(os.environ['CLAUDE_CONFIG_DIR']) / 'projects' / 'p'
    projects.mkdir(parents=True)
    (projects / f'{SID}.jsonl').write_text('{}\n', encoding='utf-8')
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['claude.exe'] + args)
    spec = launch.LaunchSpec('claude', 'CLAUDE', 'resume', SID, str(tmp_path), prompt='Continue')
    live = {SID: {'pid': 42, 'status': 'busy'}}
    result = launch.preflight(spec, live_claude=live)
    assert not result.ok and 'open right now' in result.errors[0]
    fork = launch.LaunchSpec('claude', 'CLAUDE', 'fork', SID, str(tmp_path))
    assert launch.preflight(fork, live_claude=live).ok          # a native fork is a new writer id
    assert launch.preflight(spec, live_claude={}).ok


def test_preflight_codex_session_checks(tmp_path, homes, monkeypatch):
    transcript(homes[0])
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda args: ['node', 'codex.js'] + args)
    spec = launch.LaunchSpec('codex', 'SAMPLE', 'resume', SID, str(tmp_path), prompt='Continue')
    assert launch.preflight(spec, codex_live={'sessions': {}, 'unattributed': 0}).ok
    assert 'running now' in launch.preflight(spec, codex_live={'sessions': {SID: 9}}).errors[0]
    uncertain = launch.preflight(spec, codex_live={'sessions': {}, 'unattributed': 2})
    assert uncertain.ok and uncertain.uncertain
    assert launch.preflight(spec, codex_live={'error': 'x'}).uncertain
    other = launch.LaunchSpec('codex', 'STUDIO', 'resume', SID, str(tmp_path))
    assert 'was not found' in launch.preflight(other, codex_live={}).errors[0]   # exact profile, exact id
    missing_dir = launch.LaunchSpec('codex', 'SAMPLE', 'new', '', str(tmp_path / 'nope'), prompt='x')
    assert 'does not exist' in launch.preflight(missing_dir).errors[0]


def test_preflight_claude_account_and_billing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['claude.exe'] + args)
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    spec = launch.LaunchSpec('claude', 'CLAUDE', 'new', '', str(tmp_path), prompt='hello', permission='bypass')
    signed_out = launch.preflight(spec, claude_status={'ok': True, 'logged_in': False})
    assert not signed_out.ok and 'signed out' in signed_out.errors[0]
    result = launch.preflight(spec, claude_status={'ok': True, 'logged_in': True, 'auth_method': 'claude.ai'})
    assert result.ok
    text = result.summary()
    assert 'ANTHROPIC_API_KEY' in text and 'sk-test' not in text and 'Full access' in text


def test_preflight_warns_on_recent_writer_in_same_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['claude.exe'] + args)
    spec = launch.LaunchSpec('claude', 'CLAUDE', 'new', '', str(tmp_path), prompt='x')
    key = os.path.normcase(os.path.abspath(str(tmp_path)))
    assert any('Another agent' in w for w in launch.preflight(spec, recent_writers={key: ['job A']}).warnings)


def test_spawn_writes_private_short_lived_spec_with_exact_arguments(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['C:/fake/claude.exe'] + args)
    monkeypatch.setattr(cli_resolver, 'windows_powershell', lambda: 'powershell.exe')
    calls = []

    class Proc:
        pid = 4321
    spec = launch.LaunchSpec('claude', 'CLAUDE', 'new', '', str(tmp_path), prompt=TRICKY[1])
    info = launch.spawn(spec, 'job1', popen=lambda *a, **k: calls.append((a, k)) or Proc())
    written = json.loads(Path(info['spec']).read_text(encoding='utf-8'))
    assert written['exe'] == 'C:/fake/claude.exe'
    assert parse_windows(written['arguments']) == [TRICKY[1]]
    (argv,), kwargs = calls[0]
    assert argv[:2] == ['powershell.exe', '-NoLogo'] and '-NoExit' in argv and TRICKY[1] not in ' '.join(argv)
    assert kwargs['creationflags'] == 0x10 and 'CLAUDECODE' not in kwargs['env']
    launch.cleanup_launch_dir(max_age=-1)
    assert not Path(info['spec']).exists()           # unread prompt specs are removed quickly


def test_preview_hides_prompt():
    spec = launch.LaunchSpec('codex', 'STUDIO', 'resume', SID, 'C:/x', prompt='secret plan')
    text = launch.preview(spec)
    assert 'secret plan' not in text and '<prompt>' in text and 'CODEX_HOME=' in text
