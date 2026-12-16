"""Claude allowance from passively observed status-line metadata.

Documented route (code.claude.com/docs/en/statusline, checked 2026-09-23):
Claude Code passes `rate_limits.five_hour|seven_day.{used_percentage,
resets_at}` to the status-line command for Pro/Max accounts, after the first
API response of a session; each window may be absent; the command runs
locally and consumes no API tokens. AI Manager installs a composing bridge
(helpers/claude_statusline_bridge.sh) that records that metadata and then runs
the user's original status-line command.

AI Manager itself makes NO Claude network requests and never reads
credentials. Freshness is therefore bounded by Claude activity: when Claude is
idle, closed, or used on another device, the snapshot ages and is labelled
with its observation time -- never refreshed by dummy prompts.

Account identity comes from `claude auth status --json` (native CLI; the
manager keeps only a hash of org id + email). When it changes, every snapshot
observed before the change is discarded so another account's quota is never
shown.
"""
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core import app_paths, cli_resolver
from core.config import CLAUDE_KEY, CLAUDE_COLOR
from core.fs_util import atomic_write_text
from core.quota_tracker import ProfileQuotaData

BRIDGE_NAME = 'claude_statusline_bridge.sh'
ORIGINAL_NAME = 'claude_statusline_original.txt'
STATE_NAME = 'claude_bridge_state.json'
ACCOUNT_NAME = 'claude_account.json'
MAX_SNAPSHOT_AGE_DAYS = 8
FRESH_SECONDS = 15 * 60
WINDOWS = (('five_hour', 300), ('seven_day', 10080))
# Environment/settings keys that switch Claude Code away from subscription
# (OAuth) billing to API or third-party billing. Names only are inspected.
BILLING_ROUTE_KEYS = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
                      'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')


def claude_config_dir() -> Path:
    from core.config import ACCOUNTS, CLAUDE_KEY
    configured = ACCOUNTS.get(CLAUDE_KEY, {}).get('home')
    return Path(configured or os.environ.get('CLAUDE_CONFIG_DIR') or (Path.home() / '.claude'))


# --------------------------------------------------------------- snapshots
def _valid_window(raw) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    try:
        used = float(raw['used_percentage'])
        resets = int(raw['resets_at'])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= used <= 100.0) or resets <= 0:
        return None
    return {'used': used, 'resets_at': resets}


