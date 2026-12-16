"""Conservative process and sharing-lock gates for explicitly requested transfers."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess


def assert_idle(homes, paths=()):
    # Manager is not a Codex CLI. Do not exclude a CLI merely because it launched
    # Manager: that CLI may still own one of the affected databases.
    if os.name == 'nt':
        script = """$ErrorActionPreference='Stop'
$p = @(Get-CimInstance Win32_Process | Where-Object {
 $_.Name -eq 'codex.exe' -or ($_.Name -eq 'node.exe' -and $_.CommandLine -match 'codex[.](js|mjs)')
} | ForEach-Object { [pscustomobject]@{pid=$_.ProcessId} })
ConvertTo-Json -InputObject $p -Compress
"""
        try:
            from core.environment import clean
            result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], env=clean(),
                                    capture_output=True, text=True, timeout=10,
                                    creationflags=subprocess.CREATE_NO_WINDOW, check=True)
            processes = json.loads(result.stdout or '[]')
        except Exception:
            raise ValueError('Cannot establish whether Codex is idle; no changes permitted.') from None
        if processes:
            raise ValueError('Close Codex CLI sessions before changing session data. '
                             'Their inherited homes cannot be established safely from command lines.')
        for path in paths:
            probe_lock(path)
    else:
        raise ValueError('Live transfer activity checks are supported only on Windows.')
    for home in homes:
        if not Path(home).is_dir():
            raise ValueError('Affected profile home does not exist.')


def probe_lock(path):
    if not Path(path).exists():
        return
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ValueError('An affected session file is in use or inaccessible; no changes permitted.')
    kernel.CloseHandle(handle)
