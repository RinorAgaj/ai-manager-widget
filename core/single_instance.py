
import sys

_HANDLES = []
_SHARED_MEM = None

MUTEX_NAME = "Local\\AIManagerPublicSingleInstance"
PRIMARY, ALREADY_RUNNING = 'primary', 'already-running'


def _create(name):
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, name)
    existed = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    return handle, existed


def _close(handle):
    import ctypes
    try:
        ctypes.WinDLL("kernel32").CloseHandle(handle)
    except Exception:
        pass


def acquire() -> str:
    """PRIMARY, ALREADY_RUNNING (another AI Manager)."""
    global _SHARED_MEM
    if sys.platform.startswith("win"):
        try:
            handle, existed = _create(MUTEX_NAME)
            if not handle:
                return PRIMARY  # could not create -> don't block startup
            if existed:
                _close(handle)
                return ALREADY_RUNNING
            _HANDLES.append(handle)
            return PRIMARY
        except Exception:
            pass
    try:
        from PyQt6.QtCore import QSharedMemory
        mem = QSharedMemory("AIManagerPublicSingleInstance")
        if mem.attach():
            return ALREADY_RUNNING
        if mem.create(1):
            _SHARED_MEM = mem
            return PRIMARY
        return ALREADY_RUNNING
    except Exception:
        return PRIMARY


def release_instance() -> None:
    global _SHARED_MEM
    while _HANDLES:
        _close(_HANDLES.pop())
    _SHARED_MEM = None
