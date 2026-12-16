"""4.6: Continue at reset, in-widget notifications, saved/multi messages, and the
lighter backend (lazy pages, store cache, direct codex.exe, notes scan)."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import automation_service as AS, cli_resolver, jobs as J, session_queue as Q
from core.config import CLAUDE_KEY, load_settings
from core.notifications import NotificationCenter
from core.quota_tracker import ProfileQuotaData

T1 = '00000001-1111-4000-8000-000000000001'
C1 = '00000004-1111-4000-8000-000000000004'
ROOT = Path(__file__).resolve().parents[1]


def iso(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(epoch)) + '.000Z'


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    return path


def claude_limit_row(at, resets, kind='five_hour'):
    # shape of the real record written by Claude Code 2.1.3xx on a refused request
    return {'type': 'assistant', 'timestamp': iso(at), 'isApiErrorMessage': True, 'error': 'rate_limit',
            'quotaLimits': {'status': 'rejected', 'resetsAt': resets, 'rateLimitType': kind},
            'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': "You've hit your 5-hour limit"}]}}


def claude_text_row(at, text, role='assistant'):
    return {'type': role, 'timestamp': iso(at), 'permissionMode': 'bypassPermissions' if role == 'user' else None,
            'message': {'role': role, 'content': [{'type': 'text', 'text': text}] if role == 'assistant' else text}}


def codex_tokens_row(at, primary, secondary=10, reset_p=None, reset_s=None):
    return {'type': 'event_msg', 'timestamp': iso(at), 'payload': {'type': 'token_count', 'rate_limits': {
        'primary': {'used_percent': primary, 'resets_at': reset_p}, 'secondary': {'used_percent': secondary,
                                                                                 'resets_at': reset_s},
        'rate_limit_reached_type': None}}}


@pytest.fixture
def service(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_resolver, 'claude_argv', lambda args: ['claude.exe'] + args)
    monkeypatch.setattr(cli_resolver, 'codex_argv', lambda args: ['codex.exe'] + args)
    svc = AS.AutomationService(db_path=tmp_path / 'jobs.db')
    svc.tick_timer.stop()
    svc.limit_timer.stop()
    events = []
    svc.notification.connect(events.append)
    svc.events = events
    yield svc
    svc.begin_shutdown()


# ------------------------------------------------------- limit detection
def test_claude_session_that_stopped_at_its_limit_is_found(tmp_path):
    now = time.time()
    path = write_jsonl(tmp_path / 'c.jsonl', [claude_text_row(now - 600, 'go on', 'user'),
                                              claude_limit_row(now - 500, now + 3600)])
    session = Q.QueueSession('claude', CLAUDE_KEY, C1, 't', transcript=str(path))
    limit = Q.limit_state(session, now)
    assert limit['window'] == 'five' and limit['resets_at'] == pytest.approx(now + 3600)
    assert session.permission == 'bypass'                      # read from the same tail
    assert 'Hit the 5-hour limit' in Q.limit_text(limit, now)
    write_jsonl(path, [claude_limit_row(now - 500, now + 3600), claude_text_row(now - 100, 'continued fine')])
    assert Q.limit_state(session, now) is None                 # it moved on after the limit
    write_jsonl(path, [claude_limit_row(now - 90000, now - 50 * 3600, 'seven_day')])
    assert Q.limit_state(session, now) is None                 # long over: no stale badge


def test_codex_session_at_100_percent_is_found_with_its_own_reset(tmp_path):
    now = time.time()
    path = write_jsonl(tmp_path / 'r.jsonl', [codex_tokens_row(now - 300, 40), codex_tokens_row(now - 60, 100,
                                                                                                 reset_p=now + 900)])
    session = Q.QueueSession('codex', 'SAMPLE', T1, 't', transcript=str(path))
    assert Q.limit_state(session, now) == {'window': 'five', 'resets_at': now + 900, 'at': pytest.approx(now - 60, 1)}
    write_jsonl(path, [codex_tokens_row(now - 60, 30, secondary=100, reset_s=now + 86400)])
    assert Q.limit_state(session, now)['window'] == 'week'
    write_jsonl(path, [codex_tokens_row(now - 60, 99.0)])
    assert Q.limit_state(session, now) is None


def test_continue_is_sent_two_or_more_minutes_after_the_reset():
    now = 1_800_000_000.0
    limit = {'window': 'five', 'resets_at': now + 1000}
    due, why = Q.continue_due(limit, None, 3, now)
    assert due == now + 1000 + 180 and 'reset' in why
    due, _ = Q.continue_due(limit, None, 0, now)
    assert due == now + 1000 + 120                              # never less than 2 minutes
    quota = ProfileQuotaData('SAMPLE', 't', '#fff')
    quota.five_hour_reset_timestamp, quota.five_hour_used_percent = now + 5000, 100
    assert Q.continue_due(limit, quota, 3, now)[0] == now + 5000 + 180   # the account is still used up: later reset
    assert Q.continue_due({'window': 'five', 'resets_at': now - 600}, None, 3, now) == (now, 'the 5-hour limit has already reset')
    near = Q.continue_due({'window': 'five', 'resets_at': now - 30}, None, 3, now)[0]
    assert near == now - 30 + 180                                # just reset: still waits the offset
    with pytest.raises(ValueError):
        Q.continue_due({'window': 'five', 'resets_at': None}, None, 3, now)


def test_reply_and_limit_are_found_only_after_the_message(tmp_path):
    now = time.time()
    claude = write_jsonl(tmp_path / 'c.jsonl', [
        claude_text_row(now - 900, 'old answer'), {'type': 'system', 'subtype': 'turn_duration', 'timestamp': iso(now - 899)},
        claude_text_row(now - 10, 'Continue', 'user'), claude_text_row(now - 5, 'Done with step 3.')])
    assert Q.find_reply('claude', str(claude), now - 20) is None   # the turn has not ended yet
    with claude.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type': 'system', 'subtype': 'turn_duration', 'timestamp': iso(now - 2)}) + '\n')
    assert Q.find_reply('claude', str(claude), now - 20) == {'kind': 'reply', 'text': 'Done with step 3.',
                                                              'at': pytest.approx(now - 5, 1)}
    write_jsonl(claude, [claude_limit_row(now - 3, now + 600)])
    assert Q.find_reply('claude', str(claude), now - 20)['kind'] == 'limit'
    codex = write_jsonl(tmp_path / 'r.jsonl', [
        {'type': 'event_msg', 'timestamp': iso(now - 900), 'payload': {'type': 'task_complete', 'last_agent_message': 'old'}},
        {'type': 'event_msg', 'timestamp': iso(now - 3), 'payload': {'type': 'task_complete', 'last_agent_message': 'new'}}])
    assert Q.find_reply('codex', str(codex), now - 20)['text'] == 'new'


# -------------------------------------------------- notifications (core)
def test_delivered_message_reply_becomes_one_notification(service, tmp_path, monkeypatch):
    path = tmp_path / 'r.jsonl'
    write_jsonl(path, [])
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: {'pid': 5, 'created': 1, 'exe': 'claude.exe', 'console': True})
    from core import console_input
    monkeypatch.setattr(console_input, 'send', lambda *a, **k: None)
    session = {'provider': 'claude', 'account': CLAUDE_KEY, 'session_id': C1, 'title': 'Fix parser', 'cwd': str(tmp_path),
               'transcript': str(path)}
    service.schedule_message(session, 'Continue', {'mode': 'now'})
    job = service.core.due_jobs()[0]
    service.dispatch_message(job)
    assert service.store.get(job.id).payload['watch']['since'] <= time.time()
    service._track_replies()
    assert not [e for e in service.events if e['kind'] == 'reply']
    now = time.time()
    write_jsonl(path, [claude_text_row(now, 'All tests pass now.'),
                       {'type': 'system', 'subtype': 'turn_duration', 'timestamp': iso(now + 1)}])
    service._replies_at = 0
    service._track_replies()
    replies = [e for e in service.events if e['kind'] == 'reply']
    assert len(replies) == 1 and replies[0]['body'] == 'All tests pass now.' and 'Fix parser' in replies[0]['title']
    service._replies_at = 0
    service._track_replies()
    assert len([e for e in service.events if e['kind'] == 'reply']) == 1      # watched once, then done


def test_job_state_changes_become_notifications_but_history_does_not(service, monkeypatch):
    old = service.store.add(J.KIND_POWER, time.time(), 'now', {'action': 'sleep'})
    service.store.transition(old.id, J.SCHEDULED, J.COMPLETED, outcome='earlier')
    service._emit_if_changed()                       # first look: nothing announced
    assert service.events == []
    job = service.store.add(J.KIND_MESSAGE, time.time() + 60, 'duration', {'session': {'title': 'x'}}, title='Message → x')
    service._emit_if_changed()
    service.store.transition(job.id, J.SCHEDULED, J.MISSED, outcome='late')
    service._emit_if_changed()
    assert [(e['kind'], e['title']) for e in service.events] == [('review', 'Message → x')]
    service.store.transition(job.id, J.MISSED, J.CANCELLED, outcome='Cancelled by user')
    service._emit_if_changed()
    assert len(service.events) == 1                  # cancelling is not news


def test_limit_watch_announces_open_sessions_that_stopped(service, monkeypatch):
    now = time.time()
    payload = {'provider': 'codex', 'account': 'SAMPLE', 'session_id': T1, 'title': 'Soak test'}
    service._emit_session_event({'kind': 'limit', 'limit': {'window': 'five', 'resets_at': now + 600}}, payload)
    event = service.events[-1]
    assert event['kind'] == 'limit' and event['limit']['resets_at'] == now + 600 and event['session'] == payload
    assert event['key'] == f'limit:codex:SAMPLE:{T1}:{now + 600}'


def test_notification_center_persists_dedupes_and_counts(tmp_path, qapp):
    center = NotificationCenter(tmp_path / 'n.json')
    assert center.add({'kind': 'reply', 'title': 'A replied', 'key': 'k1'})
    assert center.add({'kind': 'reply', 'title': 'again', 'key': 'k1'}) is None
    center.add({'kind': 'weird', 'title': 'B'})
    assert center.unread() == 2 and center.items[0]['kind'] == 'info'
    again = NotificationCenter(tmp_path / 'n.json')
    assert again.unread() == 2 and [i['title'] for i in again.items] == ['B', 'A replied']
    again.mark_all_read()
    assert again.unread() == 0
    again.remove(again.items[0]['id'])
    assert len(again.items) == 1
    again.clear()
    assert NotificationCenter(tmp_path / 'n.json').items == []


# ------------------------------------------------------------------ UI
@pytest.fixture
def window(qapp, monkeypatch):
    from core import usage_service
    from ui import main_window
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    monkeypatch.setattr(Q, 'discover', lambda *a, **k: ([], [], []))
    win = main_window.MainWindow()
    win.automation.tick_timer.stop()
    win.automation.limit_timer.stop()
    yield win
    win._force_exit = True
    if win._quick_notes is not None:
        win._quick_notes.shutdown()
    if win._queue_window is not None:
        win._queue_window.close()
    if win._session_widget is not None:
        win._session_widget.begin_shutdown()
    win.usage.begin_shutdown()
    win.automation.begin_shutdown()
    win.pill.close_pill()
    win.close()


def test_tray_start_builds_no_pages_until_they_are_needed(window, monkeypatch):
    from core import codex_usage
    assert window._built == {} and window._notes is None and window._queue_window is None
    monkeypatch.setattr(codex_usage, 'list_models', lambda *a, **k: pytest.fail('model lists at tray start'))
    window.pill.open_term_button.isEnabled()
    window.go_to('queue')
    assert set(window._built) == {'queue'}
    window.show_window()
    assert 'overview' not in window._built or window.stack.currentWidget() is window._built['queue']
    assert window.notes.store is not None and 'notes' in window._built      # built on first use


def test_widget_bell_shows_a_red_dot_for_unread_and_opens_the_box(window, qapp, monkeypatch):
    from ui import notifications_popup
    pill = window.pill
    assert (pill.open_tx_button.text(), pill.open_term_button.text()) == ('VS', 'T')
    assert pill.bell_button.unread() == 0
    window.notifications.add({'kind': 'reply', 'title': 'Studio replied', 'body': 'done', 'key': 'x'})
    assert pill.bell_button.unread() == 1 and '1 new' in pill.bell_button.toolTip()
    shown = []
    monkeypatch.setattr(notifications_popup.NotificationsPopup, 'show', lambda self: shown.append(self))
    pill.bell_button.click()
    popup = shown[0]
    assert popup.scroll.widget().findChildren(notifications_popup.QLabel)
    assert window.notifications.unread() == 0 and pill.bell_button.unread() == 0


def test_limit_notification_offers_continue_at_reset(window, qapp, monkeypatch):
    from PyQt6.QtWidgets import QPushButton, QMessageBox
    from ui import notifications_popup
    now = time.time()
    payload = {'provider': 'codex', 'account': 'SAMPLE', 'session_id': T1, 'title': 'Soak test', 'cwd': '',
               'transcript': '', 'permission': 'bypass'}
    window.notifications.add({'kind': 'limit', 'title': 'Soak test stopped', 'body': 'x', 'session': payload,
                              'limit': {'window': 'five', 'resets_at': now + 600}, 'key': 'L'})
    monkeypatch.setattr(notifications_popup.NotificationsPopup, 'show', lambda self: None)
    monkeypatch.setattr(Q, 'live_lookup', lambda *a: None)
    window.queue_window.open = lambda: None
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: 0)
    monkeypatch.setattr(QMessageBox, 'clickedButton', lambda self: next(b for b in self.buttons() if b.text() == 'Schedule'))
    monkeypatch.setattr('ui.setup.ask', lambda *args: True)
    window.open_notifications()
    button = next(b for b in window._popup.findChildren(QPushButton) if b.text() == 'Continue at reset')
    button.click()
    jobs = window.automation.store.list(kinds={J.KIND_MESSAGE})
    assert len(jobs) == 1 and jobs[0].payload['message'] == 'Continue'
    assert jobs[0].due_at == pytest.approx(now + 600 + 180, abs=2)          # reset + 3 min
    assert jobs[0].payload['permission'] == 'bypass' and jobs[0].confirmation   # as it last ran, recorded


def test_queue_card_badge_bulk_continue_and_multi_message(window, qapp, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from ui import session_queue as UQ
    now = time.time()

    def qs(sid, title, limit=None):
        s = Q.QueueSession('codex', 'SAMPLE', sid, title, 'C:\\proj', now - 60, '')
        s.limit = limit
        return s
    a = qs(T1, 'A', {'window': 'five', 'resets_at': now + 600})
    b = qs('22222222-3333-4444-5555-666666666666', 'B', {'window': 'five', 'resets_at': now + 1200})
    c = qs('33333333-3333-4444-5555-666666666666', 'C')
    panel = window.queue_panel
    panel._loaded(([], [a, b, c], []))
    cards = list(panel._cards())
    assert [bool(card.findChildren(UQ.QPushButton)) for card in cards] == [True, True, False]
    assert panel.continue_all.isVisible() is False or panel.continue_all.text().endswith('(2)')
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: 0)
    monkeypatch.setattr(QMessageBox, 'clickedButton', lambda self: next(x for x in self.buttons() if x.text() == 'Schedule'))
    panel._continue_all()
    jobs = sorted(window.automation.store.list(kinds={J.KIND_MESSAGE}), key=lambda j: j.due_at)
    assert [round(j.due_at - now) for j in jobs] == [780, 1380]
    panel.select_button.setChecked(True)
    for card in panel._cards():
        if card.session.title == 'C':
            card.check.setChecked(True)
    assert panel.message_selected.isEnabled() and panel.message_selected.text() == 'Message 1 selected…'
    dialog = UQ.MultiMessageDialog([c, a], window.automation, window.usage)
    dialog.message.setPlainText('Status update please')
    dialog._schedule()
    assert len(dialog.jobs) == 2 and dialog.result() == 1


def test_saved_messages_are_shared_and_writes_never_clobber_each_other(window, qapp):
    from ui import session_queue as UQ
    from PyQt6.QtWidgets import QPlainTextEdit
    editor = QPlainTextEdit()
    row = UQ.PresetRow(editor)
    editor.setPlainText('Run the verifier and report')
    row._save()
    assert UQ.preset_messages()[0] == 'Run the verifier and report'
    row.combo.setCurrentIndex(1)
    row._insert(1)
    assert editor.toPlainText() == 'Run the verifier and report'
    agents = window.agents
    agents._primer_models('SAMPLE', [{'id': 'gpt-6-luna', 'efforts': ['low'], 'description': 'affordable'},
                                    {'id': 'gpt-6.2-sol', 'efforts': ['low', 'medium'], 'description': 'Fast'}])
    agents._primer_rows['SAMPLE']['model'].setCurrentIndex(agents._primer_rows['SAMPLE']['model'].findData('gpt-6.2-sol'))
    window.settings_page._interval_changed()                         # another page saves later
    settings = load_settings()
    assert settings['primer']['SAMPLE']['model'] == 'gpt-6.2-sol'       # not undone by the Settings page
    assert 'codex_poll_seconds' in settings['usage'] and 'Run the verifier and report' in settings['prompt_presets']
    row._forget()
    assert 'Run the verifier and report' not in UQ.preset_messages()


# ------------------------------------------------------------ backend
def test_store_cache_sees_other_writers_and_rolls_back_failures(tmp_path):
    store = J.JobStore(tmp_path / 'j.db')
    job = store.add(J.KIND_POWER, time.time() + 60, 'duration', {'n': 1})
    assert store.get(job.id).state == J.SCHEDULED
    other = J.JobStore(tmp_path / 'j.db')                              # e.g. a worker's connection
    other.transition(job.id, J.SCHEDULED, J.CANCELLED, outcome='x')
    assert store.get(job.id).state == J.CANCELLED                       # data_version noticed it
    before = store.revision
    with pytest.raises(sqlite3.IntegrityError):
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO jobs (id, kind, state, created_at, updated_at, due_at, mode, payload) '
                       'VALUES (?, ?, ?, 0, 0, 0, ?, ?)', (job.id, 'enter', 'scheduled', 'now', 'x'))
    assert not store._db.in_transaction and store.revision == before   # rolled back, connection reusable
    assert store.count() == 1


def test_tick_runs_no_sql_while_nothing_changes(service, monkeypatch):
    service.tick()
    calls = []
    real = service.store._open
    monkeypatch.setattr(service.store, '_open', lambda: calls.append(1) or real())
    db = service.store._db
    executed = []
    service.store._db = type('Spy', (), {'execute': lambda self, sql, *a: executed.append(sql) or db.execute(sql, *a),
                                         'in_transaction': property(lambda self: db.in_transaction)})()
    for _ in range(5):
        service.tick()
    service.store._db = db
    assert calls == [] and all(sql == 'PRAGMA data_version' for sql in executed)


def test_codex_runs_natively_without_node_when_installed(tmp_path, monkeypatch):
    monkeypatch.setenv('APPDATA', str(tmp_path))
    package, triple = cli_resolver._codex_target()
    exe = tmp_path / 'npm/node_modules/@openai/codex/node_modules/@openai' / package / 'vendor' / triple / 'bin/codex.exe'
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b'')
    assert cli_resolver.codex_argv(['app-server']) == [str(exe), 'app-server']
    env = cli_resolver.codex_package_env({'CODEX_MANAGED_BY_BUN': '1'})
    assert env['CODEX_MANAGED_BY_NPM'] == '1' and 'CODEX_MANAGED_BY_BUN' not in env
    assert env['CODEX_MANAGED_PACKAGE_ROOT'].lower().endswith(os.path.join('@openai', 'codex'))
    exe.unlink()
    node = tmp_path / 'npm/node.exe'
    node.write_bytes(b'')
    js = tmp_path / 'npm/node_modules/@openai/codex/bin/codex.js'
    js.parent.mkdir(parents=True)
    js.write_text('')
    assert cli_resolver.codex_argv(['x']) == [str(node), str(js), 'x']       # fallback stays


def test_notes_scan_needs_no_per_file_resolve(tmp_path, monkeypatch):
    from core.notes_store import NotesStore
    root = tmp_path / 'notes'
    (root / 'Group').mkdir(parents=True)
    (root / '.trash').mkdir()
    (root / 'a.md').write_text('a', encoding='utf-8')
    (root / 'Group' / 'b.txt').write_text('b', encoding='utf-8')
    (root / '.hidden.md').write_text('h', encoding='utf-8')
    (root / '.trash' / 'gone.md').write_text('g', encoding='utf-8')
    store = NotesStore(root, tmp_path / 'meta.json')
    assert set(store.notes) == {'a.md', 'Group/b.txt', '.trash/gone.md'} and store.groups == ['Group']
    calls = []
    real = Path.resolve
    monkeypatch.setattr(Path, 'resolve', lambda self, *a, **k: calls.append(self) or real(self, *a, **k))
    store.scan()
    assert len(calls) <= 2                                              # root-level checks only


def test_typing_helper_starts_without_qt(tmp_path):
    spec = tmp_path / 'x.console.json'
    spec.write_text(json.dumps({'pid': 4, 'created': 1, 'exe': 'nothing.exe', 'steps': [{'type': 'enter'}]}))
    probe = ('import runpy, sys; sys.argv = ["main.py", "--console-send", sys.argv[1]]\n'
             'try:\n    runpy.run_path(r"%s", run_name="__main__")\n'
             'except SystemExit:\n    pass\nprint("QT" if any(m.startswith("PyQt6") for m in sys.modules) else "NOQT")'
             % (ROOT / 'main.py'))
    out = subprocess.run([sys.executable, '-c', probe, str(spec)], capture_output=True, text=True, timeout=60,
                         cwd=str(tmp_path))
    assert out.stdout.strip().endswith('NOQT'), out.stderr
    assert json.loads(Path(str(spec) + '.result').read_text())['ok'] is False
