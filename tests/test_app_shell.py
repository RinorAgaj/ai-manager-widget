"""Single instance, one shared poller, widget rendering and strip."""
import time
import uuid

import pytest

from core import single_instance
from core.quota_tracker import ProfileQuotaData


def test_single_instance_isolation(monkeypatch):
    if not __import__('sys').platform.startswith('win'):
        pytest.skip('Windows mutexes')
    monkeypatch.setattr(single_instance, 'MUTEX_NAME', 'Local\\AIManagerPublicTest-' + uuid.uuid4().hex)
    monkeypatch.setattr(single_instance, '_HANDLES', [])
    assert single_instance.acquire() == single_instance.PRIMARY
    assert single_instance.acquire() == single_instance.ALREADY_RUNNING
    single_instance.release_instance()


def test_main_window_owns_exactly_one_poller_shared_with_the_widget(qapp, monkeypatch):
    from core import usage_service
    from ui import main_window
    created = []
    original = usage_service.UsageService.__init__

    def counting(self, *a, **k):
        created.append(self)
        original(self, *a, **k)
    monkeypatch.setattr(usage_service.UsageService, '__init__', counting)
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    window = main_window.MainWindow()
    try:
        window.pill.set_pill_visible(False)
        window.pill.set_pill_visible(True)
        window.show_window()
        assert any(action.text() == 'Open Notes' for action in window.tray_icon.contextMenu().actions())
        window.pill.open_notes_requested.emit()
        assert window.stack.currentWidget() is window.notes_host and window.notes_host.isAncestorOf(window.notes)
        window.go_to('overview')
        window.open_notes()
        assert window.stack.currentWidget() is window.notes_host and window.notes_host.isAncestorOf(window.notes)
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QMenu
        widget_actions = []
        monkeypatch.setattr(QMenu, 'exec', lambda menu, *_: widget_actions.extend(a.text() for a in menu.actions()))
        window.pill._show_context_menu(QPoint(0, 0))
        assert 'Open Notes' in widget_actions
        window.report_unexpected_error('Unexpected error (ValueError: boom). AI Manager kept running.')
        assert window.status_label.text().startswith('Unexpected error (ValueError: boom)')
        window.hide()
        assert len(created) == 1
        data = ProfileQuotaData(profile_key='SAMPLE', display_name='t', color='#fff', has_primary_window=True,
                                is_online=True, five_hour_used_percent=40)
        window.usage.account_updated.emit('SAMPLE', data)
        assert window.pill._cells['SAMPLE'].five_label.text() == '5h 60%'
        assert window.overview.cards.cards['SAMPLE'].five_h_val.text() == '60% left'
        from core import power
        from PyQt6.QtWidgets import QPushButton
        opened = []
        monkeypatch.setattr(power, 'open_in_vscode', lambda directory: opened.append(directory) or 'Opened in VS Code.')
        monkeypatch.setattr(power, 'open_terminal', lambda *_args: pytest.fail('Widget opened a terminal'))
        window.agents.project_dir.setText('C:/configured/Studio')
        pill = window.pill
        pill.open_tx_button.click()
        next(button for button in window.agents.findChildren(QPushButton)
             if button.text() == 'Open Project in VS Code').click()
        assert opened == ['C:/configured/Studio'] * 2
        assert (pill.width(), pill.height()) == (340, 232)
        assert pill.open_tx_button.text() == 'VS'
        assert pill.strip_label.geometry().right() < pill.open_tx_button.geometry().left()
        assert pill.open_tx_button.geometry().right() < pill.open_term_button.geometry().left()
        assert pill.open_term_button.geometry().right() < pill.width()
        assert all(cell.geometry().bottom() < pill.open_tx_button.geometry().top()
                   for cell in pill._cells.values())
        terminals = []
        monkeypatch.setattr(power, 'open_terminal', lambda directory, title='': terminals.append((directory, title))
                            or 'Opened a terminal.')
        pill.open_term_button.click()
        next(button for button in window.agents.findChildren(QPushButton)
             if button.text() == 'Open Project in Terminal').click()
        assert terminals == [('C:/configured/Studio', 'Project Terminal')] * 2
        assert opened == ['C:/configured/Studio'] * 2                     # Open T never opens VS Code
        assert pill.open_term_button.text() == 'T'
        assert pill.open_term_button.toolTip() == 'Open Project in Terminal'
        import ui.floating_pill as pill_mod
        src = open(pill_mod.__file__, encoding='utf-8').read()
        for forbidden in ('UsageService', 'codex_usage', 'claude_usage', 'app-server', 'subprocess'):
            assert forbidden not in src
    finally:
        window._force_exit = True
        window.session_widget.begin_shutdown()
        window.usage.begin_shutdown()
        window.automation.begin_shutdown()
        window.pill.close_pill()
        window.close()


def test_claude_cell_identity_and_expired_window(qapp):
    from ui.floating_pill import FloatingQuotaPill
    pill = FloatingQuotaPill()
    try:
        cell = pill._cells['CLAUDE']
        assert cell._border.name() == '#ff9e3d' and cell.name_label.text() == 'Claude'
        q = ProfileQuotaData(profile_key='CLAUDE', display_name='Claude', color='#ff9e3d', provider='claude',
                             source='claude-statusline', has_primary_window=True, is_stale=True,
                             five_hour_used_percent=30, five_hour_reset_timestamp=int(time.time()) - 5)
        q.last_success = q.last_updated
        pill.update_single('CLAUDE', q)
        assert cell.five_label.text() == '5h reset' and cell.five_cd_label.text() == 'refresh pending'
        assert cell.five_bar.value() == 0             # never implies a full allowance
        pill.update_single('CLAUDE', None)
        assert cell.five_label.text() == '5h --%'
    finally:
        pill.close_pill()


def test_automation_strip_is_compact_and_fixed(qapp):
    from ui.floating_pill import FloatingQuotaPill
    from types import SimpleNamespace
    pill = FloatingQuotaPill()
    try:
        height = pill.strip_label.height()
        job = SimpleNamespace(title='Studio resume', local_text='Wed 2026-09-23 23:00:00 CEST')
        pill.set_automation_summary({'keep': {'phase': 'Active', 'mode': 'Timed', 'remainingMs': 5_400_000},
                                     'agent': (job, 3700), 'message': (job, 600), 'power': None, 'review': 1,
                                     'paused': False})
        text = pill._strip_text          # full content; the label elides to its real width
        assert pill.strip_label.text() == text or pill.strip_label.text().endswith('…')
        # 4.1 strip: Keep ON/OFF, next agent/power, review count.
        assert 'Keep ON 1h 30m' in text and 'Agent 1h 01m' in text and 'Msg 10m' in text and '⚠ 1' in text
        assert pill.keep_switch.is_on()
        assert pill.strip_label.height() == height and 'Studio resume' in pill.strip_label.toolTip()
        pill.set_automation_summary({'keep': {'phase': 'Idle'}, 'paused': True})
        text = pill._strip_text
        assert text.startswith('⏸') and 'Keep OFF' in text
        assert not pill.keep_switch.is_on()
    finally:
        pill.close_pill()
