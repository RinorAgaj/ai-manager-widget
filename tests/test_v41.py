"""AI Manager 4.1: startup, Window Primer, widget Keep switch, icon, Overview, provider colors."""
import json
import struct
import subprocess
import time
import uuid
import winreg
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import primer, startup, jobs as J, cli_resolver
from core.config import CLAUDE_KEY, CLAUDE_COLOR, CODEX_PROVIDER_COLOR, PROFILES

SAMPLE_MODELS = [  # shape returned by codex_usage.list_models on 2026-09-23 (Sample)
    {'id': 'gpt-6-sol', 'default': True, 'efforts': ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
     'description': 'Latest frontier agentic coding model.', 'hidden': False},
    {'id': 'gpt-6-astra', 'default': False, 'efforts': ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
     'description': 'Balanced model for everyday work.', 'hidden': False},
    {'id': 'gpt-6-luna', 'default': False, 'efforts': ['low', 'medium', 'high', 'xhigh', 'max'],
     'description': 'Fast and affordable model for easier tasks.', 'hidden': False},
    {'id': 'gpt-5.5', 'default': False, 'efforts': ['low', 'medium', 'high', 'xhigh'], 'description': '', 'hidden': False},
]


# ------------------------------------------------------------------ startup
@pytest.fixture
def reg_keys():
    base = r'Software\AIManagerPublicTest-' + uuid.uuid4().hex
    run, approved = base + r'\Run', base + r'\Approved'
    yield run, approved
    for path in (run, approved, base):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            pass


def _values(path):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
        return [winreg.EnumValue(key, i)[0] for i in range(winreg.QueryInfoKey(key)[1])]


def test_startup_enable_is_idempotent_and_disable_removes(reg_keys):
    run, approved = reg_keys
    exe = r'C:\Example\AIManagerPublic.exe'
    kw = dict(root=winreg.HKEY_CURRENT_USER, run_key=run)
    startup.enable(exe, **kw)
    startup.enable(exe, **kw)
    assert _values(run) == [startup.VALUE_NAME]                     # no duplicates
    st = startup.status(exe, approved_key=approved, **kw)
    assert st['enabled'] and st['command'] == f'"{exe}" --startup'
    moved = startup.status(r'D:\Apps\AIManagerPublic.exe', approved_key=approved, **kw)
    assert moved['configured'] and not moved['matches_this_exe'] and not moved['enabled']
    startup.enable(r'D:\Apps\AIManagerPublic.exe', **kw)                 # follows the new path
    assert startup.status(r'D:\Apps\AIManagerPublic.exe', approved_key=approved, **kw)['enabled']
    assert startup.disable(**kw) and not startup.status(exe, approved_key=approved, **kw)['configured']
    assert startup.disable(**kw) is False


def test_startup_reports_windows_disabled_flag(reg_keys):
    run, approved = reg_keys
    exe = r'C:\A\AIManagerPublic.exe'
    startup.enable(exe, winreg.HKEY_CURRENT_USER, run)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, approved, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, startup.VALUE_NAME, 0, winreg.REG_BINARY, bytes([3]) + bytes(11))
    st = startup.status(exe, winreg.HKEY_CURRENT_USER, run, approved)
    assert st['configured'] and st['disabled_by_windows'] and not st['enabled']


def test_startup_not_installable_from_source():
    assert startup.current_executable() is None
    with pytest.raises(ValueError):
        startup.enable(None, run_key=r'Software\AIManagerPublicTest-never')


# ------------------------------------------------------------------- primer
def test_codex_model_choice_is_data_driven():
    choice = primer.choose_codex_model(SAMPLE_MODELS)
    assert choice == {'model': 'gpt-6-luna', 'effort': 'low', 'reason': 'lightweight description'}
    renamed = [dict(m, id=m['id'].replace('luna', 'nova')) for m in SAMPLE_MODELS]
    assert primer.choose_codex_model(renamed)['model'] == 'gpt-6-nova'     # no hard-coded names
    no_desc = [dict(m, description='') for m in SAMPLE_MODELS]
    assert primer.choose_codex_model(no_desc)['model'] == 'gpt-5.5'         # fewest levels fallback
    hidden = [dict(m, hidden=m['id'] == 'gpt-6-luna') for m in SAMPLE_MODELS]
    assert primer.choose_codex_model(hidden)['model'] != 'gpt-6-luna'
    assert primer.lowest_effort(['high', 'minimal', 'low']) == 'minimal'
    with pytest.raises(ValueError):
        primer.choose_codex_model([])


