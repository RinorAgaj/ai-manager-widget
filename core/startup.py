"""Per-user "Start AI Manager with Windows" (HKCU Run key; no admin rights).

One named value under HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run,
so enabling twice overwrites the same value (no duplicates) and disabling
deletes exactly that value. The command is built from the executable that
is actually running, so a moved/renamed EXE is detected as "points
elsewhere" and fixed by re-enabling. `--startup` starts tray/widget-only
(the default, which never opens the main window) with the saved widget
mode/position. Windows' own StartupApproved flag (Task Manager > Startup
apps > Disabled) is read so Settings reports the real state.
"""
import sys
import winreg
from pathlib import Path

RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
APPROVED_KEY = r'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run'
VALUE_NAME = 'AIManagerPublic'
STARTUP_ARG = '--startup'


def current_executable():
    """The packaged EXE, or None when running from source (not installable)."""
    if getattr(sys, 'frozen', False):
        return str(Path(sys.executable).resolve())
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == 'pythonw.exe' and exe.parent == Path(__file__).resolve().parents[1] / 'runtime':
        return str(exe)
    return None


def command_for(exe: str) -> str:
    if Path(exe).name.lower() == 'pythonw.exe':
        script = Path(exe).parents[1] / 'main.py'
        return f'"{exe}" -B "{script}" {STARTUP_ARG}'
    return f'"{exe}" {STARTUP_ARG}'


def _read(root, path, name):
    try:
        with winreg.OpenKey(root, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def status(exe=None, root=winreg.HKEY_CURRENT_USER, run_key=RUN_KEY, approved_key=APPROVED_KEY) -> dict:
    exe = exe if exe is not None else current_executable()
    value = _read(root, run_key, VALUE_NAME)
    approved = _read(root, approved_key, VALUE_NAME)
    disabled_by_windows = isinstance(approved, (bytes, bytearray)) and len(approved) > 0 and approved[0] % 2 == 1
    matches = bool(value and exe and value.strip().lower() == command_for(exe).lower())
    return {'configured': value is not None, 'command': value or '', 'matches_this_exe': matches,
            'disabled_by_windows': disabled_by_windows, 'enabled': bool(value) and matches and not disabled_by_windows,
            'exe': exe or '', 'installable': bool(exe)}


def enable(exe=None, root=winreg.HKEY_CURRENT_USER, run_key=RUN_KEY) -> dict:
    exe = exe if exe is not None else current_executable()
    if not exe:
        raise ValueError('Start with Windows is available in the installed app only.')
    with winreg.CreateKeyEx(root, run_key, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command_for(exe))
    return status(exe, root, run_key)


def disable(root=winreg.HKEY_CURRENT_USER, run_key=RUN_KEY) -> bool:
    try:
        with winreg.OpenKey(root, run_key, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
        return True
    except FileNotFoundError:
        return False
