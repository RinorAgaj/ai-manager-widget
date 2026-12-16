"""Type into one specific terminal session, the way a person would (ctypes).

A Claude Code or Codex CLI conversation running in Windows Terminal, VS Code's
terminal or a classic console reads its keyboard from the console input
buffer of its own process. AI Manager writes ordinary key events into exactly
that buffer, so the text lands in that conversation's prompt -- in the right
tab, without taking focus, without the clipboard and without guessing which
window is in front.

Safety rules:
  * The target is a process id PLUS its creation time PLUS its executable
    name. If any of the three no longer matches, nothing is typed (a closed
    terminal whose pid was reused can never receive the text).
  * Attaching to another console is done in a short-lived child process
    (`AIManagerPublic.exe --console-send <spec>`), never in AI Manager itself, so a
    console that closes mid-way can never take AI Manager down with it.
  * Only printable text, newlines and Enter are sent. Control characters are
    dropped; tabs become spaces (Tab would trigger completion).
  * Multi-line text uses the documented Claude Code line break (a backslash
    right before Enter); every Enter is sent as its own keystroke after a
    short pause so the CLI reads it as a key press, not as pasted text.
"""
import ctypes
import json
import subprocess
import sys
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import List, Optional

KEY_EVENT = 0x0001
VK_RETURN = 0x0D
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
FILE_SHARE_READ, FILE_SHARE_WRITE = 0x1, 0x2
OPEN_EXISTING = 3
INVALID_HANDLE = ctypes.c_void_p(-1).value
CREATE_NO_WINDOW = 0x08000000
TEXT_PAUSE_MS = 350      # between typed text and the Enter that submits it
CHUNK = 256              # key-down/up pairs per WriteConsoleInputW call
MAX_CHARS = 20000


class SendError(Exception):
    pass


class _KeyEvent(ctypes.Structure):
    _fields_ = [('bKeyDown', wintypes.BOOL), ('wRepeatCount', wintypes.WORD), ('wVirtualKeyCode', wintypes.WORD),
                ('wVirtualScanCode', wintypes.WORD), ('UnicodeChar', wintypes.WCHAR),
                ('dwControlKeyState', wintypes.DWORD)]


class _EventUnion(ctypes.Union):
    _fields_ = [('KeyEvent', _KeyEvent), ('_pad', ctypes.c_byte * 16)]


class _InputRecord(ctypes.Structure):
    _fields_ = [('EventType', wintypes.WORD), ('Event', _EventUnion)]


# ------------------------------------------------------------------ planning
def clean_text(text: str) -> str:
    """Printable text and newlines only (CR/LF normalised, tabs -> spaces)."""
    text = (text or '').replace('\r\n', '\n').replace('\r', '\n').replace('\t', '    ')
    return ''.join(c for c in text if c == '\n' or (ord(c) >= 32 and ord(c) != 127))


def plan_steps(text: str, enter: bool = True) -> List[dict]:
    """Keystroke plan: text runs, line breaks and the final Enter.

    A line break inside the message is typed as backslash + Enter, which
    Claude Code documents as its multiline escape that works in every
    terminal; the backslash is consumed and a new line starts."""
    text = clean_text(text)
    if len(text) > MAX_CHARS:
        raise SendError(f'Message is longer than {MAX_CHARS} characters.')
    steps: List[dict] = []
    lines = text.split('\n') if text else []
    while lines and not lines[-1].strip():
        lines.pop()                       # trailing blank lines would be extra Enters
    for i, line in enumerate(lines):
        if line:
            steps.append({'type': 'text', 'value': line})
        if i < len(lines) - 1:
            steps.append({'type': 'text', 'value': '\\'})
            steps.append({'type': 'enter'})
    if enter:
        steps.append({'type': 'enter'})
    return steps


def _records_for(step: dict) -> list:
    records = []

    def key(char: str, vk: int = 0):
        for down in (True, False):
            rec = _InputRecord()
            rec.EventType = KEY_EVENT
            ev = rec.Event.KeyEvent
            ev.bKeyDown, ev.wRepeatCount, ev.wVirtualKeyCode = down, 1, vk
            ev.wVirtualScanCode, ev.UnicodeChar, ev.dwControlKeyState = 0, char, 0
            records.append(rec)
    if step['type'] == 'enter':
        key('\r', VK_RETURN)
    else:
        raw = step['value'].encode('utf-16-le')   # surrogate pairs become two units, as Windows does
        for i in range(0, len(raw), 2):
            key(raw[i:i + 2].decode('utf-16-le', 'surrogatepass'))
    return records