def test_primer_argv_is_single_tiny_nonpersistent_request(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda a: ['claude.exe'] + a)
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda a: ['node', 'codex.js'] + a)
    claude = primer.claude_argv()
    assert claude[1:3] == ['-p', primer.PROMPT] and '--no-session-persistence' in claude
    assert claude[claude.index('--model') + 1] == 'haiku' and '--effort' not in claude
    assert claude[claude.index('--tools') + 1] == '' and '--bare' not in claude
    codex = primer.codex_argv('gpt-6-luna', 'low')
    assert codex[2:4] == ['exec', '--ephemeral'] and codex[-1] == primer.PROMPT
    assert codex[codex.index('-s') + 1] == 'read-only' and 'model_reasoning_effort="low"' in codex
    for argv in (claude, codex):
        assert not {'--resume', '--continue', 'resume', 'fork', '--dangerously-skip-permissions',
                    '--dangerously-bypass-approvals-and-sandbox', '--fork-session'} & set(argv)
    with pytest.raises(ValueError):
        primer.codex_argv('--danger', 'low')


def test_primer_runs_exactly_once_with_isolated_environment(monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda a: ['claude.exe'] + a)
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda a: ['node', 'codex.js'] + a)
    monkeypatch.setenv('CLAUDECODE', '1')
    calls = []

    def runner(argv, **kw):
        calls.append((argv, kw))
        if argv[0] == 'claude.exe':
            out = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'OK',
                              'session_id': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'total_cost_usd': 0.0006,
                              'usage': {'input_tokens': 629, 'output_tokens': 4},
                              'modelUsage': {'claude-haiku-4-5-20251001': {}}})
        else:
            out = '\n'.join(json.dumps(e) for e in (
                {'type': 'thread.started', 'thread_id': 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'},
                {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'OK'}},
                {'type': 'turn.completed', 'usage': {'input_tokens': 12738, 'output_tokens': 5}}))
        return SimpleNamespace(stdout=out, returncode=0)
    c = primer.run(CLAUDE_KEY, runner=runner)
    x = primer.run('SAMPLE', 'gpt-6-luna', 'low', runner=runner)
    assert len(calls) == 2
    assert c['ok'] and c['models_used'] == ['claude-haiku-4-5-20251001'] and c['persisted'] == []
    assert x['ok'] and x['reply'] == 'OK' and x['input_tokens'] == 12738
    claude_kw, codex_kw = calls[0][1], calls[1][1]
    assert claude_kw['env']['MAX_THINKING_TOKENS'] == '0' and 'CLAUDECODE' not in claude_kw['env']
    assert 'CODEX_HOME' not in claude_kw['env']
    assert codex_kw['env']['CODEX_HOME'] == PROFILES['SAMPLE'].home_dir
    for kw in (claude_kw, codex_kw):
        assert kw['stdin'] == subprocess.DEVNULL and kw['timeout'] == primer.TIMEOUT_SECONDS
        assert Path(kw['cwd']) == primer.primer_dir()


def test_primer_failures_and_timeouts_are_final(monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda a: ['claude.exe'] + a)
    calls = []

    def timeout(argv, **kw):
        calls.append(1)
        raise subprocess.TimeoutExpired(argv, 1)
    result = primer.run(CLAUDE_KEY, runner=timeout)
    assert not result['ok'] and 'not retried' in result['error'] and calls == [1]
    limited = primer.run(CLAUDE_KEY, runner=lambda a, **k: SimpleNamespace(
        stdout=json.dumps({'is_error': True, 'result': "You've hit your session limit"}), returncode=1))
    assert not limited['ok'] and 'limit' in limited['error']


def test_primer_persistence_check_finds_saved_files(tmp_path, homes):
    rollout = Path(PROFILES['SAMPLE'].home_dir) / 'sessions/2026/09/24'
    rollout.mkdir(parents=True)
    sid = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
    (rollout / f'rollout-2026-09-24T04-00-00-{sid}.jsonl').write_text('{}\n', encoding='utf-8')
    assert primer.persisted_files('codex', 'SAMPLE', sid)
    assert primer.persisted_files('claude', CLAUDE_KEY, sid) == []


