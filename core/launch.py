"""Native agent launches: specification, validation, preflight and spawn.

Prefers documented CLI arguments (verified against the installed versions,
2026-09-23):
  Claude Code 2.1.280: `claude [--resume <id> [--fork-session]] [--model m]
      [--effort e] [--permission-mode m | --dangerously-skip-permissions] [prompt]`
  Codex CLI 0.156.0:   `codex [resume|fork <id>] [-m model]
      [-c model_reasoning_effort="e"] [-s ... -a ... |
      --dangerously-bypass-approvals-and-sandbox] [prompt]`
The prompt is always a single argv element: never interpolated into shell
code, never typed into a window, never placed on the clipboard.

A successful spawn means *Launched*. Lifecycle evidence (agent started with
pid X / exited with code Y) comes from the terminal host's record file; exit
code 0 means the CLI closed, not that the task was completed.
"""
import json
import os
import subprocess
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import List, Optional

from core import app_paths, cli_resolver, config, tools
from core.config import PROFILES, PROVIDER_CLAUDE, PROVIDER_CODEX, profile_display_name
from core.codex_usage import child_environment
from core.claude_usage import scrub_claude_session_env, billing_route_warnings, claude_config_dir
from core.fs_util import atomic_write_text, private_dir
from core.provider_policy import assert_session_matches, CrossProviderError

ACTIONS = ('new', 'resume', 'fork')
CLAUDE_MODELS = ('default', 'fable', 'opus', 'sonnet', 'haiku')
CLAUDE_EFFORTS = ('default', 'low', 'medium', 'high', 'xhigh', 'max')
CLAUDE_PERMISSIONS = {
    'default': ('Default (ask as configured)', []),
    'acceptEdits': ('Accept edits automatically', ['--permission-mode', 'acceptEdits']),
    'auto': ('Auto mode (classifier decides)', ['--permission-mode', 'auto']),
    'plan': ('Plan mode (read-only planning)', ['--permission-mode', 'plan']),
    'bypass': ('FULL ACCESS - skip all permission checks', ['--dangerously-skip-permissions']),
}
CODEX_PERMISSIONS = {
    'default': ('Default (profile config)', []),
    'read-only': ('Read-only sandbox', ['-s', 'read-only']),
    'workspace-write': ('Workspace write, ask on request', ['-s', 'workspace-write', '-a', 'on-request']),
    'bypass': ('FULL ACCESS - no approvals, no sandbox', ['--dangerously-bypass-approvals-and-sandbox']),
}
DANGEROUS_PERMISSIONS = {'bypass'}
MAX_PROMPT_CHARS = 24000   # CreateProcess command lines are limited to 32767


@dataclass
class LaunchSpec:
    provider: str
    profile_key: str
    action: str = 'new'
    session_id: str = ''
    cwd: str = ''
    model: str = 'default'
    effort: str = 'default'
    permission: str = 'default'
    prompt: str = ''
    title: str = ''
    agent_id: str = ''
    project_id: str = ''

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        fields = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (data or {}).items() if k in fields})


@dataclass
class Preflight:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    uncertain: List[str] = field(default_factory=list)   # live-session doubt

    @property
    def ok(self):
        return not self.errors

    def summary(self):
        parts = [('Error: ' + e) for e in self.errors] + [('Warning: ' + w) for w in self.warnings] + \
                [('Uncertain: ' + u) for u in self.uncertain]
        return '\n'.join(parts) or 'All checks passed.'


def _canonical_uuid(value: str) -> str:
    return str(uuid.UUID(str(value).strip()))