def read_snapshot(path: Path) -> Optional[dict]:
    """Parse one bridge record; malformed/partial records are ignored."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('v') != 1:
        return None
    sid = data.get('session_id')
    if not isinstance(sid, str) or Path(path).stem != sid:
        return None
    try:
        observed = int(data['observed_at'])
    except (KeyError, TypeError, ValueError):
        return None
    windows = {}
    for name, _minutes in WINDOWS:
        window = _valid_window((data.get('rate_limits') or {}).get(name))
        if window:
            windows[name] = window
    evidence = observed
    transcript = data.get('transcript_path')
    if isinstance(transcript, str) and transcript:
        try:
            # The last API response was written to the transcript no later than
            # its mtime; an idle re-render later does not make the data newer.
            evidence = min(observed, int(os.stat(transcript).st_mtime))
        except (OSError, ValueError):
            pass
    return {'session_id': sid, 'observed_at': observed, 'evidence_at': evidence, 'windows': windows,
            'context': data.get('context_used_percentage'), 'cost': data.get('cost_usd'),
            'cwd': data.get('cwd') or '', 'version': data.get('version') or ''}


def latest_account_snapshot(usage_dir: Optional[Path] = None, not_before: float = 0) -> Optional[dict]:
    """Newest-evidence snapshot carrying allowance windows.

    Account-level percentages are never summed across sessions: the single
    most recent observation wins; ties/out-of-order writes resolve by evidence
    time, so an older session re-rendering cannot overwrite newer data.
    """
    usage_dir = usage_dir or app_paths.claude_usage_dir()
    best = None
    for path in Path(usage_dir).glob('*.json'):
        snap = read_snapshot(path)
        if not snap or not snap['windows'] or snap['evidence_at'] < not_before:
            continue
        if best is None or (snap['evidence_at'], snap['observed_at']) > (best['evidence_at'], best['observed_at']):
            best = snap
    return best


def prune_snapshots(usage_dir: Optional[Path] = None, now: Optional[float] = None) -> int:
    usage_dir = Path(usage_dir or app_paths.claude_usage_dir())
    now = now or time.time()
    removed = 0
    for path in list(usage_dir.glob('*.json')) + list(usage_dir.glob('.*.tmp')):
        try:
            if now - path.stat().st_mtime > MAX_SNAPSHOT_AGE_DAYS * 86400 or (path.suffix == '.tmp' and now - path.stat().st_mtime > 600):
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def to_quota(snapshot: Optional[dict], account: Optional[dict] = None, now: Optional[float] = None) -> ProfileQuotaData:
    quota = ProfileQuotaData(profile_key=CLAUDE_KEY, display_name='Claude', color=CLAUDE_COLOR,
                             plan_type=(account or {}).get('plan') or 'unknown', provider='claude',
                             source='claude-statusline')
    quota.account_label = (account or {}).get('plan') or ''
    now = now or time.time()
    if not snapshot:
        quota.status_message = ('No Claude status-line observation yet. Usage appears after a Claude Code '
                                'session receives a response with the bridge installed.')
        return quota
    evidence = datetime.fromtimestamp(snapshot['evidence_at'], timezone.utc)
    quota.last_success = evidence
    quota.last_updated = datetime.fromtimestamp(snapshot['observed_at'], timezone.utc)
    age = now - snapshot['evidence_at']
    quota.is_online = age <= FRESH_SECONDS
    quota.is_stale = not quota.is_online
    quota.observed_session_id = snapshot['session_id']
    five = snapshot['windows'].get('five_hour')
    week = snapshot['windows'].get('seven_day')
    if five:
        quota.has_primary_window = True
        quota.five_hour_used_percent = five['used']
        quota.five_hour_reset_timestamp = five['resets_at']
        quota.five_hour_reset_seconds = max(0, five['resets_at'] - int(now))
        quota.five_hour_window_minutes = 300
    if week:
        quota.has_secondary_window = True
        quota.weekly_used_percent = week['used']
        quota.weekly_reset_timestamp = week['resets_at']
        quota.weekly_reset_seconds = max(0, week['resets_at'] - int(now))
        quota.weekly_window_minutes = 10080
    quota.next_reset_timestamp = quota.five_hour_reset_timestamp
    try:
        quota.context_used_percent = float(snapshot['context']) if snapshot['context'] is not None else None
    except (TypeError, ValueError):
        quota.context_used_percent = None
    try:
        quota.session_cost_estimate_usd = float(snapshot['cost']) if snapshot['cost'] is not None else None
    except (TypeError, ValueError):
        quota.session_cost_estimate_usd = None
    quota.status_message = (f"Status-line metadata observed {datetime.fromtimestamp(snapshot['evidence_at']).strftime('%Y-%m-%d %H:%M')} "
                            f"(session {snapshot['session_id'][:8]}). Not refreshed while Claude is idle.")
    return quota


# ----------------------------------------------------------- account identity
def auth_status(timeout: float = 20.0, runner=subprocess.run) -> dict:
    """`claude auth status --json` via the native CLI. Returns a sanitized dict."""
    try:
        exe = cli_resolver.claude_exe()
    except cli_resolver.ResolveError as error:
        return {'ok': False, 'error': str(error)}
    from core.environment import clean
    env = dict(clean(), CLAUDE_CONFIG_DIR=str(claude_config_dir()))
    try:
        result = runner([exe, 'auth', 'status', '--json'], capture_output=True, text=True, timeout=timeout,
                        env=env, cwd=str(Path.home()), creationflags=0x08000000)
        data = json.loads(result.stdout or '{}')
    except (OSError, subprocess.SubprocessError, ValueError):
        return {'ok': False, 'error': 'claude auth status could not be read'}
    identity = f"{data.get('orgId', '')}|{data.get('email', '')}"
    return {'ok': True, 'logged_in': bool(data.get('loggedIn')), 'auth_method': data.get('authMethod') or '',
            'api_provider': data.get('apiProvider') or '', 'plan': data.get('subscriptionType') or '',
            'fingerprint': hashlib.sha256(identity.encode()).hexdigest()[:16] if data.get('loggedIn') else '',
            'projects_dir': data.get('projectsDirectory') or '', 'config_dir': data.get('configDirectory') or ''}


def record_account(status: dict, state_dir: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """Persist the account fingerprint; returns {'changed_at': epoch, ...}."""
    state_dir = Path(state_dir or app_paths.claude_dir('state'))
    path = state_dir / ACCOUNT_NAME
    now = now or time.time()
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        previous = {}
    if not status.get('ok'):
        return previous
    fingerprint = status.get('fingerprint') or ''
    record = dict(previous)
    if previous.get('fingerprint') != fingerprint:
        # First sight or a switch: nothing observed before now can be trusted
        # to belong to this account.
        record = {'fingerprint': fingerprint, 'changed_at': now if previous else 0}
    record.update({'plan': status.get('plan', ''), 'auth_method': status.get('auth_method', ''),
                   'logged_in': status.get('logged_in', False), 'checked_at': now})
    atomic_write_text(path, json.dumps(record))
    return record


def load_account(state_dir: Optional[Path] = None) -> dict:
    try:
        return json.loads((Path(state_dir or app_paths.claude_dir('state')) / ACCOUNT_NAME).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def scrub_claude_session_env(env: dict) -> dict:
    """Drop variables a parent Claude Code session injects into its children.

    If AI Manager was started from inside a Claude terminal, these would make a
    launched Claude believe it is a nested child of that session."""
    for name in list(env):
        if name == 'CLAUDECODE' or name == 'CLAUDE_PID' or name.startswith('CLAUDE_CODE_SESSION') or \
                name.startswith('CLAUDE_CODE_MESSAGING') or name in ('CLAUDE_CODE_CHILD_SESSION', 'CLAUDE_CODE_BRIDGE_SESSION_ID',
                                                                  'CLAUDE_CODE_ENTRYPOINT'):
            env.pop(name, None)
    return env


def billing_route_warnings(env: Optional[dict] = None, settings_path: Optional[Path] = None) -> list:
    """Names of settings that would move Claude off subscription billing."""
    env = os.environ if env is None else env
    warnings = [f'Environment variable {k} is set' for k in BILLING_ROUTE_KEYS if env.get(k)]
    path = settings_path or (claude_config_dir() / 'settings.json')
    try:
        settings = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = {}
    for key in BILLING_ROUTE_KEYS:
        if key in ((settings.get('env') or {}) if isinstance(settings, dict) else {}):
            warnings.append(f'Claude settings env defines {key}')
    if isinstance(settings, dict) and settings.get('apiKeyHelper'):
        warnings.append('Claude settings define apiKeyHelper')
    return warnings


# ------------------------------------------------------ bridge installation
def _bridge_command(helper: Path) -> str:
    import shlex
    bash = cli_resolver.git_bash()
    jq = cli_resolver._setting('jq_exe')
    # Keep existing bridge commands stable when PATH changes.
    if cli_resolver._setting('git_exe') or jq:
        quoted = lambda value: shlex.quote(str(value).replace('\\','/'))
        return ' '.join([quoted(bash or 'bash'), quoted(helper), quoted(jq or 'jq')])
    path = str(helper).replace('\\','/')
    if any(ch in path for ch in '$' + chr(96) + '"'):
        return 'bash ' + shlex.quote(path)
    return 'bash "' + path + '"'


def bridge_status(settings_path: Optional[Path] = None, helpers: Optional[Path] = None) -> dict:
    helpers = Path(helpers or app_paths.claude_dir('helpers'))
    settings_path = Path(settings_path or (claude_config_dir() / 'settings.json'))
    try:
        settings = json.loads(settings_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = None
    current = ((settings or {}).get('statusLine') or {}).get('command') if isinstance(settings, dict) else None
    expected = _bridge_command(helpers / BRIDGE_NAME)
    return {'installed': current == expected, 'current_command': current or '', 'settings_readable': settings is not None or not settings_path.exists(),
            'git_bash': bool(cli_resolver.git_bash()), 'jq': bool(shutil.which('jq') or shutil.which('jq.exe')
             or Path(cli_resolver._setting('jq_exe') or '').is_file())}


def install_bridge(settings_path: Optional[Path] = None, helpers: Optional[Path] = None,
                   backups: Optional[Path] = None, source: Optional[Path] = None) -> str:
    """Compose the bridge in front of the existing status line (reversible)."""
    helpers = Path(helpers or app_paths.claude_dir('helpers'))
    backups = Path(backups or app_paths.backups_dir())
    settings_path = Path(settings_path or (claude_config_dir() / 'settings.json'))
    source = Path(source or app_paths.resource_path('helpers', BRIDGE_NAME))
    raw = settings_path.read_text(encoding='utf-8') if settings_path.exists() else '{}'
    settings = json.loads(raw)
    if not isinstance(settings, dict):
        raise ValueError('Claude settings.json is not a JSON object; nothing changed.')
    command = _bridge_command(helpers / BRIDGE_NAME)
    status_line = settings.get('statusLine') or {}
    if status_line.get('command') == command:
        return 'Bridge already installed; nothing changed.'
    if status_line and status_line.get('type', 'command') != 'command':
        raise ValueError('Existing statusLine is not a command; refusing to compose.')
    if any(word in str(status_line.get('command','')).lower() for word in
           ('--password', '--token', 'authorization:', 'api_key=', 'api-key=')):
        raise ValueError('Remove inline credentials from your status line before installing a bridge.')
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backups.mkdir(parents=True, exist_ok=True)
    (backups / f'claude-settings-{stamp}.json').write_text(json.dumps({'statusLine': status_line}), encoding='utf-8')
    helpers.mkdir(parents=True, exist_ok=True)
    app_paths.claude_usage_dir()
    (helpers / BRIDGE_NAME).write_bytes(source.read_bytes().replace(b'\r\n', b'\n'))
    atomic_write_text(helpers / ORIGINAL_NAME, status_line.get('command') or '')
    atomic_write_text(helpers / STATE_NAME, json.dumps({'original_statusLine': status_line or None,
                                                        'installed_command': command, 'installed_at': stamp}))
    new_line = dict(status_line)
    new_line.update({'type': 'command', 'command': command})
    settings['statusLine'] = new_line
    atomic_write_text(settings_path, json.dumps(settings, indent=2, ensure_ascii=False))
    return f'Bridge installed. Original status line preserved and still displayed. Backup: claude-settings-{stamp}.json'


def uninstall_bridge(settings_path: Optional[Path] = None, helpers: Optional[Path] = None) -> str:
    helpers = Path(helpers or app_paths.claude_dir('helpers'))
    settings_path = Path(settings_path or (claude_config_dir() / 'settings.json'))
    try:
        state = json.loads((helpers / STATE_NAME).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('No bridge installation record found; nothing changed.') from None
    settings = json.loads(settings_path.read_text(encoding='utf-8'))
    current = (settings.get('statusLine') or {}).get('command')
    if current != state.get('installed_command'):
        raise ValueError('Status line was changed after installation; left as-is to avoid reverting your newer setting.')
    original = state.get('original_statusLine')
    if original:
        settings['statusLine'] = original
    else:
        settings.pop('statusLine', None)
    atomic_write_text(settings_path, json.dumps(settings, indent=2, ensure_ascii=False))
    (helpers / STATE_NAME).unlink()
    return 'Bridge removed; original status line restored.'