@pytest.fixture
def service(qapp, tmp_path, monkeypatch):
    from core import automation_service as AS
    svc = AS.AutomationService(db_path=tmp_path / 'jobs.db')
    svc.tick_timer.stop()
    runs = []

    def fake_run(account, model=None, effort=None, **kw):
        runs.append((account, model, effort))
        return {'ok': True, 'reply': 'OK', 'session_id': '', 'models_used': ['m'], 'model_requested': model or 'haiku',
                'effort_requested': effort, 'input_tokens': 1, 'output_tokens': 1, 'started_at': time.time(),
                'finished_at': time.time(), 'exit_code': 0, 'error': '', 'persisted': [], 'provider': 'x',
                'account': account}
    monkeypatch.setattr(AS.primer, 'run', fake_run)
    monkeypatch.setattr(AS, 'primer_models', lambda account: SAMPLE_MODELS)
    svc.runs = runs
    yield svc
    svc.begin_shutdown()


def test_primers_are_independent_per_account(service):
    a = service.schedule_primer(CLAUDE_KEY, {'mode': 'exact', 'time': '03:30'})
    b = service.schedule_primer('STUDIO', {'mode': 'exact', 'time': '04:00'})
    c = service.schedule_primer('SAMPLE', {'mode': 'exact', 'time': '05:00'})
    assert len({a.due_at, b.due_at, c.due_at}) == 3
    assert service.pending_primer('STUDIO').id == b.id and service.pending_primer('LAB') is None
    with pytest.raises(ValueError, match='already scheduled'):
        service.schedule_primer('STUDIO', {'mode': 'exact', 'time': '06:00'})
    d = service.schedule_primer('STUDIO', {'mode': 'exact', 'time': '06:00'}, replace=True)
    assert service.store.get(b.id).state == J.CANCELLED and service.pending_primer('STUDIO').id == d.id
    assert service.pending_primer(CLAUDE_KEY).id == a.id                  # others untouched
    with pytest.raises(ValueError):
        service.schedule_primer('CODEX', {'mode': 'now'})                  # legacy home is not active


def test_primer_dispatch_runs_once_with_lightweight_choice(service):
    finished = []
    service.primer_finished.connect(lambda account, ok: finished.append((account, ok)))
    job = service.schedule_primer('SAMPLE', {'mode': 'now'})
    (due,) = service.core.due_jobs()
    outcome = service.dispatch_primer(due)
    assert service.runs == [('SAMPLE', 'gpt-6-luna', 'low')]
    final = service.store.get(job.id)
    assert final.state == J.COMPLETED and 'Primed' in outcome and final.payload['result']['reply'] == 'OK'
    assert finished == [('SAMPLE', True)] and service.core.due_jobs() == []   # nothing follows
    service.schedule_primer(CLAUDE_KEY, {'mode': 'now'})
    service.dispatch_primer(service.core.due_jobs()[0])
    assert service.runs[-1] == (CLAUDE_KEY, None, None)


def test_run_primer_now_keeps_the_scheduled_primer(service):
    later = service.schedule_primer('STUDIO', {'mode': 'exact', 'time': '04:00'})
    now = service.run_primer_now('STUDIO')
    assert now.mode == 'now' and service.pending_primer('STUDIO').id == later.id
    assert service.running_primer('STUDIO').id == now.id and service.running_primer('SAMPLE') is None
    with pytest.raises(ValueError, match='already running'):
        service.run_primer_now('STUDIO')                                   # no double send
    (due,) = service.core.due_jobs()
    assert due.id == now.id
    service.dispatch_primer(due)
    assert service.runs == [('STUDIO', 'gpt-6-luna', 'low')] and service.running_primer('STUDIO') is None
    assert service.store.get(later.id).state == J.SCHEDULED                 # 04:00 primer untouched
    assert service.last_primer('STUDIO').id == now.id
    with pytest.raises(ValueError):
        service.run_primer_now('CODEX')                                     # legacy home is not active


def test_late_primer_waits_for_approval(service):
    job = service.schedule_primer('LAB', {'mode': 'duration', 'minutes': 1})
    service.core.mono_deadline[job.id] -= 60 + 3600                         # machine asleep for an hour
    assert service.core.due_jobs() == [] and service.store.get(job.id).state == J.MISSED
    assert service.runs == []


