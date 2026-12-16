from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sqlite3
import time
from PyQt6.QtCore import Qt
from core import session_activity as activity
from core.session_indexer import discover_sessions_for_profile, SessionItem
from ui.session_widget import SessionExplorerWidget, SessionTableModel, SessionFilter
from tests.helpers import SID, transcript, make_db, add_goal


def wait_workers(widget, qapp):
    deadline = time.monotonic() + 5
    while widget._workers and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(.005)
    assert not widget._workers


def test_discovery_titles_index_and_state_fallback(homes):
    home, _ = homes
    path = transcript(home)
    items = discover_sessions_for_profile('SAMPLE', True)
    assert len(items) == 1 and not items[0].is_indexed
    assert items[0].thread_name == 'Synthetic conversation'
    assert discover_sessions_for_profile('SAMPLE', False) == []
    with sqlite3.connect(home / 'state_5.sqlite') as db:
        db.execute('CREATE TABLE threads(id TEXT, name TEXT, title TEXT, cwd TEXT, recency_at_ms INTEGER)')
        db.execute('INSERT INTO threads VALUES (?,?,?,?,?)', (SID, 'Saved name', 'Fallback', 'folder', 0))
    assert discover_sessions_for_profile('SAMPLE')[0].thread_name == 'Saved name'
    with path.open('r', encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    rows[0]['payload']['source'] = {'subagent': {}}
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    assert discover_sessions_for_profile('SAMPLE')[0].is_subagent


def test_title_after_first_fifteen_lines(homes):
    home, _ = homes
    path = transcript(home)
    lines = path.read_text(encoding='utf-8').splitlines()
    path.write_text(lines[0] + '\n' + '\n'.join(json.dumps({'type': 'turn_context'}) for _ in range(20)) +
                    '\n' + lines[1] + '\n', encoding='utf-8')
    assert activity.transcript_metadata(path)['title'] == 'Synthetic conversation'


def test_unchanged_transcript_never_reopened_and_append_refreshes(homes, monkeypatch):
    home, _ = homes
    path = transcript(home)
    before = activity.transcript_metadata(path)
    original = Path.open
    def guarded(p, *args, **kwargs):
        if p == path:
            raise AssertionError('Unchanged transcript reopened')
        return original(p, *args, **kwargs)
    with monkeypatch.context() as context:
        context.setattr(Path, 'open', guarded)
        assert activity.transcript_metadata(path) is before
    transcript(home, messages=2)
    assert activity.transcript_metadata(path)['event'] > before['event']


def test_activity_precedence_clock_skew_and_timezone():
    now = datetime(2026, 9, 9, 12, tzinfo=timezone.utc)
    conversation, goal_time = now - timedelta(hours=2), now - timedelta(minutes=5)
    chosen, tooltip = activity.resolve_activity({'event': conversation, 'mtime': now}, {},
                                                {'updated_at_ms': int(goal_time.timestamp()*1000)},
                                                (now + timedelta(days=3)).isoformat(), now)
    assert chosen == goal_time and 'clock ahead' in tooltip
    assert activity.parse_time('2026-09-09T14:00:00+02:00') == now
    assert activity.parse_time('2026-09-09T12:00:00') == now
    assert activity.resolve_activity({}, {}, {}, None, now)[0] is None
    assert activity.resolve_activity({'mtime': now}, {}, {}, None, now)[0] == now


def test_recent_goal_beats_old_session_creation(homes):
    home, _ = homes
    transcript(home)
    make_db(home)
    add_goal(home, status='active')
    updated = datetime.now(timezone.utc) - timedelta(minutes=1)
    with sqlite3.connect(home / 'goals_1.sqlite') as db:
        db.execute('UPDATE thread_goals SET updated_at_ms=?', (int(updated.timestamp()*1000),))
    item = discover_sessions_for_profile('SAMPLE')[0]
    assert item.goal_status == 'active'
    assert abs((item.updated_at_dt - updated).total_seconds()) < 1


def test_table_filter_does_not_rebuild_model(qapp):
    model = SessionTableModel()
    proxy = SessionFilter()
    proxy.setSourceModel(model)
    now = datetime.now(timezone.utc)
    sessions = [SessionItem(str(i), 'SAMPLE', f'Conversation {i}', '', now - timedelta(minutes=i),
                            'C:/fixture', is_indexed=i % 2 == 0) for i in range(1000)]
    model.set_sessions(sessions)
    resets = []
    model.modelReset.connect(lambda: resets.append(True))
    proxy.query = 'conversation 999'
    proxy.invalidateFilter()
    assert proxy.rowCount() == 1 and not resets
    proxy.query = ''
    proxy.include_unindexed = False
    proxy.invalidateFilter()
    assert proxy.rowCount() == 500
    proxy.sort(4, Qt.SortOrder.DescendingOrder)
    assert proxy.index(0, 0).data(Qt.ItemDataRole.UserRole).session_id == '0'


def test_explorer_async_sort_preference_and_selection(qapp, homes):
    transcript(homes[0])
    widget = SessionExplorerWidget()
    try:
        widget.refresh_sessions()                # loads on first show in the app
        wait_workers(widget, qapp)
        assert widget.unindexed_check.isChecked()
        assert widget.proxy.rowCount() == 1
        assert widget.table.horizontalHeader().sortIndicatorSection() == 4
        assert widget.table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        widget.table.selectRow(0)
        widget.refresh_sessions()
        wait_workers(widget, qapp)
        assert widget._get_selected_session().session_id == SID
        widget.table.sortByColumn(1, Qt.SortOrder.AscendingOrder)
        widget.unindexed_check.setChecked(False)
        assert widget.proxy.rowCount() == 0
        assert 'hidden by index filter' in widget.count_label.text()
        widget.begin_shutdown()
        second = SessionExplorerWidget()
        try:
            second.refresh_sessions()
            wait_workers(second, qapp)
            assert not second.unindexed_check.isChecked()
            assert second.table.horizontalHeader().sortIndicatorSection() == 1
            assert second.table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
        finally:
            second.begin_shutdown()
            wait_workers(second, qapp)
            second.close()
    finally:
        widget.begin_shutdown()
        wait_workers(widget, qapp)
        widget.close()
