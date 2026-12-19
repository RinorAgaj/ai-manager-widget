import json
from dataclasses import dataclass

from pathlib import Path
import hashlib
import re
import uuid

APP_NAME = 'AI Manager + Widget'
APP_VERSION = '5.0.0'
DEFAULT_POLL_INTERVAL_SECONDS = 300
PROVIDER_CODEX, PROVIDER_CLAUDE = 'codex', 'claude'
CLAUDE_COLOR, CODEX_PROVIDER_COLOR = '#ff9e3d', '#7aa2f7'
PROVIDERS = {
    'codex': ('OpenAI Codex', '#7aa2f7', '.codex'),
    'claude': ('Claude Code', '#ff9e3d', '.claude'),
    'gemini': ('Google Gemini CLI', '#89dceb', ''),
    'agy': ('Google Antigravity CLI', '#a6e3a1', ''),
    'custom': ('Custom command', '#cba6f7', ''),
}
DEFAULT_SETTINGS = {
    'version': 1, 'configured': False, 'accounts': [], 'agents': [], 'projects': [],
    'default_project': '', 'paths': {}, 'widget_rows': None, 'notifications': True,
    'quick_actions': ['editor', 'terminal', 'notes', 'queue', 'bell'],
    'usage': {'codex_poll_seconds': DEFAULT_POLL_INTERVAL_SECONDS},
    'recent_directories': [], 'prompt_presets': ['Continue'], 'primer': {},
    'continue_offset_min': 3, 'default_minutes': 60,
}


@dataclass
class ProfileConfig:
    key: str
    display_name: str
    home_dir: str
    color: str


PROFILES = {}  # only Codex homes can be indexed, repaired or copied
ACCOUNTS = {}
ACTIVE_CODEX_PROFILES = []
ACTIVE_ACCOUNTS = []
SESSION_ACCOUNTS = []
CLAUDE_KEY = 'CLAUDE'


def uid():
    return uuid.uuid4().hex


def profile_display_name(key):
    return ACCOUNTS.get(key, {}).get('name', str(key or 'No account'))


def provider_of(key):
    return ACCOUNTS.get(key, {}).get('provider')


def account_color(key):
    return ACCOUNTS.get(key, {}).get('color', '#cdd6f4')


def make_account(provider, name='', home=''):
    label, color, folder = PROVIDERS[provider]
    return dict(id=uid(), provider=provider, color=color, name=name or label, enabled=True,
                home=(home or str(Path.home() / folder)) if folder else '')


def find(settings, kind, key):
    return next((i for i in settings[kind] if i['id'] == key), None)


def validate(settings):
    if settings.get('version') != 1:
        raise ValueError('Unsupported configuration version. Original settings preserved.')
    seen, homes, providers = set(), set(), set()
    for group in ('accounts', 'projects', 'agents'):
        for item in settings[group]:
            key = item['id']
            if not re.fullmatch('[a-zA-Z0-9_-]{1,64}', key) or key in seen or not item['name'].strip():
                raise ValueError('Each entry needs a name and unique ID.')
            seen.add(key)
            if group == 'accounts':
                p = item['provider']
                if p not in PROVIDERS or (p in providers and p not in ('codex', 'custom')):
                    raise ValueError('Use a supported provider with an isolated account.')
                providers.add(p)
                if not re.fullmatch('#[0-9a-fA-F]{6}', item['color']):
                    raise ValueError('Use a color like #89dceb.')
                if PROVIDERS[p][2]:
                    root = Path(item['home'])
                    if not root.is_absolute() or root.resolve() in homes or root.is_file():
                        raise ValueError('Choose a different absolute profile directory for each account.')
                    homes.add(root.resolve())
            if group == 'projects' and not Path(item['path']).is_absolute():
                raise ValueError('Choose an absolute project folder.')
            if group == 'agents':
                if not find(settings, 'accounts', item['account']):
                    raise ValueError('Choose an account for ' + item['name'])
                if item.get('project') and not find(settings, 'projects', item['project']):
                    raise ValueError('Choose an existing project for ' + item['name'])
                args = item.get('args', [])
                if not isinstance(args, list) or not all(isinstance(v, str) and '\0' not in v for v in args):
                    raise ValueError('Use a list of arguments.')
                for arg in args:
                    if any(v not in ('project','model','prompt','effort') for v in re.findall(r'{([^{}]+)}', arg)):
                        raise ValueError('Use {project}, {model}, {effort} or {prompt}.')
                exe = item.get('exe')
                if exe and (not Path(exe).is_absolute() or not exe.lower().endswith('.exe')):
                    raise ValueError('Choose a local .exe file.')


def fingerprint(settings, account, agent='', project=''):
    """Bind sealed jobs to their destination without depending on order or display names."""
    if not account:
        raise ValueError('Missing destination.')
    data = []
    for group, key in [('accounts', account), ('agents', agent), ('projects', project)]:
        if key:
            obj = find(settings, group, key)
            if not obj or not obj.get('enabled', True):
                raise ValueError('A job destination is missing or disabled.')
            data.append({k: v for k, v in obj.items() if k not in ('name', 'color', 'default_agent', 'preset')})
    provider = data[0]['provider']
    data.append([settings['paths'].get(provider + '_exe'), settings['paths'].get('node_exe')
                 if provider in ('codex', 'gemini') else None])
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _settings_path():
    from core.app_paths import data_dir
    return data_dir() / 'config.json'


def load_settings() -> dict:
    import copy
    settings = copy.deepcopy(DEFAULT_SETTINGS)
    try:
        data = json.loads(_settings_path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return settings
    if not isinstance(data, dict) or data.get('version') != 1:
        raise ValueError('Unrecognized settings. Original file preserved.')
    for key, value in data.items():
        if isinstance(settings.get(key), dict) and isinstance(value, dict):
            settings[key].update(value)
        else:
            settings[key] = value
    return settings


def save_settings(settings: dict) -> None:
    from core.fs_util import atomic_write_text
    validate(settings)
    atomic_write_text(_settings_path(), json.dumps(settings, indent=2))


def update_settings(change) -> dict:
    """Read the file fresh, apply `change(settings)`, write it back.

    Pages used to keep their own copy and save all of it, so one page could
    silently undo another page's newer change (e.g. a primer model choice).
    Every UI write goes through here instead."""
    settings = load_settings()
    change(settings)
    save_settings(settings)
    return settings


def apply_path_overrides(settings=None):
    global CLAUDE_KEY
    settings = settings or load_settings()
    validate(settings)
    ACCOUNTS.clear()
    PROFILES.clear()
    for a in settings['accounts']:
        if not a.get('enabled', True):
            continue
        key = a['id']
        ACCOUNTS[key] = a
        if a['provider'] == 'codex':
            PROFILES[key] = ProfileConfig(key, a['name'], a['home'], a['color'])
        elif a['provider'] == 'claude':
            CLAUDE_KEY = key
    ACTIVE_ACCOUNTS[:] = ACCOUNTS
    ACTIVE_CODEX_PROFILES[:] = PROFILES
    SESSION_ACCOUNTS[:] = [k for k in ACCOUNTS if provider_of(k) in ('codex', 'claude')]
