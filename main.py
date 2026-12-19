import sys
import os
from pathlib import Path

# Ensure the project directory is in sys.path
sys.dont_write_bytecode = True
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Short-lived helper mode: type a scheduled message into one terminal
# session's console (core/console_input.py). Checked before Qt is imported,
# so the helper starts fast and small: no UI, no single-instance lock.
if __name__ == '__main__' and len(sys.argv) >= 3 and sys.argv[1] == '--console-send':
    from core import console_input
    sys.exit(console_input.child_main(sys.argv[2]))

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402
from PyQt6.QtGui import QFont  # noqa: E402

from core.config import APP_NAME, APP_VERSION, apply_path_overrides
from core import single_instance


def _message(text, icon=QMessageBox.Icon.Information, buttons=QMessageBox.StandardButton.Ok):
    box = QMessageBox()
    box.setWindowTitle(APP_NAME)
    box.setText(text)
    box.setIcon(icon)
    box.setStandardButtons(buttons)
    return box.exec()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName("AIManagerPublic")
    # Tray + widget own the lifetime: hiding the window must not quit.
    app.setQuitOnLastWindowClosed(False)

    testing = '--self-test' in sys.argv
    if testing:
        import tempfile
        sandbox = tempfile.TemporaryDirectory(prefix='aim-qa-')
        for name in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'AIM_PUBLIC_DATA_DIR',
                     'CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ[name] = sandbox.name
        os.environ['AIM_PUBLIC_QA'] = '1'
        os.environ['PATH'] = os.environ.get('SystemRoot',r'C:\Windows') + r'\System32'
    elif single_instance.acquire() != single_instance.PRIMARY:
        _message("AI Manager + Widget is already running. Check the system tray.")
        return

    from core import config
    target = next((x[7:] for x in sys.argv if x.startswith('--page=')), '')
    try:
        settings = config.load_settings()
        if not testing and not settings['configured']:
            from ui.setup import Setup
            wizard = Setup()
            if not wizard.exec():
                single_instance.release_instance()
                return
            target = wizard.finish.currentData()
        apply_path_overrides()
    except (KeyError, TypeError, ValueError, OSError) as error:
        _message(f'Could not open settings. The file was preserved.\n{error}', QMessageBox.Icon.Warning)
        single_instance.release_instance()
        return
    # A bug in one feature must not abort the process (tray, widget, Keep
    # Active, scheduled jobs). See core/crash_guard.py.
    from core import crash_guard
    crash_guard.install()
    font = QFont("Segoe UI", 10)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    app.setFont(font)

    # The packaged self-test gets a disposable Notes root before MainWindow
    # creates its NotesStore. No test fixture ever enters the user's Desktop.
    notes_test_root = None
    if '--self-test' in sys.argv:
        import tempfile
        notes_test_root = tempfile.TemporaryDirectory(prefix='ai-manager-notes-selftest-')
        os.environ['AIM_PUBLIC_NOTES_DIR'] = notes_test_root.name
        os.environ['AIM_PUBLIC_NOTES_METADATA'] = str(Path(notes_test_root.name) /
                                                    '.selftest-notes-metadata.json')
        sample = Path(notes_test_root.name) / 'Workspace'
        sample.mkdir()
        for name, content in {
            'Writing ideas.md': 'Short ideas for a future article.\n\n- A clear introduction\n- A concrete example\n',
            'Project checklist.md': '# Project checklist\n\n- [x] Gather requirements\n- [ ] Review the result\n',
            'Meeting notes.txt': 'Agenda and decisions from a working session.\n\nFollow up on the next draft.\n',
            'Quick reference.md': '# Quick reference\n\nA few useful links and commands for daily work.\n',
        }.items():
            (sample / name).write_text(content, encoding='utf-8')
        (sample / 'Markdown preview.md').write_text(
            '# Markdown preview\n\nA note with **bold text**, *emphasis*, and `inline code`.\n\n'
            '## Checklist\n\n- [x] File-backed notes\n- [ ] Verify external edits\n\n'
            '```python\nprint("Hello from Notes")\n```\n\n```\nA fence without a language\n```\n\n'
            '> Source text stays on disk.\n', encoding='utf-8')

    from ui.main_window import MainWindow, load_app_icon
    app.setWindowIcon(load_app_icon())
    window = MainWindow()
    crash_guard.set_notifier(window.report_unexpected_error)
    if notes_test_root:
        window.notes.select_note('Workspace/Markdown preview.md')
    # Tray-first startup: tray icon + desktop widget; the window opens on demand
    # (tray, widget double-click) or with --show.
    if '--self-test' in sys.argv:
        from ui import self_test
        args = sys.argv[sys.argv.index('--self-test') + 1:]
        report = Path(args[0]) if args else Path.cwd() / 'aimanager-selftest.json'
        report.parent.mkdir(parents=True, exist_ok=True)
        self_test.run(window, app, report, float(args[1]) if len(args) > 1 else 15)
    elif target == 'widget':
        window.pill.set_pill_visible(True)
    elif target in ('agents', 'overview'):
        window.go_to(target)
        window.show_window()
    elif '--show' in sys.argv and '--startup' not in sys.argv:
        window.show_window()
    # --startup (Windows sign-in): tray + widget only, saved widget mode/position.
    code = app.exec()
    window.automation.store.close()
    single_instance.release_instance()
    if getattr(window, 'restart_page', ''):
        from PyQt6.QtCore import QProcess
        args = [] if getattr(sys, 'frozen', False) else [str(Path(__file__).resolve())]
        QProcess.startDetached(sys.executable, args + ['--page=' + window.restart_page])
    sys.exit(code)


if __name__ == "__main__":
    main()
