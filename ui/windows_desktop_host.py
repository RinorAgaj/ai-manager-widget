"""Windows desktop-shell host helper for AI Manager (stdlib ctypes only).

Window ordering
    DESKTOP / wallpaper  <  CODEX WIDGET  <  NORMAL APPLICATION WINDOWS

* Desktop Mode (default): widget is visible on the desktop / after Win+D, but
  any normal window (Chrome, Explorer, VS Code) moved over it COVERS it.
* Always On Top (optional): legacy topmost overlay behavior.

Strategy -- graceful discovery with safe fallbacks (Win11 24H2 topologies
differ between builds, so nothing here assumes one exact WorkerW layout):

1. Preferred: parent our widget to a desktop WorkerW behind the icon layer
   (Progman -> SHELLDLL_DefView probe via message 0x052C, then pick a
   WorkerW that does NOT host the icon view). Input (hover/click/drag)
   keeps working because we only re-parent OUR hwnd -- Explorer windows
   are never touched, moved, or destroyed.
2. Fallback: plain non-topmost Tool window lowered with
   SetWindowPos(HWND_BOTTOM). Still satisfies "covered by normal apps",
   just without surviving every Show-Desktop edge case as robustly.

Only OUR hwnd is ever passed to SetParent/SetWindowPos. SHELLDLL_DefView
itself is never re-parented. All failures return False and the caller
falls back -- never raising into Qt.

No new dependencies: ctypes stdlib only. No pywin32.
"""

import ctypes
import os
import time
from ctypes import wintypes
from typing import Optional, Tuple

_is_win = False
try:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _is_win = True
except Exception:  # non-Windows (dev/test)
    _user32 = None  # type: ignore

HWND_BOTTOM = 1
HWND_NOTOPMOST = -2
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SMTO_NORMAL = 0x0000
# When no WorkerW can host the widget (Windows 11 24H2 layouts), the probe
# (Progman message + full window enumeration) is repeated only this often.
UNAVAILABLE_RECHECK_S = 300
_unavailable_until = 0.0

_cached_worker: Optional[int] = 0  # 0 = unknown, None = probe failed


def is_windows() -> bool:
    return bool(_is_win)


def _setup_protos() -> None:
    if not _is_win or getattr(_setup_protos, "_done", False):
        return
    u = _user32
    u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.FindWindowW.restype = wintypes.HWND
    u.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.FindWindowExW.restype = wintypes.HWND
    u.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM,
                                      wintypes.UINT, wintypes.UINT,
                                      ctypes.POINTER(ctypes.c_size_t)]
    u.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    u.SetParent.restype = wintypes.HWND
    u.GetParent.argtypes = [wintypes.HWND]
    u.GetParent.restype = wintypes.HWND
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                               ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.SetWindowPos.restype = wintypes.BOOL
    u.IsWindow.argtypes = [wintypes.HWND]
    u.IsWindow.restype = wintypes.BOOL
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.IsWindowVisible.restype = wintypes.BOOL
    _setup_protos._done = True  # type: ignore


try:
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
except Exception:
    _WNDENUMPROC = None  # type: ignore


def _enum_windows(callback) -> None:
    """Enumerate top-level windows, calling callback(hwnd) -> bool(continue)."""
    if not _is_win or _WNDENUMPROC is None:
        return
    _setup_protos()

    @_WNDENUMPROC  # type: ignore
    def _proc(hwnd, _lparam):
        try:
            return 1 if callback(int(hwnd)) else 0
        except Exception:
            return 1

    try:
        _user32.EnumWindows(_proc, 0)
    except Exception:
        pass
    # Keep a reference alive for the duration of the call.
    _enum_windows._last = _proc  # type: ignore


def _is_valid_hwnd(hwnd: int) -> bool:
    """True only for a live native window. CRITICAL: never call SetParent /
    SetWindowPos with a stale or non-native handle (e.g. Qt offscreen
    platform winId() values) — that could hijack an unrelated real window
    belonging to another process and destabilize the shell."""
    if not _is_win or not hwnd:
        return False
    _setup_protos()
    try:
        if not _user32.IsWindow(wintypes.HWND(hwnd)):
            return False
        owner = wintypes.DWORD()
        if not _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner)):
            return False
        return owner.value == os.getpid()
    except Exception:
        return False


def _window_class(hwnd: int) -> str:
    if not _is_win:
        return ""
    _setup_protos()
    buf = ctypes.create_unicode_buffer(256)
    try:
        n = _user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
        return buf.value if n else ""
    except Exception:
        return ""


def _has_shell_view(hwnd: int) -> bool:
    """True if this WorkerW hosts SHELLDLL_DefView (the icon layer)."""
    if not _is_win:
        return False
    _setup_protos()
    try:
        child = _user32.FindWindowExW(wintypes.HWND(hwnd), None, "SHELLDLL_DefView", None)
        return bool(child)
    except Exception:
        return False


