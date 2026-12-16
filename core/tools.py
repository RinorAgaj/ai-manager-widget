"""Optional tools. No shell command parsing, token extraction or model probes."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

from core import app_paths, cli_resolver as cli
from core.config import PROVIDERS
from core.environment import clean, account_env

PACKAGES = {'codex': 'OpenAI.Codex', 'claude': 'Anthropic.ClaudeCode', 'agy': 'Google.AntigravityCLI',
            'node': 'OpenJS.NodeJS.LTS', 'git': 'Git.Git', 'gh': 'GitHub.cli', 'autohotkey': 'AutoHotkey.AutoHotkey',
            'jq': 'jqlang.jq', 'gemini': '@google/gemini-cli'}
LABELS = {**{p: x[0] for p, x in PROVIDERS.items()}, 'git': 'Git', 'gh': 'GitHub CLI', 'node': 'Node.js',
          'autohotkey': 'AutoHotkey v2', 'jq': 'jq'}
CAPABILITIES = [
    ('Codex', 'Local', 'ID', 'Yes', 'Yes', 'Metadata', 'Yes', 'Yes'),
    ('Claude', 'Local', 'ID', 'Yes', 'Yes', 'Bridge', 'Yes', 'Yes'),
    ('Gemini', 'CLI list', 'By version', 'No', 'No', '—', 'No', 'No'),
    ('Antigravity', 'Last per folder', 'ID', 'No', 'No', '—', 'No', 'No'),
    ('Custom', '—', '—', 'No', 'No', '—', 'No', 'No'),
]
HEADERS = ['Tool', 'Discovery', 'Resume', 'Live', 'Fork', 'Limits / reset', 'Replies', 'Primer']
HIDDEN = 0x08000000
REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}')


def gemini_uuid(paths):
    help_text = output(command('gemini', paths) + ['--help'])
    return bool(re.search(r'--resume[^\n]*(?:uuid|session id)', help_text, re.I))


def selected(exe):
    path = Path(exe)
    if not path.is_absolute() or path.suffix.lower() != '.exe' or not path.is_file():
        raise ValueError('Select an existing Windows executable (.exe).')
    return str(path)


def command(key, paths):
    if paths.get(key + '_exe'):
        return [selected(paths[key + '_exe'])]
    if key == 'custom':
        raise ValueError('Select an executable in the named agent.')
    if key == 'claude':
        return [cli.claude_exe()]
    if key == 'codex':
        return cli.codex_argv([])
    if key == 'autohotkey':
        return [cli.autohotkey_exe()]
    direct = shutil.which(key + '.exe', path=os.environ.get('PATH',''))
    if direct:
        return [str(Path(direct).absolute())]
    if key == 'gemini':
        script = cli._npm_dir() / 'node_modules/@google/gemini-cli/dist/index.js'
        if script.is_file():
            return command('node', paths) + [str(script)]
    pf = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
    local = Path(os.environ.get('LOCALAPPDATA', Path.home()))
    for root in (local / 'Microsoft/WinGet/Links', local / 'agy/bin', pf / 'nodejs', pf / 'Git/cmd', pf / 'GitHub CLI'):
        if (root / (key + '.exe')).is_file():
            return [str(root / (key + '.exe'))]
    raise ValueError('Missing. Install or browse for the executable.')


def output(argv, env=None, timeout=15):
    p = subprocess.run(argv, env=env or clean(), cwd=app_paths.data_dir(), stdin=subprocess.DEVNULL,
                       capture_output=True, encoding='utf-8', errors='replace', creationflags=HIDDEN, timeout=timeout)
    if p.returncode:
        raise ValueError('Command failed. Check the installation, network and native sign-in, then retry.')
    return p.stdout.strip()


def detect(key, paths):
    try:
        argv = command(key, paths)
        if key == 'autohotkey':
            import ctypes
            api = ctypes.WinDLL('version')
            data = ctypes.create_string_buffer(api.GetFileVersionInfoSizeW(argv[0], None))
            ptr = ctypes.c_void_p()
            if not (api.GetFileVersionInfoW(argv[0], 0, len(data), data)
                    and api.VerQueryValueW(data, '\\', ctypes.byref(ptr), ctypes.byref(ctypes.c_uint()))):
                raise ValueError('Could not verify AutoHotkey v2.')
            ms = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint))[2]
            if ms >> 16 != 2:
                raise ValueError('AutoHotkey v2 required.')
            version = f'2.{ms & 65535}.x'
        elif key == 'gemini' and len(argv) == 2:
            version = json.loads((Path(argv[1]).parents[1] / 'package.json').read_text('utf8'))['version']
        else:
            match = re.search(r'\d+\.\d+(?:\.\d+)*', output(argv + ['--version'], timeout=8))
            if not match:
                raise ValueError('Version unavailable. Check the selected tool.')
            version = match[0]
        return True, version
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, cli.ResolveError) as e:
        return False, str(e) if isinstance(e, (ValueError, cli.ResolveError)) else 'Unavailable. Recheck or browse.'


def install_command(key, paths, repair=False):
    package = PACKAGES[key]
    if key == 'gemini':
        node = command('node', paths)[0]
        npm = Path(node).parent / 'node_modules/npm/bin/npm-cli.js'
        if not npm.is_file():
            raise ValueError('Install Node.js LTS with npm first.')
        return [node, str(npm), 'install', '--global', '--registry=https://registry.npmjs.org/',
                '--ignore-scripts', '--no-audit', '--no-fund', package]
    return command('winget', {}) + ['install', '--exact', '--id', package, '--source', 'winget',
                                    '--accept-source-agreements', '--disable-interactivity'] + (['--force'] if repair else [])


def login(account, paths):
    key = account['provider']
    cmd = command(key, paths) + {'codex': ['login'], 'claude': ['auth', 'login'],
                                 'gh': ['auth', 'login', '--hostname', 'github.com', '--web', '--git-protocol',
                                        'https', '--skip-ssh-key']}.get(key, [])
    env = account_env(account)
    if key in ('claude','codex'):
        Path(account['home']).mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(cmd, cwd=app_paths.data_dir(), env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)


def status(account, paths):
    key = account['provider']
    if key in ('gemini','agy'):
        return 'Open the native tool to verify Google sign-in. No silent account check is available.'
    if key == 'custom':
        return 'Custom agent. Use Validate & preview in Agent Control.'
    args = ['login', 'status'] if key == 'codex' else ['auth','status','--json']
    result = output(command(key, paths) + args, account_env(account))
    if key == 'claude' and not json.loads(result).get('loggedIn'):
        return 'Signed out'
    return 'Native sign-in confirmed. No prompt sent.'


def github(paths, repos=False):
    cmd = command('gh', paths) + ['api', '--hostname', 'github.com']
    user = output(cmd + ['user','--jq','.login'])
    if not re.fullmatch(r'[A-Za-z0-9-]{1,39}', user):
        raise ValueError('Sign in again with GitHub CLI.')
    if not repos:
        return user, []
    lines = output(cmd + ['user/repos?per_page=100&sort=updated','--paginate','--jq','.[].full_name'], timeout=60)
    return user, [v for v in lines.splitlines() if REPO.fullmatch(v)]


def clone_command(paths, repo, dest):
    dest = Path(dest)
    if not REPO.fullmatch(repo) or repo.split('/')[1] in ('.','..'):
        raise ValueError('Select a repository from the list.')
    if not dest.is_absolute() or not dest.parent.is_dir() or os.path.lexists(dest):
        raise ValueError('Choose a new folder in an existing location. Existing folders are protected.')
    git = command('git', paths)
    env = clean()
    env.update(GH_HOST='github.com', GH_PROMPT_DISABLED='1', GIT_TERMINAL_PROMPT='0',
               PATH=str(Path(git[0]).parent) + os.pathsep + env.get('PATH',''))
    # Clone beside the target. Rename on Windows fails if someone creates it during the download.
    tmp = dest.parent / ('.aim-clone-' + uuid.uuid4().hex)
    return command('gh', paths) + ['repo','clone',repo,str(tmp)], env, tmp
