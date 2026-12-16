"""`AIManagerPublic.exe --self-test <report.json> [seconds]`: verify a packaged build.

Starts the real UI, waits, then records usage states, session counts, helper
resolution and screenshots next to the report, and exits without prompts.
Reads provider metadata only; never schedules or launches anything.
"""
import json
import sys
import time
from pathlib import Path

from PyQt6.QtCore import QTimer


def run(window, app, report_path: Path, wait: float):
    from core import app_paths, launch, cli_resolver
    from core.keep_active import HELPER_NAME
    from core.claude_usage import BRIDGE_NAME
    from ui.main_window import PAGES
    started = time.time()
    built_at_start = sorted(window._built)        # pages are built lazily: none before they are needed

    def finish():
        shots = report_path.parent
        from ui.setup import Setup
        wizard = Setup(detect=False)
        wizard.show()
        for index in range(5):
            wizard.move_to(index)
            app.processEvents()
            wizard.grab().save(str(shots / f'setup_{index}.png'))
        wizard.reject()
        for i, (key, _label) in enumerate(PAGES):
            window.nav.setCurrentRow(i)
            app.processEvents()
            window.grab().save(str(shots / f'page_{i}_{key}.png'))
            if key == 'notes':
                original_size = window.size()
                window.resize(1600, 1000)
                app.processEvents()
                window.grab().save(str(shots / 'notes_wide.png'))
                window.resize(900, 600)
                app.processEvents()
                window.grab().save(str(shots / 'notes_small.png'))
                window.resize(original_size)
        window.nav.setCurrentRow(0)
        deadline = time.time() + 30                 # the Sessions scan starts when that page is first shown
        while not window.session_widget._loaded_once and time.time() < deadline:
            app.processEvents()
            time.sleep(0.05)
        window.pill.grab().save(str(shots / 'widget.png'))
        try:
            quick_notes = _quick_notes(window, app, shots)
        except Exception as error:  # noqa: BLE001
            quick_notes = {'error': str(error)}
        try:
            session_queue = _session_queue(window, app, shots)
        except Exception as error:  # noqa: BLE001
            session_queue = {'error': str(error)}
        try:
            notifications = _notifications(window, app, shots)
        except Exception as error:  # noqa: BLE001
            notifications = {'error': str(error)}
        host = launch.install_host()
        helpers = app_paths.helpers_dir()
        report = {
            'frozen': bool(getattr(sys, 'frozen', False)),
            'executable': sys.executable,
            'bundle_dir': str(app_paths.resource_path()),
            'helpers_dir': str(helpers),
            'launch_host_installed_outside_bundle': host.exists() and not str(host).startswith(str(app_paths.resource_path())),
            'bundled_resources': {name: app_paths.resource_path('helpers', name).exists()
                                  for name in (BRIDGE_NAME, 'launch_host.ps1', HELPER_NAME)},
            'usage': {k: {'source': d.source, 'online': d.is_online, 'stale': d.is_stale,
                          'primary_used': d.five_hour_used_percent if d.has_primary_window else None,
                          'secondary_used': d.weekly_used_percent if d.has_secondary_window else None,
                          'status': d.status_message} for k, d in window.usage.latest.items()},
            'sessions': len(window.session_widget.all_sessions),
            'notes': {'root': str(window.notes.store.root),
                      'count': len(window.notes.store.notes),
                      'page_present': 'notes' in window.pages,
                      'watcher_active': str(window.notes.store.root) in window.notes._watcher.directories()},
            'claude_sessions': sum(s.provider == 'claude' for s in window.session_widget.all_sessions),
            'session_errors': window.session_widget.error_label.text(),
            'widget': {'mode': window.pill.display_mode(), 'visible': window.pill.isVisible(),
                       'pos': [window.pill.pos().x(), window.pill.pos().y()],
                       'size': [window.pill.width(), window.pill.height()],
                       'strip_label_width': window.pill.strip_label.width(),
                       'strip_text_fits': _strip_text_fits(window.pill)},
            'quick_notes': quick_notes,
            'session_queue': session_queue,
            'notifications': notifications,
            'pages_built_at_start': built_at_start,
            'keep_active_available': window.automation.keep.available()[0],
            'elapsed_s': round(time.time() - started, 1),
        }
        try:
            report['claude_exe'] = cli_resolver.claude_exe()
            report['codex'] = cli_resolver.codex_argv([])
        except Exception as error:  # noqa: BLE001
            report['resolve_error'] = str(error)
        try:
            report['layering'] = _layering(window, app)
        except Exception as error:  # noqa: BLE001
            report['layering'] = {'error': str(error)}
        report['errors'] = (app_paths.logs_dir() / 'errors.log').exists()
        report['scale'] = window.devicePixelRatioF()
        report_path.write_text(json.dumps(report, indent=2), encoding='utf-8')
        window._force_exit = True
        window.session_widget.begin_shutdown()
        window.usage.begin_shutdown()
        window.automation.begin_shutdown()
        window._quit_timer = QTimer(window)
        window._quit_timer.timeout.connect(window._finish_quit)
        window._quit_timer.start(100)

    window.show_window()
    QTimer.singleShot(int(wait * 1000), finish)