def ensure_worker_w(force: bool = False) -> Optional[int]:
    """Return a desktop WorkerW usable as a parent, or None.

    Sends the well-known Progman 0x052C probe once (spawns a WorkerW behind
    the icons on classic layouts), then picks a visible top-level WorkerW
    that does NOT host SHELLDLL_DefView. Result is cached; pass force=True
    after an Explorer restart.
    """
    global _cached_worker, _unavailable_until
    if not _is_win:
        return None
    _setup_protos()
    if _cached_worker and not force:
        try:
            if _user32.IsWindow(wintypes.HWND(_cached_worker)):
                return _cached_worker
        except Exception:
            pass
        _cached_worker = 0
    if not force and time.monotonic() < _unavailable_until:
        return None     # this Windows build has no usable WorkerW: don't re-probe every health check

    try:
        progman = _user32.FindWindowW("Progman", "Program Manager")
        if progman:
            result = ctypes.c_size_t(0)
            # 0x052C with NULL params: ask Progman to spawn the desktop WorkerW.
            _user32.SendMessageTimeoutW(progman, 0x052C, 0, 0,
                                        SMTO_NORMAL, 1000, ctypes.byref(result))
    except Exception:
        pass

    candidates = []

    def _visit(hwnd: int) -> bool:
        try:
            if _window_class(hwnd) == "WorkerW":
                candidates.append(hwnd)
        except Exception:
            pass
        return True

    _enum_windows(_visit)

    # Prefer a visible WorkerW WITHOUT the icon view (behind-icons layer).
    fallback = None
    for hwnd in candidates:
        try:
            if not _user32.IsWindowVisible(wintypes.HWND(hwnd)):
                continue
            if _has_shell_view(hwnd):
                fallback = fallback or hwnd  # icon host: last resort only
            else:
                _cached_worker = hwnd
                return hwnd
        except Exception:
            continue
    if fallback:
        # Do NOT parent to the icon host itself (would break icons/input);
        # report it so callers can use the HWND_BOTTOM fallback instead.
        _cached_worker = None
        _unavailable_until = time.monotonic() + UNAVAILABLE_RECHECK_S
        return None
    _cached_worker = None
    _unavailable_until = time.monotonic() + UNAVAILABLE_RECHECK_S
    return None


def invalidate_worker_cache() -> None:
    global _cached_worker, _unavailable_until
    _cached_worker = 0
    _unavailable_until = 0.0


def get_parent(hwnd: int) -> Optional[int]:
    if not _is_win or not hwnd:
        return None
    _setup_protos()
    try:
        p = _user32.GetParent(wintypes.HWND(hwnd))
        return int(p) if p else 0
    except Exception:
        return None


def attach_widget_to_desktop(hwnd: int) -> Tuple[bool, str]:
    """Parent OUR hwnd to the desktop WorkerW. Returns (ok, host_desc)."""
    if not _is_valid_hwnd(hwnd):
        return False, "invalid-hwnd"
    _setup_protos()
    worker = ensure_worker_w()
    if not worker:
        lowered = lower_to_bottom(hwnd)
        return False, ("bottom-fallback" if lowered else "unavailable")
    try:
        ctypes.set_last_error(0)
        prev = _user32.SetParent(wintypes.HWND(hwnd), wintypes.HWND(worker))
        if (not prev and ctypes.get_last_error()) or get_parent(hwnd) != worker:
            return False, 'setparent-failed'
        positioned = _user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(HWND_BOTTOM),
                             0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        return bool(positioned), 'desktop-attached' if positioned else 'position-failed'
    except Exception as e:
        return False, f"setparent-failed:{e}"


def detach_widget_from_desktop(hwnd: int) -> bool:
    """Detach OUR hwnd back to a top-level window (for Always-On-Top mode)."""
    if not _is_valid_hwnd(hwnd):
        return False
    _setup_protos()
    try:
        ctypes.set_last_error(0)
        prev = _user32.SetParent(wintypes.HWND(hwnd), wintypes.HWND(0))
        if (not prev and ctypes.get_last_error()) or get_parent(hwnd) != 0:
            return False
        positioned = _user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(HWND_NOTOPMOST),
                             0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        return bool(positioned)
    except Exception:
        return False


def lower_to_bottom(hwnd: int) -> bool:
    if not _is_valid_hwnd(hwnd):
        return False
    _setup_protos()
    try:
        return bool(_user32.SetWindowPos(
            wintypes.HWND(hwnd), wintypes.HWND(HWND_BOTTOM),
            0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))
    except Exception:
        return False


def set_topmost(hwnd: int, topmost: bool) -> bool:
    if not _is_valid_hwnd(hwnd):
        return False
    _setup_protos()
    try:
        anchor = HWND_TOPMOST if topmost else HWND_NOTOPMOST
        return bool(_user32.SetWindowPos(
            wintypes.HWND(hwnd), wintypes.HWND(anchor),
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED))
    except Exception:
        return False


def is_attached_to_desktop(hwnd: int) -> bool:
    """Lightweight health check: is OUR hwnd still parented under WorkerW?"""
    if not _is_valid_hwnd(hwnd):
        return False
    parent = get_parent(hwnd)
    if not parent:
        return False
    try:
        return _window_class(parent) == "WorkerW"
    except Exception:
        return False