def build_argv(spec: LaunchSpec, resolve=True) -> List[str]:
    """Exact argv for the native CLI. Raises ValueError on invalid specs."""
    if not spec.provider or config.provider_of(spec.profile_key) != spec.provider:
        raise CrossProviderError('Session provider and profile do not match.')
    settings = config.load_settings()
    agent = config.find(settings, 'agents', spec.agent_id) if spec.agent_id else {}
    if agent is None or agent.get('account', spec.profile_key) != spec.profile_key or not agent.get('enabled', True):
        raise ValueError('Agent unavailable for this account.')
    if spec.project_id:
        project = config.find(settings, 'projects', spec.project_id)
        if not project or not project.get('enabled',True) or Path(project['path']) != Path(spec.cwd):
            raise ValueError('Project changed. Select the destination again.')
    if agent.get('project') and agent['project'] != spec.project_id:
        raise ValueError('This agent belongs to a different project.')
    exe = agent.get('exe')
    extra = agent.get('args', [])
    if spec.provider != 'custom' and any(a not in ('--no-alt-screen','--verbose','--sandbox','--debug') for a in extra):
        raise ValueError('Unsupported native CLI argument. Use the model and permissions controls.')
    if spec.provider in ('claude', 'codex'):
        assert_session_matches(spec.provider, spec.profile_key)
    if spec.action not in ACTIONS:
        raise ValueError('Unsupported launch action.')
    prompt = spec.prompt or ''
    if prompt.lstrip().startswith('-'):
        raise ValueError('A prompt may not start with "-" (the CLI would read it as an option). Add a leading word.')
    if '\x00' in prompt:
        raise ValueError('Prompt contains a NUL character.')
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f'Prompt is longer than {MAX_PROMPT_CHARS} characters.')
    def resolve_cli(args):
        if exe:
            return [tools.selected(exe) if resolve else exe] + args
        if not resolve:
            return [spec.provider] + args
        if spec.provider == 'codex':
            return cli_resolver.codex_argv(args)
        if spec.provider == 'claude':
            return cli_resolver.claude_argv(args)
        return tools.command(spec.provider, settings['paths']) + args

    if spec.provider == 'custom':
        if not exe or spec.action != 'new' or spec.permission != 'default':
            raise ValueError('Select a named custom agent with an executable. Only new sessions are supported.')
        if Path(exe).stem.lower() in ('cmd','powershell','pwsh','wscript','cscript','mshta'):
            raise ValueError('Choose the agent directly, without a command shell.')
        import re
        values = dict(project=spec.cwd, model=spec.model, effort=spec.effort, prompt=prompt)
        if prompt and not any('{prompt}' in a for a in extra):
            raise ValueError('Add {prompt} to the custom arguments to send a prompt.')
        return resolve_cli([re.sub(r'{(project|model|effort|prompt)}', lambda m: values[m[1]], a) for a in extra])
    args = list(extra)
    if spec.provider in ('gemini','agy'):
        if spec.permission != 'default' or spec.action == 'fork':
            raise ValueError('Use native permissions. Fork is unavailable.')
        if spec.action == 'resume':
            if spec.provider == 'gemini':
                if resolve and not tools.gemini_uuid(settings['paths']):
                    raise ValueError('This Gemini CLI accepts changing indices. Resume in the tool with /resume.')
                args += ['--resume', _canonical_uuid(spec.session_id)]
            else:
                args += ['--conversation', _canonical_uuid(spec.session_id)]
        if spec.model != 'default':
            if not spec.model or spec.model.startswith('-'):
                raise ValueError('Invalid model.')
            args += ['--model', spec.model]
        if spec.effort != 'default':
            if spec.provider != 'agy' or spec.effort not in ('low','medium','high'):
                raise ValueError('Effort is unavailable for this tool.')
            args += ['--effort', spec.effort]
        if prompt:
            args += ['--prompt-interactive', prompt]
        return resolve_cli(args)
    if spec.provider not in ('claude','codex'):
        raise ValueError('Unsupported provider.')

    if spec.provider == PROVIDER_CLAUDE:
        if spec.action in ('resume', 'fork'):
            args += ['--resume', _canonical_uuid(spec.session_id)]
            if spec.action == 'fork':
                args.append('--fork-session')
        if spec.model != 'default':
            if spec.model not in CLAUDE_MODELS:
                raise ValueError('Unsupported Claude model.')
            args += ['--model', spec.model]
        if spec.effort != 'default':
            if spec.effort not in CLAUDE_EFFORTS or spec.model == 'haiku':
                raise ValueError('Unsupported effort for this Claude model.')
            args += ['--effort', spec.effort]
        if spec.permission not in CLAUDE_PERMISSIONS:
            raise ValueError('Unsupported Claude permission mode.')
        args += CLAUDE_PERMISSIONS[spec.permission][1]
        if prompt:
            args.append(prompt)
        return resolve_cli(args)
    if spec.action in ('resume', 'fork'):
        args += [spec.action]
    if spec.model != 'default':
        if not spec.model or any(c.isspace() for c in spec.model) or spec.model.startswith('-'):
            raise ValueError('Invalid Codex model id.')
        args += ['-m', spec.model]
    if spec.effort != 'default':
        if not spec.effort.isalpha():
            raise ValueError('Invalid Codex effort.')
        args += ['-c', f'model_reasoning_effort="{spec.effort}"']
    if spec.permission not in CODEX_PERMISSIONS:
        raise ValueError('Unsupported Codex permission mode.')
    args += CODEX_PERMISSIONS[spec.permission][1]
    if spec.action in ('resume', 'fork'):
        args.append(_canonical_uuid(spec.session_id))
    if prompt:
        args.append(prompt)
    return resolve_cli(args)


