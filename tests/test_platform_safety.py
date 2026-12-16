import ctypes
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from core.config import PROFILES
from core import launch, session_safety
from core.session_safety import assert_idle as production_idle
from ui import windows_desktop_host as desktop
from tests.helpers import SID


def _fake_cli(monkeypatch):
    from core import cli_resolver
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda args: ['node.exe', 'codex.js'] + list(args))
    monkeypatch.setattr(cli_resolver, 'windows_powershell', lambda: 'powershell.exe')


# 4.1: the legacy core.terminal_launcher was retired (archived); the same
# guarantees are asserted against its replacement, core.launch.
def test_launcher_child_home_and_parent_environment(monkeypatch, homes):
    _fake_cli(monkeypatch)
    monkeypatch.setenv('CODEX_HOME', str(homes[0]))
    monkeypatch.setenv('EXAMPLE_API_TOKEN', 'synthetic-sentinel')
    monkeypatch.setenv('EXAMPLE_ORGANIZATION', 'synthetic-sentinel')
    calls = []

    class Proc:
        pid = 1
    spec = launch.LaunchSpec('codex', 'CODEX', 'resume', SID, str(homes[0]))
    launch.spawn(spec, popen=lambda *a, **k: calls.append((a, k)) or Proc())
    options = calls[0][1]
    assert options['env']['CODEX_HOME'] == PROFILES['CODEX'].home_dir
    assert 'EXAMPLE_API_TOKEN' not in options['env'] and 'EXAMPLE_ORGANIZATION' not in options['env']
    assert os.environ['CODEX_HOME'] == str(homes[0])
    assert os.environ['EXAMPLE_API_TOKEN'] == 'synthetic-sentinel'
    assert '-NoProfile' in calls[0][0][0]


@pytest.mark.parametrize('sid', [SID + '; Write-Host bad', "x'", '', '../escape'])
def test_launcher_rejects_injected_ids(sid):
    with pytest.raises(ValueError):
        launch.build_argv(launch.LaunchSpec('codex', 'CODEX', 'resume', sid, 'C:/x'), resolve=False)


def test_launcher_rejects_action_and_missing_home(monkeypatch, homes):
    _fake_cli(monkeypatch)
    with pytest.raises(ValueError, match='Unsupported'):
        launch.build_argv(launch.LaunchSpec('codex', 'CODEX', 'anything', SID, 'C:/x'), resolve=False)
    import dataclasses
    PROFILES['SAMPLE'] = dataclasses.replace(PROFILES['SAMPLE'], home_dir=str(Path(homes[0]) / 'missing-home'))
    result = launch.preflight(launch.LaunchSpec('codex', 'SAMPLE', 'resume', SID, str(homes[0])))
    assert not result.ok and 'missing' in result.errors[0]


def test_launcher_quote_and_fork(monkeypatch, homes):
    _fake_cli(monkeypatch)
    folder = homes[0] / "owner's project"
    folder.mkdir()
    calls = []

    class Proc:
        pid = 1
    spec = launch.LaunchSpec('codex', 'SAMPLE', 'fork', SID, str(folder))
    info = launch.spawn(spec, popen=lambda *a, **k: calls.append((a, k)) or Proc())
    import json as _json
    written = _json.loads(Path(info['spec']).read_text(encoding='utf-8'))
    assert written['cwd'] == str(folder.resolve()) and calls[0][1]['cwd'] == str(folder.resolve())
    assert written['arguments'].endswith('fork ' + SID)


def test_no_auth_version_smoke_equivalent(homes):
    # An isolated CLI stand-in exercises a noninteractive PowerShell argv path.
    script = homes[0] / 'fixture-version.ps1'
    script.write_text("if ($args[0] -ne '--version') { exit 2 }; Write-Output 'fixture-cli 1.0'", encoding='utf-8')
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-File', str(script), '--version'],
                            capture_output=True, text=True, timeout=10,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0 and result.stdout.strip() == 'fixture-cli 1.0'


def test_production_process_gate_refuses_active_and_failed_inspection(monkeypatch, homes):
    monkeypatch.setattr(session_safety.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='[{"pid":123}]'))
    with pytest.raises(ValueError, match='Close Codex'):
        production_idle(homes)
    def failed(*args, **kwargs):
        raise subprocess.TimeoutExpired('fixture', 1)
    monkeypatch.setattr(session_safety.subprocess, 'run', failed)
    with pytest.raises(ValueError, match='Cannot establish'):
        production_idle(homes)


def test_production_gate_checks_file_locks(monkeypatch, homes):
    monkeypatch.setattr(session_safety.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='[]'))
    probed = []
    monkeypatch.setattr(session_safety, 'probe_lock', lambda path: probed.append(path))
    production_idle(homes, [homes[0] / 'fixture.jsonl'])
    assert len(probed) == 1


def fake_native(monkeypatch):
    api = Mock()
    monkeypatch.setattr(desktop, '_is_win', True)
    monkeypatch.setattr(desktop, '_user32', api)
    monkeypatch.setattr(desktop._setup_protos, '_done', False, raising=False)
    return api


def test_native_pointer_sizes_match_platform(monkeypatch):
    api = fake_native(monkeypatch)
    desktop._setup_protos()
    assert api.SendMessageTimeoutW.argtypes[-1] == ctypes.POINTER(ctypes.c_size_t)
    assert ctypes.sizeof(api.SendMessageTimeoutW.restype) == ctypes.sizeof(ctypes.c_void_p)


def test_foreign_window_is_not_modified(monkeypatch):
    api = fake_native(monkeypatch)
    api.IsWindow.return_value = True
    def owner(hwnd, ptr):
        ptr._obj.value = os.getpid() + 1
        return 1
    api.GetWindowThreadProcessId.side_effect = owner
    assert desktop.attach_widget_to_desktop(123)[0] is False
    api.SetParent.assert_not_called()
    api.SetWindowPos.assert_not_called()


def test_null_previous_parent_is_success_when_parent_verified(monkeypatch):
    api = fake_native(monkeypatch)
    monkeypatch.setattr(desktop, '_is_valid_hwnd', lambda hwnd: True)
    monkeypatch.setattr(desktop, 'ensure_worker_w', lambda: 456)
    api.SetParent.return_value = None
    api.GetParent.return_value = 456
    api.SetWindowPos.return_value = 1
    ctypes.set_last_error(0)
    assert desktop.attach_widget_to_desktop(123) == (True, 'desktop-attached')
    api.GetParent.return_value = 0
    assert desktop.attach_widget_to_desktop(123)[0] is False
