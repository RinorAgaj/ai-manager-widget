"""Keep Active: AI Manager controls; the proven AHK jiggle stays authoritative.

AI Manager starts helpers/keep_active_helper.ahk with the installed
AutoHotkey v2 runtime, sends commands with WM_COPYDATA (only after verifying
that the target window belongs to the helper process AI Manager started), and
reads the helper's JSON status file. It never moves the mouse itself.

Prevent Sleep is a separate, optional mode using SetThreadExecutionState. It
only asks Windows not to idle-sleep; it does not move the pointer and does
not guarantee any other application's presence status.
"""
import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional

from core import app_paths, cli_resolver

HELPER_NAME = 'keep_active_helper.ahk'
WM_COPYDATA = 0x004A
SMTO_ABORTIFHUNG = 0x0002
MAX_MINUTES = 5_000_000


class _CopyData(ctypes.Structure):
    _fields_ = [('dwData', ctypes.c_size_t), ('cbData', wintypes.DWORD), ('lpData', ctypes.c_void_p)]


def validate_minutes(text) -> int:
    value = str(text).strip()
    if not value.isdigit():
        raise ValueError('Duration must be a positive whole number of minutes.')
    minutes = int(value)
    if minutes <= 0:
        raise ValueError('Duration must be greater than zero.')
    if minutes > MAX_MINUTES:
        raise ValueError(f'Duration is too large. Enter no more than {MAX_MINUTES} minutes.')
    return minutes


class KeepActiveController:
    def __init__(self, status_dir: Optional[Path] = None, popen=subprocess.Popen):
        self.status_dir = Path(status_dir or app_paths.data_dir())
        self.status_path = self.status_dir / 'keep_active_status.json'
        self._popen = popen
        self._proc = None
        self.last_error = ''
        self._status_cache = (None, {})     # (file stamp, parsed) -- re-read only when the helper rewrote it

    # ------------------------------------------------------------- helper
    def available(self) -> tuple:
        try:
            return True, cli_resolver.autohotkey_exe()
        except cli_resolver.ResolveError as error:
            return False, str(error)

    def _install(self) -> Path:
        target = app_paths.helpers_dir() / HELPER_NAME
        data = app_paths.resource_path('helpers', HELPER_NAME).read_bytes()
        if not target.exists() or target.read_bytes() != data:
            target.write_bytes(data)
        return target

    def running(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    def ensure_started(self, timeout=5.0) -> None:
        if self.running():
            return
        exe = cli_resolver.autohotkey_exe()
        script = self._install()
        try:
            self.status_path.unlink()
        except OSError:
            pass
        from core.environment import clean
        self._proc = self._popen([exe, str(script), str(self.status_path), str(os.getpid())],
                                 env=clean(), creationflags=0x08000000)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status().get('hwnd'):
                return
            time.sleep(0.05)
        raise RuntimeError('Keep Active helper did not start.')

    def status(self) -> dict:
        try:
            st = os.stat(self.status_path)
            stamp = (st.st_mtime_ns, st.st_size)
            if stamp == self._status_cache[0]:
                data = dict(self._status_cache[1])
            else:
                data = json.loads(self.status_path.read_text(encoding='utf-8-sig'))
                self._status_cache = (stamp, dict(data))
        except (OSError, ValueError):
            return {}
        if self._proc is None or data.get('pid') != self._proc.pid:
            return {}  # never trust a status file from someone else's process
        if not self.running():
            data['phase'] = 'Exited'
        return data

    def _target_hwnd(self) -> int:
        data = self.status()
        hwnd = int(data.get('hwnd') or 0)
        if not hwnd or os.name != 'nt':
            raise RuntimeError('Keep Active helper is not running.')
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if not self._proc or pid.value != self._proc.pid:
            raise RuntimeError('Helper window ownership could not be verified; command not sent.')
        return hwnd

    def send(self, command: str) -> None:
        hwnd = self._target_hwnd()
        payload = ctypes.create_unicode_buffer(command)
        cds = _CopyData(1, ctypes.sizeof(payload), ctypes.cast(payload, ctypes.c_void_p))
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
                                               wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        result = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(wintypes.HWND(hwnd), WM_COPYDATA, 0, ctypes.addressof(cds),
                                          SMTO_ABORTIFHUNG, 2000, ctypes.byref(result)):
            raise RuntimeError('Keep Active helper did not respond.')

    # ------------------------------------------------------------- commands
    def start(self, timed: bool, minutes=None) -> None:
        command = 'start unlimited'
        if timed:
            command = f'start timed {validate_minutes(minutes)}'
        self.ensure_started()
        self.send(command)

    def pause(self):
        self.send('pause')

    def resume(self):
        self.send('resume')

    def stop(self):
        if self.running():
            self.send('stop')

    def shutdown(self, timeout=3.0) -> None:
        """Stop jiggling and end the helper (AI Manager exit)."""
        if not self.running():
            return
        try:
            self.send('quit')
            self._proc.wait(timeout=timeout)
        except Exception:  # noqa: BLE001 - we own this process; make sure it ends
            try:
                self._proc.terminate()
            except OSError:
                pass


class PreventSleep:
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002

    def __init__(self):
        self.active = False
        self.display = False

    def set(self, active: bool, keep_display_on: bool = False) -> bool:
        if os.name != 'nt':
            return False
        flags = self.ES_CONTINUOUS
        if active:
            flags |= self.ES_SYSTEM_REQUIRED | (self.ES_DISPLAY_REQUIRED if keep_display_on else 0)
        ok = bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)))
        if ok:
            self.active, self.display = active, keep_display_on and active
        return ok