def child_env(spec: LaunchSpec, base: Optional[dict] = None) -> dict:
    from core.environment import clean
    env = clean(base)
    scrub_claude_session_env(env)
    if spec.provider == PROVIDER_CODEX:
        env = child_environment(PROFILES[spec.profile_key].home_dir, env)
    else:
        if spec.provider == PROVIDER_CLAUDE:
            env['CLAUDE_CONFIG_DIR'] = str(claude_config_dir())
    return env


def describe(spec: LaunchSpec) -> str:
    who = profile_display_name(spec.profile_key)
    what = {'new': 'New session', 'resume': f'Resume {spec.session_id[:8]}', 'fork': f'Fork {spec.session_id[:8]}'}[spec.action]
    perms = (CLAUDE_PERMISSIONS if spec.provider == PROVIDER_CLAUDE else CODEX_PERMISSIONS).get(spec.permission, ('?',))[0]
    return f'{who} · {what} · model {spec.model} · effort {spec.effort} · {perms} · {spec.cwd}'


def preview(spec: LaunchSpec) -> str:
    """Readable command preview (display only; prompt shown as a placeholder)."""
    try:
        argv = build_argv(spec, resolve=False)
    except ValueError as error:
        return f'Invalid: {error}'
    shown = ['<prompt>' if (spec.prompt and spec.prompt in a) else a for a in argv]
    env = f'CODEX_HOME={PROFILES[spec.profile_key].home_dir}  ' if spec.provider == PROVIDER_CODEX else ''
    return f'{env}cd "{spec.cwd}"  ->  ' + subprocess.list2cmdline(shown)


# ------------------------------------------------------------------ preflight
def _claude_global_config() -> Path:
    configured = claude_config_dir()
    return Path(configured) / '.claude.json' if configured else Path.home() / '.claude.json'


def _claude_trusted(cwd: str) -> Optional[bool]:
    try:
        data = json.loads(_claude_global_config().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    projects = data.get('projects') or {}
    target = Path(cwd).resolve()
    for path in [target] + list(target.parents):
        entry = projects.get(str(path)) or projects.get(str(path).replace('\\', '/'))
        if isinstance(entry, dict) and entry.get('hasTrustDialogAccepted'):
            return True
    return False


def _codex_trusted(home: str, cwd: str) -> Optional[bool]:
    import tomllib
    try:
        with open(Path(home) / 'config.toml', 'rb') as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError):
        return None
    projects = {k.lower().rstrip('\\/'): v for k, v in (data.get('projects') or {}).items()}
    target = Path(cwd).resolve()
    for path in [target] + list(target.parents):
        entry = projects.get(str(path).lower().rstrip('\\/'))
        if isinstance(entry, dict) and entry.get('trust_level') == 'trusted':
            return True
    return False