def test_primer_sessions_are_marked_and_hidden_by_default(qapp):
    from core.session_indexer import SessionItem
    from core.session_service import mark_primer_sessions
    from ui.session_widget import SessionTableModel, SessionFilter
    folder = str(primer.primer_dir())
    normal = SessionItem('11111111-1111-4111-8111-111111111111', 'SAMPLE', 'Real work', '', None, 'C:/proj')
    by_folder = SessionItem('22222222-2222-4222-8222-222222222222', 'SAMPLE', 'Reply exactly: OK', '', None, folder)
    by_id = SessionItem('33333333-3333-4333-8333-333333333333', CLAUDE_KEY, 'x', '', None, 'C:/other')
    by_id.provider = 'claude'
    mark_primer_sessions([normal, by_folder, by_id], known={('claude', by_id.session_id)})
    assert (normal.is_primer, by_folder.is_primer, by_id.is_primer) == (False, True, True)
    model, proxy = SessionTableModel(), SessionFilter()
    proxy.setSourceModel(model)
    model.set_sessions([normal, by_folder, by_id])
    proxy.invalidateFilter()
    assert proxy.rowCount() == 1
    proxy.include_primer = True
    proxy.invalidateFilter()
    assert proxy.rowCount() == 3 and model.data(model.index(1, 1)).startswith('[Window Primer]')


# ------------------------------------------------------ widget + main window
def test_widget_switch_only_requests_and_reflects_shared_state(qapp):
    from ui.floating_pill import FloatingQuotaPill
    pill = FloatingQuotaPill()
    try:
        requests = []
        pill.keep_toggle_requested.connect(requests.append)
        pill.keep_switch.toggled_by_user.emit(not pill.keep_switch.is_on())
        assert requests == [True] and not pill.keep_switch.is_on()          # state only changes via the service
        pill.set_automation_summary({'keep': {'phase': 'Active', 'mode': 'Unlimited'}})
        assert pill.keep_switch.is_on()
        pill.set_automation_summary({'keep': {'phase': 'Idle'}})
        assert not pill.keep_switch.is_on()
    finally:
        pill.close_pill()


def test_main_window_routes_widget_switch_to_the_ahk_controller(qapp, monkeypatch):
    from core import usage_service
    from ui import main_window
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    window = main_window.MainWindow()
    try:
        calls = []
        monkeypatch.setattr(window.automation.keep, 'start', lambda timed, minutes=None: calls.append(('start', timed)))
        monkeypatch.setattr(window.automation.keep, 'stop', lambda: calls.append(('stop',)))
        window.pill.keep_toggle_requested.emit(True)
        window.pill.keep_toggle_requested.emit(False)
        assert calls == [('start', False), ('stop',)]                    # Unlimited = timed False
        assert [k for k, _ in main_window.PAGES] == ['overview', 'queue', 'sessions', 'agents', 'automations', 'notes',
                                                     'settings']
        assert window.windowTitle() == 'AI Manager + Widget 5.0.0'
    finally:
        window._force_exit = True
        window.session_widget.begin_shutdown()
        window.usage.begin_shutdown()
        window.automation.begin_shutdown()
        window.pill.close_pill()
        window.close()


def test_agent_control_run_now_button_queues_one_primer(qapp, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from core import usage_service
    from core import automation_service as AS
    from ui import main_window
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    monkeypatch.setattr(AS.primer, 'run', lambda *a, **k: pytest.fail('a real primer must not run in tests'))
    window = main_window.MainWindow()
    try:
        window.automation.tick_timer.stop()
        rows, automation = window.agents._primer_rows, window.automation
        asked = []
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No)
        rows['SAMPLE']['run_now'].click()
        assert len(asked) == 1 and 'NOW' in asked[0] and automation.running_primer('SAMPLE') is None   # declined
        monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: QMessageBox.StandardButton.Yes)
        rows['SAMPLE']['run_now'].click()
        job = automation.running_primer('SAMPLE')
        assert job is not None and job.mode == 'now' and automation.pending_primer('SAMPLE') is None
        assert not rows['SAMPLE']['run_now'].isEnabled() and rows['SAMPLE']['state'].text() == 'Running now…'
        assert rows[CLAUDE_KEY]['run_now'].isEnabled()                      # other accounts unaffected
        automation.core.set_paused(True)
        warned = []
        monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **k: warned.append(a[2]))
        rows[CLAUDE_KEY]['run_now'].click()
        assert warned and 'paused' in warned[0] and automation.running_primer(CLAUDE_KEY) is None
    finally:
        window._force_exit = True
        window.session_widget.begin_shutdown()
        window.usage.begin_shutdown()
        window.automation.begin_shutdown()
        window.pill.close_pill()
        window.close()


