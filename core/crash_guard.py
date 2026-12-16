"""Keep AI Manager alive when a UI callback raises.

With the default sys.excepthook, PyQt6 aborts the whole process when a Python
exception escapes a Qt slot or event handler. In 4.2.1 one note whose code
block had no language took the tray, widget, Keep Active and every scheduled
job down with it. The hook below logs the traceback to
%LOCALAPPDATA%\\AIManagerPublic\\logs\\errors.log and reports one status line
instead; the failed action simply does not complete.
"""
import sys
import threading
import time
import traceback

from core import app_paths

LOG_LIMIT = 1_000_000  # bytes; the previous log is kept as errors.log.1
_notify = None


def log_path():
    return app_paths.logs_dir() / 'errors.log'


def set_notifier(callback) -> None:
    """callback(message) runs on the GUI thread only."""
    global _notify
    _notify = callback


def handle(kind, value, tb) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, value, tb)
        return
    text = ''.join(traceback.format_exception(kind, value, tb))
    path = None
    try:
        path = log_path()
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            path.replace(path.with_name(path.name + '.1'))
        with path.open('a', encoding='utf-8') as log:
            log.write(f'--- {time.strftime("%Y-%m-%d %H:%M:%S")} {threading.current_thread().name}\n{text}\n')
    except OSError:
        pass
    if sys.stderr is not None:  # None in the windowed executable
        try:
            sys.stderr.write(text)
        except (OSError, ValueError):
            pass
    if _notify is not None and threading.current_thread() is threading.main_thread():
        try:
            where = f' Details: {path}' if path else ''
            _notify(f'Unexpected error ({kind.__name__}: {value}). AI Manager kept running.{where}')
        except Exception:  # noqa: BLE001 - the reporter itself must never raise
            pass


def install() -> None:
    sys.excepthook = handle