def preflight(spec: LaunchSpec, live_claude: Optional[dict] = None, codex_live: Optional[dict] = None,
              claude_status: Optional[dict] = None, codex_quota=None, unattended=False,
              recent_writers: Optional[dict] = None) -> Preflight:
    """Validate before scheduling and again immediately before launch."""
    result = Preflight()
    try:
        build_argv(spec)
    except (ValueError, cli_resolver.ResolveError) as error:
        result.errors.append(str(error))
        return result
    if not spec.cwd or not Path(spec.cwd).is_dir():
        result.errors.append(f'Working directory does not exist: {spec.cwd or "(empty)"}')
        return result
    if spec.permission in DANGEROUS_PERMISSIONS:
        result.warnings.append('Full access: the agent can run any command and change any file without asking.')
    sid = spec.session_id.lower() if spec.session_id else ''
    if spec.provider == PROVIDER_CLAUDE:
        status = claude_status or {}
        if status.get('ok') and not status.get('logged_in'):
            result.errors.append('Claude Code is signed out. Sign in with the native client first.')
        if status.get('ok') and status.get('auth_method') not in ('claude.ai', '', None):
            result.warnings.append(f"Claude authentication method is '{status.get('auth_method')}', not your claude.ai subscription.")
        result.warnings += [w + ' (may bill API usage instead of your subscription)' for w in billing_route_warnings()]
        if spec.action in ('resume', 'fork'):
            from core.claude_sessions import find_transcript
            if not find_transcript(claude_config_dir(), sid):
                result.errors.append('Selected Claude conversation was not found in local history.')
            if spec.action == 'resume' and sid in (live_claude or {}):
                info = live_claude[sid]
                result.errors.append(f"This conversation is open right now (pid {info.get('pid')}, {info.get('status')}). "
                                     'A second writer is not started; use that terminal, or choose Fork.')
        trusted = _claude_trusted(spec.cwd)
        if trusted is False:
            result.warnings.append('Claude has not recorded trust for this folder; it will ask on first launch and wait for you.')
    elif spec.provider == PROVIDER_CODEX:
        cfg = PROFILES[spec.profile_key]
        if not Path(cfg.home_dir).is_dir() and spec.action != 'new':
            result.errors.append(f'Codex home is missing: {cfg.home_dir}')
            return result
        if spec.action in ('resume', 'fork'):
            from core.session_indexer import scan_profile_transcripts
            try:
                found = sid in scan_profile_transcripts(cfg.home_dir)
            except (OSError, ValueError):
                found = False
            if not found:
                result.errors.append(f'Session {sid[:8]} was not found in {profile_display_name(spec.profile_key)}.')
            live = codex_live or {}
            if live.get('error'):
                result.uncertain.append('Running Codex processes could not be inspected.')
            elif spec.action == 'resume' and sid in (live.get('sessions') or {}):
                result.errors.append(f"This Codex session is running now (pid {live['sessions'][sid]}); a second writer is not started.")
            elif spec.action == 'resume' and live.get('unattributed'):
                result.uncertain.append(f"{live['unattributed']} Codex process(es) are running whose session cannot be identified.")
        if codex_quota is not None and getattr(codex_quota, 'ordinary_usage_allowed', None) is False:
            result.warnings.append(f'{profile_display_name(spec.profile_key)} reports its usage limit is reached.')
        trusted = _codex_trusted(cfg.home_dir, spec.cwd)
        if trusted is False:
            result.warnings.append('Codex has not recorded trust for this folder in this profile; it may ask on launch.')
    for other in (recent_writers or {}).get(os.path.normcase(os.path.abspath(spec.cwd)), []):
        result.warnings.append(f'Another agent was launched into this folder recently ({other}). '
                               'Two unrestricted agents in one working tree can conflict.')
    if unattended and spec.provider == PROVIDER_CLAUDE and spec.action == 'new' and not spec.prompt.strip():
        result.errors.append('A scheduled new session needs a prompt.')
    return result


# ---------------------------------------------------------------------- spawn
def install_host(helpers: Optional[Path] = None) -> Path:
    helpers = Path(helpers or app_paths.helpers_dir())
    target = helpers / 'launch_host.ps1'
    data = app_paths.resource_path('helpers', 'launch_host.ps1').read_bytes()
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)
    return target


def spawn(spec: LaunchSpec, job_id: str = '', popen=subprocess.Popen) -> dict:
    """Open a visible terminal running the agent. Returns lifecycle info."""
    argv = build_argv(spec)
    cwd = str(Path(spec.cwd).resolve())
    launch = private_dir(app_paths.launch_dir())
    token = uuid.uuid4().hex
    spec_path = launch / f'{token}.spec.json'
    record = launch / f'{token}.record.json'
    title = spec.title or f"AI Manager - {profile_display_name(spec.profile_key)} - {Path(cwd).name}"
    atomic_write_text(spec_path, json.dumps({
        'exe': argv[0], 'arguments': subprocess.list2cmdline(argv[1:]), 'cwd': cwd, 'title': title,
        'summary': describe(spec), 'record': str(record), 'job': job_id}))
    host = install_host()
    command = [cli_resolver.windows_powershell(), '-NoLogo', '-NoProfile', '-NoExit', '-ExecutionPolicy', 'Bypass',
               '-File', str(host), '-SpecPath', str(spec_path)]
    try:
        proc = popen(command, cwd=cwd, env=child_env(spec), creationflags=0x00000010)  # CREATE_NEW_CONSOLE
    except OSError:
        spec_path.unlink(missing_ok=True)
        raise
    return {'host_pid': proc.pid, 'record': str(record), 'spec': str(spec_path), 'launched_at': time.time()}


def read_record(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}


def cleanup_launch_dir(max_age=120, now=None) -> None:
    """Remove unread specs (prompts) quickly and old records eventually."""
    now = now or time.time()
    for path in app_paths.launch_dir().glob('*.json'):
        try:
            age = now - path.stat().st_mtime
            if (path.name.endswith('.spec.json') and age > max_age) or age > 14 * 86400:
                path.unlink()
        except OSError:
            continue