# Keep / message texts the widget strip must show in full next to its buttons.
STRIP_SAMPLES = ('Keep ON · Msg 5m', 'Keep ON · Msg 23h 59m', 'Keep OFF · Msg 23h 59m',
                 'Keep paused · Msg 23h 59m')


def _notifications(window, app, shots):
    """The widget's notifications box (read-only: the real list is shown, never changed)."""
    from ui.notifications_popup import NotificationsPopup
    unread = window.notifications.unread()
    popup = NotificationsPopup(window.notifications)
    popup.rebuild()
    popup.resize(popup.width(), popup.height())
    popup.grab().save(str(shots / 'notifications.png'))
    popup.deleteLater()
    return {'entries': len(window.notifications.items), 'unread': unread,
            'bell_dot_matches': window.pill.bell_button.unread() == unread,
            'buttons': [window.pill.open_tx_button.text(), window.pill.open_term_button.text()]}


def _session_queue(window, app, shots):
    """Session Queue page, its window and the schedule dialog (read-only: nothing is scheduled)."""
    from ui.session_queue import ScheduleMessageDialog

    def settle(seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            app.processEvents()
            time.sleep(0.02)
    panel = window.queue_panel
    window.go_to('queue')
    window.show_window()
    panel.refresh()
    deadline = time.time() + 20
    while not panel.loaded_at and time.time() < deadline:
        settle(0.1)
    settle()
    window.grab().save(str(shots / 'session_queue.png'))
    result = {'online': len(panel.online), 'recent': len(panel.recent), 'errors': panel.errors,
              'online_sessions': [f'{s.account_label} · {s.status or "open"} · {s.host}' for s in panel.online]}
    target = (panel.online or panel.recent or [None])[0]
    if target is not None:
        dialog = ScheduleMessageDialog(target, window.automation, window.usage, panel)
        dialog.show()
        deadline = time.time() + 10
        while dialog.details is None and time.time() < deadline:
            settle(0.1)
        settle()
        dialog.grab().save(str(shots / 'schedule_dialog.png'))
        result['dialog'] = {'details_loaded': dialog.details is not None, 'how': dialog.how.text(),
                            'last_user_shown': bool(dialog.you.text.text().strip('—')),
                            'last_reply_shown': bool(dialog.reply.text.text().strip('—'))}
        dialog.reject()
        dialog.deleteLater()
    window.hide()
    settle()
    window.queue_window.open()
    window.queue_window.panel.refresh()
    deadline = time.time() + 20
    while not window.queue_window.panel.loaded_at and time.time() < deadline:
        settle(0.1)
    settle()
    window.queue_window.grab().save(str(shots / 'session_queue_window.png'))
    result['window_opens_from_tray'] = window.queue_window.isVisible()
    window.queue_window.close()
    window.show_window()
    window.go_to('overview')
    settle()
    return result


def _strip_text_fits(pill):
    metrics = pill.strip_label.fontMetrics()
    return {text: metrics.horizontalAdvance(text) <= pill.strip_label.width() for text in STRIP_SAMPLES}


def _quick_notes(window, app, shots):
    """Quick Notes lifecycle on the disposable self-test Notes root."""
    def settle():
        for _ in range(10):
            app.processEvents()
            time.sleep(0.02)
    quick, notes = window.quick_notes, window.notes
    result = {}
    window.hide()                                   # AI Manager back in the tray
    settle()
    window.open_quick_notes()
    settle()
    result['opens_from_tray'] = quick.isVisible() and quick.isAncestorOf(notes)
    quick.grab().save(str(shots / 'quick_notes.png'))
    notes.set_list_visible(True)
    settle()
    quick.grab().save(str(shots / 'quick_notes_list.png'))
    notes.set_list_visible(False)
    window.show_window()
    settle()
    result['closes_when_manager_opens'] = not quick.isVisible() and window.notes_host.isAncestorOf(notes)
    window.hide()
    settle()
    result['returns_when_manager_closes'] = quick.isVisible() and quick.isAncestorOf(notes)
    result['closed_by_user'] = (quick.close_by_user() and not quick.isVisible()
                                and window.notes_host.isAncestorOf(notes))
    window.show_window()
    settle()
    return result


def _window_at(x, y):
    import ctypes
    import os
    from ctypes import wintypes
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    root = user32.GetAncestor(hwnd, 2) if hwnd else None
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    klass = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(root, klass, 256)
    return {'hwnd': int(root or 0), 'ours': pid.value == os.getpid(), 'class': klass.value}


def _layering(window, app):
    """Native evidence: desktop parenting and coverage by a normal window."""
    from ui import windows_desktop_host as desk
    pill = window.pill
    hwnd = int(pill.winId())
    ratio = pill.devicePixelRatioF()
    center = pill.mapToGlobal(pill.rect().center())
    point = (center.x() * ratio, center.y() * ratio)
    result = {'mode': pill.display_mode(), 'attached_to_desktop_workerw': desk.is_attached_to_desktop(hwnd),
              'parent_class': desk._window_class(desk.get_parent(hwnd) or 0),
              'device_pixel_ratio': ratio, 'before_cover': _window_at(*point)}
    # Put a normal application window (AI Manager's own main window) over the
    # widget: in Desktop mode the widget must be covered by it.
    saved = window.geometry()
    window.setGeometry(pill.geometry().adjusted(-40, -40, 40, 40))
    window.raise_()
    window.activateWindow()
    for _ in range(20):
        app.processEvents()
        time.sleep(0.02)
    top = _window_at(*point)
    result['with_normal_window_over_it'] = top
    result['widget_visible_at_center_desktop_mode'] = top['ours'] and top['hwnd'] == hwnd
    result['covering_window_is_topmost'] = _is_topmost(top['hwnd'])
    window.setGeometry(saved)
    window.hide()
    # Explicit Always-On-Top mode must be above normal windows; then restore.
    from ui.floating_pill import MODE_DESKTOP, MODE_TOPMOST
    original = pill.display_mode()
    pill.set_display_mode(MODE_TOPMOST)
    for _ in range(20):
        app.processEvents()
        time.sleep(0.02)
    top_mode = _window_at(*point)
    result['widget_visible_at_center_topmost_mode'] = top_mode['ours']
    pill.set_display_mode(original if original in (MODE_DESKTOP, MODE_TOPMOST) else MODE_DESKTOP)
    for _ in range(10):
        app.processEvents()
        time.sleep(0.02)
    result['mode_restored'] = pill.display_mode() == original
    result['widget_position_unchanged'] = [pill.pos().x(), pill.pos().y()]
    return result


def _is_topmost(hwnd):
    import ctypes
    return bool(ctypes.windll.user32.GetWindowLongW(hwnd, -20) & 0x8) if hwnd else False
