"""Small read-only Win32 process helpers (ctypes, no WMI, no PowerShell).

Used to find running Claude/Codex CLIs, which terminal hosts them and their
command lines. Every function returns None/empty on failure instead of
raising, because a process can exit between any two calls.
"""
import ctypes
import os
from ctypes import wintypes
from typing import Dict, List, Optional, Tuple

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFORMATION = 60
INVALID_HANDLE = ctypes.c_void_p(-1).value

# Friendly names for the program that owns a terminal session.
HOSTS = {'windowsterminal.exe': 'Windows Terminal', 'code.exe': 'VS Code', 'code - insiders.exe': 'VS Code Insiders',
         'cursor.exe': 'Cursor', 'conhost.exe': 'Console', 'openconsole.exe': 'Windows Terminal',
         'wezterm-gui.exe': 'WezTerm', 'alacritty.exe': 'Alacritty', 'mintty.exe': 'Git Bash'}


class _Entry(ctypes.Structure):
    _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('th32ProcessID', wintypes.DWORD),
                ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', wintypes.DWORD),
                ('cntThreads', wintypes.DWORD), ('th32ParentProcessID', wintypes.DWORD),
                ('pcPriClassBase', ctypes.c_long), ('dwFlags', wintypes.DWORD),
                ('szExeFile', wintypes.WCHAR * 260)]


class _UnicodeString(ctypes.Structure):
    _fields_ = [('Length', wintypes.USHORT), ('MaximumLength', wintypes.USHORT), ('Buffer', ctypes.c_void_p)]


def _kernel():
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
    k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def processes() -> Dict[int, Tuple[int, str]]:
    """{pid: (parent pid, exe file name)} for every process (one snapshot)."""
    if os.name != 'nt':
        return {}
    k = _kernel()
    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE:
        return {}
    result = {}
    try:
        entry = _Entry()
        entry.dwSize = ctypes.sizeof(_Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            result[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
            ok = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return result


def image_name(pid: int) -> Optional[str]:
    path = image_path(pid)
    return os.path.basename(path) if path else None


def image_path(pid: int) -> Optional[str]:
    if os.name != 'nt':
        return None
    k = _kernel()
    handle = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        k.CloseHandle(handle)


def command_line(pid: int) -> Optional[str]:
    """Command line of another process of this user (Windows 8.1+)."""
    if os.name != 'nt':
        return None
    k = _kernel()
    ntdll = ctypes.WinDLL('ntdll')
    ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                                ctypes.POINTER(wintypes.ULONG)]
    handle = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        needed = wintypes.ULONG(0)
        ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, buf, needed,
                                           ctypes.byref(needed)) != 0:
            return None
        text = _UnicodeString.from_buffer(buf)
        if not text.Buffer or not text.Length:
            return ''
        return ctypes.wstring_at(text.Buffer, text.Length // 2)
    finally:
        k.CloseHandle(handle)


def split_command_line(text: str) -> List[str]:
    """Windows argv rules (CommandLineToArgvW)."""
    if not text:
        return []
    if os.name != 'nt':
        return text.split()
    shell32 = ctypes.WinDLL('shell32')
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    kernel = ctypes.WinDLL('kernel32')
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    count = ctypes.c_int(0)
    argv = shell32.CommandLineToArgvW(text, ctypes.byref(count))
    if not argv:
        return text.split()
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        kernel.LocalFree(argv)


def ancestors(pid: int, table: Optional[Dict[int, Tuple[int, str]]] = None, limit: int = 12) -> List[Tuple[int, str]]:
    """[(pid, exe)] from the parent upwards (stops at a cycle or missing parent)."""
    table = processes() if table is None else table
    chain, seen = [], {pid}
    current = table.get(pid, (0, ''))[0]
    while current and current not in seen and len(chain) < limit:
        seen.add(current)
        entry = table.get(current)
        if not entry:
            break
        chain.append((current, entry[1]))
        current = entry[0]
    return chain


def host_name(pid: int, table: Optional[Dict[int, Tuple[int, str]]] = None) -> str:
    """'Windows Terminal', 'VS Code', ... for the program hosting a CLI."""
    found = ''
    for _pid, exe in ancestors(pid, table):
        name = HOSTS.get(exe.lower())
        if name:
            found = name
            if name not in ('Console', 'Windows Terminal'):
                return name      # an editor beats the console it embeds
            if name == 'Windows Terminal':
                return name
    return found or 'Terminal'
