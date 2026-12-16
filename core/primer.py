"""Five-hour Window Primer: one deliberately tiny, user-scheduled model request.

Purpose: let the owner choose when an account's normal five-hour usage window
starts. It never checks or overrides limits, never loops, never retries,
never continues a conversation and never switches provider or account.
One scheduled primer = one tiny request through the native, signed-in CLI.

Mechanisms (installed versions checked 2026-09-23):
  Claude Code 2.1.280:
    claude -p "<prompt>" --model haiku --no-session-persistence
           --output-format json --tools "" --strict-mcp-config
           --disable-slash-commands --system-prompt "<one line>"
    + MAX_THINKING_TOKENS=0.  `haiku` is the documented alias for the current
    Haiku model (not a hard-coded version); the docs state Haiku models do not
    support effort levels, so no --effort is passed. `--no-session-persistence`
    (documented, -p only) means no transcript is written. Not --bare: bare mode
    never reads the subscription login.
  Codex CLI 0.156.0:
    codex exec --ephemeral --json --skip-git-repo-check --ignore-user-config
               --ignore-rules -s read-only -m <model>
               -c model_reasoning_effort="<lowest>" -C <primer dir> "<prompt>"
    with CODEX_HOME=<profile>. `--ephemeral` (documented) writes no rollout
    file. The model is chosen from that profile's own model/list data.
Both run in %LOCALAPPDATA%\\AIManagerPublic\\primer (an empty folder with no project
files) with stdin closed, no window, and a hard timeout.
"""
import json
import re
import subprocess
import time
from pathlib import Path
from typing import List, Optional

from core import app_paths, cli_resolver
from core.claude_usage import scrub_claude_session_env, claude_config_dir
from core.codex_usage import child_environment
from core.config import CLAUDE_KEY, PROFILES, PROVIDER_CLAUDE, provider_of

PROMPT = 'Reply exactly: OK'
CLAUDE_SYSTEM = 'Reply with exactly the text the user asks for and nothing else.'
CLAUDE_MODEL = 'haiku'
TIMEOUT_SECONDS = 180
EFFORT_ORDER = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
# Words that mark a small model. "fast" alone is weak evidence: OpenAI also
# calls its flagship "Fast, go-to model" (2026-11), which made 4.4 prime on
# gpt-6.2-sol instead of gpt-6-luna. Strong words outweigh it; legacy and
# previous-generation models lose a point so the current small model wins.
STRONG_LIGHT = ('affordable', 'lightweight', 'cheap', 'small', 'mini', 'nano', 'lite', 'easier', 'simple', 'budget')
WEAK_LIGHT = ('fast',)
DATED = ('legacy', 'previous generation', 'deprecated')


def primer_dir() -> Path:
    path = app_paths.sub_dir('primer')
    return path


def lowest_effort(efforts: List[str]) -> Optional[str]:
    ranked = [e for e in EFFORT_ORDER if e in (efforts or [])]
    return ranked[0] if ranked else None


def light_score(model: dict) -> int:
    text = f"{model.get('description') or ''} {model.get('displayName') or ''} {model.get('id')}".lower()
    def has(word):
        return re.search(r'(?<![a-z])' + re.escape(word), text) is not None   # 'lite' is not 'elite'
    score = 2 * sum(has(w) for w in STRONG_LIGHT) + sum(has(w) for w in WEAK_LIGHT)
    if score and any(has(w) for w in DATED):
        score -= 1
    return score


def choose_codex_model(models: List[dict]) -> dict:
    """Pick the lightest model from the profile's own model/list data.

    Preference: the non-hidden model whose description reads most clearly as
    small (e.g. "Fast and affordable model for easier tasks"); ties go to the
    first listed (the list is newest-first). Without any such wording, the
    non-default model with the fewest reasoning levels. Never a hard-coded name.
    """
    visible = [m for m in models if m.get('id') and not m.get('hidden')]
    if not visible:
        raise ValueError('This Codex profile reported no usable models.')
    scored = [(light_score(m), -i, m) for i, m in enumerate(visible)]
    best = max(scored, key=lambda s: (s[0], s[1]))
    if best[0] >= 2:
        chosen, reason = best[2], 'lightweight description'
    else:
        chosen = sorted(visible, key=lambda m: (bool(m.get('default')), len(m.get('efforts') or [])))[0]
        reason = 'fewest reasoning levels'
    return {'model': chosen['id'], 'effort': lowest_effort(chosen.get('efforts') or []), 'reason': reason}


def claude_argv() -> List[str]:
    return cli_resolver.claude_argv([
        '-p', PROMPT, '--model', CLAUDE_MODEL, '--no-session-persistence', '--output-format', 'json',
        '--tools', '', '--strict-mcp-config', '--disable-slash-commands', '--system-prompt', CLAUDE_SYSTEM])


def codex_argv(model: str, effort: Optional[str]) -> List[str]:
    if not model or model.startswith('-') or any(c.isspace() for c in model):
        raise ValueError('Invalid Codex model id.')
    args = ['exec', '--ephemeral', '--json', '--skip-git-repo-check', '--ignore-user-config', '--ignore-rules',
            '-s', 'read-only', '-m', model]
    if effort:
        if not effort.isalpha():
            raise ValueError('Invalid effort.')
        args += ['-c', f'model_reasoning_effort="{effort}"']
    args += ['-C', str(primer_dir()), PROMPT]
    return cli_resolver.codex_argv(args)


