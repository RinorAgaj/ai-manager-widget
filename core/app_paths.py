"""Per-user runtime locations for AI Manager.

Runtime state (usage cache, job database, logs, helper copies) lives under
%LOCALAPPDATA%\\AIManagerPublic outside the source tree
or a PyInstaller extraction directory. Native provider directories stay
where the providers keep them.
"""
import os
import sys
from pathlib import Path

APP_DIR_NAME = 'AIManagerPublic'


def data_dir() -> Path:
    override = os.environ.get('AIM_PUBLIC_DATA_DIR')
    if override:
        root = Path(override)
    else:
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        root = Path(base) / APP_DIR_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def sub_dir(name: str) -> Path:
    path = data_dir() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def claude_usage_dir() -> Path:
    return claude_dir('claude-usage')


def claude_dir(name):
    from core.config import CLAUDE_KEY, ACCOUNTS
    import hashlib
    key = hashlib.sha256((CLAUDE_KEY + ACCOUNTS.get(CLAUDE_KEY, {}).get('home','')).encode()).hexdigest()[:24]
    return sub_dir('integrations/' + key + '/' + name)


def helpers_dir() -> Path:
    return sub_dir('helpers')


def launch_dir() -> Path:
    """Private, short-lived launch specs (prompts) and exit records."""
    return sub_dir('launch')


def logs_dir() -> Path:
    return sub_dir('logs')


def backups_dir() -> Path:
    return sub_dir('backups')


def notes_dir() -> Path:
    """Portable notes root; explicit overrides also isolate tests and self-test."""
    override = os.environ.get('AIM_PUBLIC_NOTES_DIR')
    if not override:
        from core.config import load_settings
        override = (load_settings().get('paths') or {}).get('notes_dir')
    if override:
        root = Path(override)
    else:
        root = data_dir() / 'Notes'
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def resource_path(*parts: str) -> Path:
    """Bundled read-only resource (repo checkout or PyInstaller bundle)."""
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    return base.joinpath(*parts)


def isolated_settings(factory, org, application):
    if os.environ.get('AIM_PUBLIC_QA') == '1':
        return factory(str(data_dir() / (application + '.ini')), factory.Format.IniFormat)
    return factory(org, application)