# ------------------------------------------------------- child (attached side)
def _kernel():
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.AttachConsole.argtypes = [wintypes.DWORD]
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    k.WriteConsoleInputW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def identity_problem(pid: int, created: Optional[int], exe_name: str) -> Optional[str]:
    from core.live_sessions import process_creation_filetime
    from core.winproc import image_name
    if not created or not exe_name:
        return 'Cannot verify terminal process identity.'
    actual = process_creation_filetime(pid)
    if actual is None:
        return 'The session process is no longer running.'
    if created is not None and actual != int(created):
        return 'The session process changed (its terminal was closed and the process id was reused).'
    name = (image_name(pid) or '').lower()
    if exe_name and name != exe_name.lower():
        return f'Process {pid} is {name or "unknown"}, not {exe_name}.'
    return None


def write_steps(pid: int, steps: List[dict], kernel=None, pause=time.sleep) -> int:
    """Attach to the console of `pid` and type the steps. Child process only."""
    k = kernel or _kernel()
    k.FreeConsole()                       # a console child must leave its own console first
    if not k.AttachConsole(int(pid)):
        raise SendError(f'Could not attach to the console of process {pid} (error {ctypes.get_last_error()}).')
    handle = None
    try:
        handle = k.CreateFileW('CONIN$', GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                               OPEN_EXISTING, 0, None)
        if not handle or handle == INVALID_HANDLE:
            raise SendError('The session console input could not be opened.')
        typed = 0
        for i, step in enumerate(steps):
            if step['type'] == 'enter' and i:
                pause(TEXT_PAUSE_MS / 1000)   # Enter as its own key press, never part of a pasted burst
            records = _records_for(step)
            for start in range(0, len(records), CHUNK * 2):
                part = records[start:start + CHUNK * 2]
                array = (_InputRecord * len(part))(*part)
                written = wintypes.DWORD()
                if not k.WriteConsoleInputW(handle, array, len(part), ctypes.byref(written)) or \
                        written.value != len(part):
                    raise SendError('Windows did not accept the key input for that console.')
                typed += len(part) // 2
        return typed
    finally:
        if handle and handle != INVALID_HANDLE:
            k.CloseHandle(handle)
        k.FreeConsole()


def child_main(spec_path: str) -> int:
    """`--console-send <spec>`: read the plan, re-verify the target, type it."""
    path = Path(spec_path)
    result = {'ok': False, 'error': ''}
    try:
        spec = json.loads(path.read_text(encoding='utf-8'))
        path.unlink(missing_ok=True)      # the message text never stays on disk
        problem = identity_problem(int(spec['pid']), spec.get('created'), spec.get('exe') or '')
        if problem:
            raise SendError(problem)
        result['keys'] = write_steps(int(spec['pid']), spec['steps'])
        result['ok'] = True
    except Exception as error:  # noqa: BLE001 - reported to the parent, never raised
        result['error'] = str(error) or type(error).__name__
    try:
        Path(str(path) + '.result').write_text(json.dumps(result), encoding='utf-8')
    except OSError:
        pass
    return 0 if result['ok'] else 1


# ------------------------------------------------------------- parent side
def helper_argv(spec_path: str) -> List[str]:
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--console-send', spec_path]
    main = Path(__file__).resolve().parents[1] / 'main.py'
    return [sys.executable, str(main), '--console-send', spec_path]


def send(pid: int, created: Optional[int], exe_name: str, steps: List[dict], runner=subprocess.run,
         timeout: float = 60) -> dict:
    """Type `steps` into the console of the verified process. Blocking."""
    from core import app_paths
    from core.fs_util import private_dir
    problem = identity_problem(pid, created, exe_name)
    if problem:
        raise SendError(problem)
    from core.environment import clean
    folder = private_dir(app_paths.launch_dir())
    spec_path = folder / f'{uuid.uuid4().hex}.console.json'
    result_path = Path(str(spec_path) + '.result')
    spec_path.write_text(json.dumps({'pid': int(pid), 'created': created, 'exe': exe_name, 'steps': steps}),
                         encoding='utf-8')
    try:
        try:
            runner(helper_argv(str(spec_path)), env=clean(), timeout=timeout, creationflags=CREATE_NO_WINDOW,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise SendError('Typing into the session timed out.') from None
        try:
            result = json.loads(result_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise SendError('The typing helper did not report a result.') from None
    finally:
        spec_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
    if not result.get('ok'):
        raise SendError(result.get('error') or 'Typing into the session failed.')
    return result