def plan(account: str, models: Optional[List[dict]] = None, choice: Optional[dict] = None) -> dict:
    """What a primer for this account will run (shown before scheduling).

    `choice` is the owner's pick for this account ({'model', 'effort'}). It
    is used when the profile still offers that model (hidden models count:
    the owner chose it); an effort the model does not support falls back to
    the model's lowest. Without a usable pick, the lightest model is chosen."""
    if account == CLAUDE_KEY:
        return {'account': account, 'provider': PROVIDER_CLAUDE, 'model': CLAUDE_MODEL, 'effort': None,
                'note': 'Haiku alias; effort not supported by Haiku, thinking disabled; no session saved'}
    if account not in PROFILES:
        raise ValueError('Unknown account.')
    models = models or []
    wanted = (choice or {}).get('model')
    picked = next((m for m in models if wanted and m.get('id') == wanted), None)
    if picked:
        efforts = picked.get('efforts') or []
        effort = (choice or {}).get('effort')
        effort = effort if effort in efforts else lowest_effort(efforts)
        return {'account': account, 'provider': 'codex', 'model': picked['id'], 'effort': effort,
                'note': 'Your choice for this account; ephemeral, read-only'}
    auto = choose_codex_model(models)
    note = f"Chosen from this profile's model list ({auto['reason']}); ephemeral, read-only"
    if wanted:
        note = f'{wanted} is no longer offered by this profile, so the lightest model was used; ' + note
    return {'account': account, 'provider': 'codex', 'model': auto['model'], 'effort': auto['effort'], 'note': note}


def parse_claude(stdout: str) -> dict:
    try:
        data = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except (ValueError, IndexError):
        data = {}
    ok = bool(data) and not data.get('is_error') and data.get('subtype', 'success') == 'success'
    models = list((data.get('modelUsage') or {}).keys())
    usage = data.get('usage') or {}
    return {'ok': ok, 'reply': str(data.get('result') or '')[:80], 'session_id': data.get('session_id') or '',
            'models_used': models, 'input_tokens': usage.get('input_tokens'), 'output_tokens': usage.get('output_tokens'),
            'cost_estimate_usd': data.get('total_cost_usd'), 'error': '' if ok else str(data.get('result') or 'no result')[:200]}


def parse_codex(stdout: str) -> dict:
    thread_id, usage, reply, error, completed = '', {}, '', '', False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get('type')
        if kind == 'thread.started':
            thread_id = event.get('thread_id') or thread_id
        elif kind == 'turn.completed':
            completed, usage = True, event.get('usage') or {}
        elif kind == 'turn.failed':
            error = str((event.get('error') or {}).get('message') or 'turn failed')[:200]
        elif kind == 'error':
            error = str(event.get('message') or 'error')[:200]
        elif kind == 'item.completed':
            item = event.get('item') or {}
            if item.get('type') in ('agent_message', 'assistant_message'):
                reply = str(item.get('text') or '')[:80]
    ok = completed and not error
    return {'ok': ok, 'reply': reply, 'session_id': thread_id, 'input_tokens': usage.get('input_tokens'),
            'output_tokens': usage.get('output_tokens'), 'error': error if not ok else ''}


def persisted_files(provider: str, account: str, session_id: str) -> List[str]:
    """Native history files that mention this run (should be none)."""
    if not session_id:
        return []
    sid = session_id.lower()
    if provider == PROVIDER_CLAUDE:
        return [str(p) for p in (claude_config_dir() / 'projects').glob(f'*/{sid}.jsonl')]
    home = Path(PROFILES[account].home_dir) / 'sessions'
    return [str(p) for p in home.rglob(f'*{sid}*.jsonl')] if home.is_dir() else []


def run(account: str, model: Optional[str] = None, effort: Optional[str] = None, runner=subprocess.run,
        timeout: int = TIMEOUT_SECONDS) -> dict:
    """Execute exactly one primer request. Never retried by AI Manager."""
    provider = provider_of(account)
    started = time.time()
    cwd = str(primer_dir())
    if provider == PROVIDER_CLAUDE:
        argv = claude_argv()
        from core.environment import clean
        from core.claude_usage import claude_config_dir
        env = dict(clean(), CLAUDE_CONFIG_DIR=str(claude_config_dir()))
        env['MAX_THINKING_TOKENS'] = '0'
        env.pop('CODEX_HOME', None)
    else:
        argv = codex_argv(model, effort)
        env = scrub_claude_session_env(child_environment(PROFILES[account].home_dir))
    try:
        proc = runner(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                      encoding='utf-8', errors='replace', timeout=timeout, creationflags=0x08000000)
        stdout, code = proc.stdout or '', proc.returncode
    except subprocess.TimeoutExpired:
        stdout, code = '', None
    result = parse_claude(stdout) if provider == PROVIDER_CLAUDE else parse_codex(stdout)
    if code is None:
        result.update(ok=False, error=f'Timed out after {timeout}s (not retried).')
    elif code != 0 and result['ok']:
        result.update(ok=False, error=f'CLI exited with code {code}.')
    result.update({'account': account, 'provider': provider, 'exit_code': code, 'started_at': started,
                   'finished_at': time.time(), 'model_requested': CLAUDE_MODEL if provider == PROVIDER_CLAUDE else model,
                   'effort_requested': None if provider == PROVIDER_CLAUDE else effort,
                   'persisted': persisted_files(provider, account, result.get('session_id', ''))})
    return result
