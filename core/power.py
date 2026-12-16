"""Power timer and quick actions.

Shutdown/restart are NON-forced (`shutdown.exe /s|/r /t 0`, no /f): Windows
asks applications to close and they may block to protect unsaved work.
Sleep uses SetSuspendState and
Lock uses LockWorkStation, exactly as before.
"""
import ctypes
from core.environment import clean
import os
import subprocess
from pathlib import Path

from core import cli_resolver

POWER_ACTIONS = ('Shut down', 'Restart', 'Sleep', 'Lock')
CREATE_NO_WINDOW, CREATE_NEW_CONSOLE = 0x08000000, 0x00000010


def power_command(action: str):
    """What will run for an action (also shown before confirmation)."""
    system32 = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
    if action == 'Shut down':
        return [str(system32 / 'shutdown.exe'), '/s', '/t', '0']
    if action == 'Restart':
        return [str(system32 / 'shutdown.exe'), '/r', '/t', '0']
    if action in ('Sleep', 'Lock'):
        return None
    raise ValueError('Unknown power action.')


def execute_power(action: str, runner=subprocess.run) -> str:
    command = power_command(action)
    if command:
        result = runner(command, env=clean(), capture_output=True, text=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        if result.returncode != 0:
            raise RuntimeError(f'Windows rejected the {action.lower()} request (code {result.returncode}).')
        return f'{action} requested. Applications may still ask to save work.'
    if action == 'Sleep':
        if not ctypes.windll.powrprof.SetSuspendState(0, 0, 0):
            raise RuntimeError('Windows rejected the sleep request.')
        return 'Sleep requested.'
    if not ctypes.windll.user32.LockWorkStation():
        raise RuntimeError('Windows rejected the lock request.')
    return 'Lock requested.'


def lock_now() -> str:
    return execute_power('Lock')


def open_task_manager(popen=subprocess.Popen) -> str:
    popen(['taskmgr.exe'],env=clean())
    return 'Task Manager opened.'


def open_in_vscode(directory: str, popen=subprocess.Popen) -> str:
    if not Path(directory).is_dir():
        raise ValueError(f'Directory was not found: {directory}')
    exe = cli_resolver.vscode_exe()
    if not exe:
        raise ValueError('Visual Studio Code could not be found (code command and standard locations).')
    popen([exe, directory], cwd=directory, env=clean())
    return f'Opened {Path(directory).name} in VS Code.'


def open_terminal(directory: str, title: str = '', popen=subprocess.Popen) -> str:
    if not Path(directory).is_dir():
        raise ValueError(f'Directory was not found: {directory}')
    from core.config import load_settings
    terminal = load_settings()['paths'].get('terminal_exe')
    if terminal:
        popen([terminal], cwd=directory, env=clean(), creationflags=CREATE_NEW_CONSOLE)
        return f'Opened terminal in {directory}.'
    ps = cli_resolver.windows_powershell()
    # The title is a single-quoted PowerShell
    # literal ('' is the only escape), so it can never become code.
    literal = "'" + (title or f'{Path(directory).name} Terminal').replace("'", "''") + "'"
    popen([ps, '-NoLogo', '-NoExit', '-Command', f'try {{ $Host.UI.RawUI.WindowTitle = {literal} }} catch {{ }}'],
          cwd=directory, env=clean(), creationflags=CREATE_NEW_CONSOLE)
    return f'Opened a PowerShell terminal in {directory}.'
