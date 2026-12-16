"""Resolve the real provider executables without shell parsing.

npm installs `claude.cmd` / `codex.cmd` shims. Passing prompts through
cmd.exe (or through PowerShell 5.1 native-argument passing, which drops
embedded double quotes -- verified locally) corrupts literal text. AI Manager
therefore launches:
  Claude: the native claude.exe the shim points at
  Codex:  node.exe + @openai/codex/bin/codex.js (what codex.cmd runs)
with an argv list, so every prompt byte reaches the CLI unchanged.
Everything is overridable in config.json -> paths.
"""
import os
import platform
import re
import shutil
from pathlib import Path
from typing import List, Optional

from core.config import load_settings


class ResolveError(Exception):
    pass


def _setting(name: str) -> Optional[str]:
    try:
        value = (load_settings().get('paths') or {}).get(name)
    except Exception:
        value = None
    return value or None


def _npm_dir() -> Path:
    return Path(os.environ.get('APPDATA', str(Path.home() / 'AppData' / 'Roaming'))) / 'npm'


def claude_exe() -> str:
    override = _setting('claude_exe')
    if override and not Path(override).is_file():
        raise ResolveError('The selected Claude Code executable is missing.')
    candidates = [override] if override else []
    shim = shutil.which('claude.cmd') or shutil.which('claude')
    if shim and shim.lower().endswith('.cmd'):
        try:
            text = Path(shim).read_text(encoding='utf-8', errors='replace')
            match = re.search(r'"%dp0%\\([^"]+?\.exe)"', text)
            if match:
                candidates.append(str(Path(shim).parent / match.group(1)))
        except OSError:
            pass
    candidates += [str(_npm_dir() / 'node_modules/@anthropic-ai/claude-code/bin/claude.exe'),
                   str(Path.home() / '.local/bin/claude.exe')]
    exe = shutil.which('claude.exe')
    if exe:
        candidates.append(exe)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise ResolveError('Claude Code executable was not found. Set paths.claude_exe in Settings.')


def node_exe() -> str:
    override = _setting('node_exe')
    for candidate in (override, str(_npm_dir() / 'node.exe'), shutil.which('node.exe'), shutil.which('node')):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise ResolveError('node.exe was not found; Codex CLI cannot be started.')


def codex_js() -> str:
    override = _setting('codex_js')
    for candidate in (override, str(_npm_dir() / 'node_modules/@openai/codex/bin/codex.js')):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise ResolveError('Codex CLI (codex.js) was not found. Set paths.codex_js in Settings.')


def _codex_target():
    arm = platform.machine().lower() in ('arm64', 'aarch64')
    return ('codex-win32-arm64', 'aarch64-pc-windows-msvc') if arm else ('codex-win32-x64', 'x86_64-pc-windows-msvc')


def codex_package_root() -> Optional[Path]:
    root = _npm_dir() / 'node_modules' / '@openai' / 'codex'
    return root if root.is_dir() else None


def codex_native_exe() -> Optional[str]:
    """The native codex.exe that codex.js would start (no Node.js in between).

    On Windows codex.js only resolves this binary and spawns it with two
    environment variables (see codex_package_env); calling it directly saves
    a node.exe process on every usage poll, primer, queue and model list."""
    override = _setting('codex_exe')
    package, triple = _codex_target()
    openai = _npm_dir() / 'node_modules' / '@openai'
    tail = Path('vendor') / triple / 'bin' / 'codex.exe'
    if override:
        if Path(override).is_file():
            return override
        raise ResolveError('Selected Codex executable is missing.')
    direct = shutil.which('codex.exe')
    for candidate in (direct and Path(direct), openai / 'codex' / 'node_modules' / '@openai' / package / tail,
                      openai / package / tail, openai / 'codex' / tail):
        if candidate and candidate.is_file():
            return str(candidate)
    return None


def codex_package_env(env: dict) -> dict:
    """What codex.js adds to the environment before it starts codex.exe."""
    root = codex_package_root()
    if root is not None:
        env['CODEX_MANAGED_PACKAGE_ROOT'] = os.path.realpath(root)
        for name in ('CODEX_MANAGED_BY_BUN', 'CODEX_MANAGED_BY_PNPM', 'CODEX_MANAGED_BY_VITE_PLUS'):
            env.pop(name, None)
        env['CODEX_MANAGED_BY_NPM'] = '1'
    return env


def codex_argv(args: List[str]) -> List[str]:
    exe = codex_native_exe()
    if exe:
        return [exe] + list(args)
    return [node_exe(), codex_js()] + list(args)


def claude_argv(args: List[str]) -> List[str]:
    return [claude_exe()] + list(args)


def windows_powershell() -> str:
    root = os.environ.get('SystemRoot', r'C:\Windows')
    path = Path(root) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    if not path.is_file():
        raise ResolveError('Windows PowerShell was not found.')
    return str(path)


def autohotkey_exe() -> str:
    override = _setting('autohotkey_exe')
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    if override and not Path(override).is_file():
        raise ResolveError('Selected AutoHotkey executable missing.')
    for candidate in (override, str(Path(pf) / 'AutoHotkey/v2/AutoHotkey64.exe'),
                      str(Path(pf) / 'AutoHotkey/v2/AutoHotkey.exe'), shutil.which('AutoHotkey64.exe')):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise ResolveError('AutoHotkey v2 was not found; Keep Active needs its AHK helper.')


def vscode_exe() -> Optional[str]:
    override = _setting('vscode_exe')
    local = os.environ.get('LOCALAPPDATA', '')
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    pf86 = os.environ.get('ProgramFiles(x86)', '')
    # Resolve the real Code.exe so no
    # cmd.exe is involved (code.cmd lives in <install>\bin\code.cmd).
    if override and not Path(override).is_file():
        raise ResolveError('Selected editor missing.')
    candidates = [override]
    shim = shutil.which('code.cmd')
    if shim:
        candidates.append(str(Path(shim).parent.parent / 'Code.exe'))
    candidates += [str(Path(local) / 'Programs/Microsoft VS Code/Code.exe'), str(Path(pf) / 'Microsoft VS Code/Code.exe'),
                   str(Path(local) / 'Programs/Microsoft VS Code Insiders/Code - Insiders.exe'),
                   str(Path(pf) / 'Microsoft VS Code Insiders/Code - Insiders.exe')]
    if pf86:
        candidates += [str(Path(pf86) / 'Microsoft VS Code/Code.exe')]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    return None


def git_bash() -> Optional[str]:
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    env_path = os.environ.get('CLAUDE_CODE_GIT_BASH_PATH')
    git = _setting('git_exe')
    sibling = Path(git).parent.parent / 'bin/bash.exe' if git else None
    for candidate in (str(sibling) if sibling else env_path, str(Path(pf) / 'Git/bin/bash.exe'), shutil.which('bash.exe')):
        if candidate and Path(candidate).is_file() and 'system32' not in candidate.lower():
            return str(Path(candidate))
    return None
