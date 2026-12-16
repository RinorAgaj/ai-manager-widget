"""All tests use synthetic homes, isolated settings, and disabled external I/O."""
import builtins
import io
import os
from pathlib import Path
import sqlite3
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    from core import config, session_safety, session_activity
    accounts = []
    for key in ('CLAUDE', 'SAMPLE', 'STUDIO', 'LAB','CODEX'):
        home = tmp_path / ('claude-config' if key == 'CLAUDE' else key)
        home.mkdir()
        a = config.make_account('claude' if key == 'CLAUDE' else 'codex',key.title(),str(home))
        accounts.append(dict(a, id=key))
    settings = dict(config.DEFAULT_SETTINGS, accounts=accounts)
    config.apply_path_overrides(settings)
    config.ACTIVE_CODEX_PROFILES.remove('CODEX')
    config.ACTIVE_ACCOUNTS.remove('CODEX')
    config.SESSION_ACCOUNTS.remove('CODEX')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'CODEX'))
    # AI Manager state and Claude config are synthetic per test as well.
    monkeypatch.setenv('AIM_PUBLIC_DATA_DIR', str(tmp_path / 'aimanager-data'))
    monkeypatch.setenv('AIM_PUBLIC_NOTES_DIR', str(tmp_path / 'Notes'))
    monkeypatch.setenv('AIM_PUBLIC_NOTES_METADATA', str(tmp_path / 'notes-metadata.json'))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude-config'))
    (tmp_path / 'claude-config' / 'projects').mkdir(parents=True)
    config.save_settings(settings)
    from core import codex_usage, claude_usage

    class ForbiddenAppServer:
        def __init__(self, *a, **k):
            raise AssertionError('Real codex app-server is forbidden in tests')
    monkeypatch.setattr(codex_usage, 'AppServerSession', ForbiddenAppServer)
    monkeypatch.setattr(codex_usage.read_profile, '__defaults__', (ForbiddenAppServer,))
    monkeypatch.setattr(codex_usage.list_models, '__defaults__', (ForbiddenAppServer,))
    monkeypatch.setattr(claude_usage, 'auth_status', lambda *a, **k: {'ok': False, 'error': 'disabled in tests'})
    session_activity._CACHE.clear()

    # No HTTP client is part of AI Manager anymore; provider access goes only
    # through the native CLIs, which are replaced by fakes in these tests.

    # A production activity gate is replaced only for synthetic pytest homes.
    def fixture_idle(homes, paths=()):
        for home in homes:
            assert Path(home).resolve().is_relative_to(tmp_path.resolve()) or 'Temp' in str(home)
    monkeypatch.setattr(session_safety, 'assert_idle', fixture_idle)

    real_user = Path(os.environ.get('USERPROFILE', 'C:/Users/example')).resolve()
    live_roots = [real_user / name for name in ('.codex', '.codex-sample', '.codex-lab', '.codex-studio',
                                                '.claude', '.claude.json')]
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    def guard(value):
        if isinstance(value, (str, os.PathLike)):
            text = str(value)
            if text.startswith('file:'):
                from urllib.parse import unquote, urlparse
                text = unquote(urlparse(text).path).lstrip('/')
            path = Path(text).resolve()
            assert not any(path == root or path.is_relative_to(root) for root in live_roots), 'Live home access blocked'
    original_open, original_io_open, original_os_open = builtins.open, io.open, os.open
    original_connect = sqlite3.connect
    def guarded_open(file, *args, **kwargs):
        guard(file)
        return original_open(file, *args, **kwargs)
    def guarded_io(file, *args, **kwargs):
        guard(file)
        return original_io_open(file, *args, **kwargs)
    def guarded_os(file, *args, **kwargs):
        guard(file)
        return original_os_open(file, *args, **kwargs)
    def guarded_db(database, *args, **kwargs):
        guard(database)
        return original_connect(database, *args, **kwargs)
    monkeypatch.setattr(builtins, 'open', guarded_open)
    monkeypatch.setattr(io, 'open', guarded_io)
    monkeypatch.setattr(os, 'open', guarded_os)
    monkeypatch.setattr(sqlite3, 'connect', guarded_db)

    from PyQt6.QtCore import QSettings
    from ui import floating_pill, windows_desktop_host, session_widget, main_window, notes_page, quick_notes
    settings_root = tmp_path / 'settings'
    settings_root.mkdir()
    def settings(organization, application):
        return QSettings(str(settings_root / (application + '.ini')), QSettings.Format.IniFormat)
    from ui import session_queue
    for module in (session_queue, floating_pill, session_widget, main_window, notes_page, quick_notes):
        monkeypatch.setattr(module, 'QSettings', settings)
    monkeypatch.setattr(floating_pill, '_desk', None)
    monkeypatch.setattr(windows_desktop_host, '_is_win', False)
    yield
    config.apply_path_overrides(config.DEFAULT_SETTINGS)


@pytest.fixture(scope='session')
def qapp():
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def homes(tmp_path):
    from core.config import PROFILES
    return Path(PROFILES['SAMPLE'].home_dir), Path(PROFILES['LAB'].home_dir)