# --------------------------------------------------------------- brand/icon
def test_icon_is_multi_resolution_and_packaged():
    ico = (Path(__file__).resolve().parents[1] / 'assets' / 'icon.ico').read_bytes()
    reserved, kind, count = struct.unpack('<HHH', ico[:6])
    sizes = [ico[6 + 16 * i] or 256 for i in range(count)]
    assert (reserved, kind) == (0, 1) and {16, 32, 48, 256} <= set(sizes)
    first = struct.unpack('<I', ico[6 + 12:6 + 16])[0]
    assert ico[first:first + 8] == b'\x89PNG\r\n\x1a\n'
    spec = (Path(__file__).resolve().parents[1] / 'AIManager.spec').read_text(encoding='utf-8')
    assert "icon.ico'), 'assets'" in spec and "icon=[str(ROOT / 'assets' / 'icon.ico')]" in spec


# ------------------------------------------------------ Overview & provider
def test_overview_rows_are_stacked_with_allowance_only(qapp):
    from ui.quota_widget import QuotaDashboardWidget
    from core.quota_tracker import ProfileQuotaData
    dash = QuotaDashboardWidget()
    rows = [dash.layout().itemAt(i).widget() for i in range(dash.layout().count())]
    assert [r.profile_key for r in rows] == [CLAUDE_KEY, 'SAMPLE', 'STUDIO', 'LAB']
    card = dash.cards['SAMPLE']
    data = ProfileQuotaData('SAMPLE', 't', '#fff', has_primary_window=True, has_secondary_window=True,
                            is_online=True, five_hour_used_percent=26, weekly_used_percent=69,
                            five_hour_window_minutes=300, weekly_window_minutes=10080)
    data.five_tokens = 1
    data.seven_day_tokens_total = 262_500_000
    data.context_used_percent = 55
    card.update_data(data)
    texts = ' '.join(w.text() for w in card.findChildren(__import__('PyQt6.QtWidgets', fromlist=['QLabel']).QLabel))
    assert '74% left' in texts and '31% left' in texts
    for banned in ('token', 'Token', 'context', 'Context', '262.5M'):
        assert banned not in texts
    # 5h and Weekly sit side by side in the same row
    assert card.five.geometry().top() == card.week.geometry().top() or card.layout().indexOf(card.five) + 1 == \
        card.layout().indexOf(card.week)


def test_provider_identity_colors_are_systematic(qapp):
    from ui.quota_widget import QuotaCardWidget
    from ui.floating_pill import _ProfileCell
    assert QuotaCardWidget(CLAUDE_KEY).provider_color == CLAUDE_COLOR
    for key in ('SAMPLE', 'STUDIO', 'LAB'):
        assert QuotaCardWidget(key).provider_color == CODEX_PROVIDER_COLOR
        assert _ProfileCell(key)._border.name() == CODEX_PROVIDER_COLOR
    assert _ProfileCell(CLAUDE_KEY)._border.name() == CLAUDE_COLOR


def test_overview_fits_a_laptop_viewport_without_scrolling(qapp):
    from PyQt6.QtWidgets import QWidget
    from ui.overview_page import OverviewPage
    from core.usage_service import UsageService
    from core.automation_service import AutomationService
    host = QWidget()
    usage = UsageService(host)
    automation = AutomationService(db_path=None, parent=host)
    page = OverviewPage(usage, automation)
    try:
        page.banner.setVisible(True)                      # worst case: banner shown
        page.resize(1536 - 210, 824 - 30)                 # laptop area minus sidebar and status bar
        page.show()
        qapp.processEvents()
        needed = page.content.sizeHint().height()
        assert needed <= 824 - 30, needed
    finally:
        usage.begin_shutdown()
        automation.begin_shutdown()
        page.close()


def test_installed_startup_uses_private_runtime(monkeypatch):
    from pathlib import Path
    import sys
    root = Path(startup.__file__).resolve().parents[1]
    exe = root / 'runtime' / 'pythonw.exe'
    monkeypatch.setattr(sys, 'executable', str(exe))
    assert startup.current_executable() == str(exe)
    assert startup.command_for(str(exe)) == f'"{exe}" -B "{root / "main.py"}" --startup'
