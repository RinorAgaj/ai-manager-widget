from datetime import datetime, timezone, timedelta
import json
from unittest.mock import Mock
from types import SimpleNamespace
import pytest
from core import session_transfer as transfer
from core.session_indexer import copy_session
from ui.main_window import MainWindow
from tests.helpers import SID, transcript


def test_cleanup_retains_recent_and_unresolved_operations(homes):
    home, _ = homes
    now = datetime.now(timezone.utc)
    for i in range(13):
        path = home / transfer.BACKUPS / f'operation-{i:02d}'
        path.mkdir(parents=True)
        (path / 'operation.json').write_text(json.dumps({'status': 'complete',
            'created': (now - timedelta(days=60)).isoformat()}), encoding='utf-8')
    pending = home / transfer.BACKUPS / 'pending'
    pending.mkdir()
    (pending / 'operation.json').write_text(json.dumps({'status': 'pending'}), encoding='utf-8')
    candidates = transfer.cleanup_candidates(home, now)
    assert len(candidates) == 3 and pending not in candidates
    with pytest.raises(ValueError, match='confirmation'):
        transfer.cleanup_backups(home, candidates)
    with pytest.raises(ValueError, match='protected'):
        transfer.cleanup_backups(home, [pending], confirmed=True)
    assert transfer.cleanup_backups(home, candidates, confirmed=True) == 3
    assert pending.exists()
    assert len(transfer.operations(home)) == 11


def test_tampered_recovery_cannot_target_other_files(homes):
    source, dest = homes
    transcript(source)
    assert copy_session(SID, 'SAMPLE', 'LAB')[0]
    operation, data = transfer.operations(dest)[0]
    protected = dest / 'unrelated.txt'
    protected.write_text('sentinel', encoding='utf-8')
    data['files'][0]['target'] = 'unrelated.txt'
    transfer.save_journal(operation, data)
    with pytest.raises(ValueError, match='Invalid recovery'):
        transfer.restore_operation(dest, operation, confirmed=True)
    assert protected.read_text(encoding='utf-8') == 'sentinel'


def test_shutdown_waits_for_both_worker_types(monkeypatch):
    usage, automation, explorer = Mock(), Mock(), Mock()
    host = SimpleNamespace(usage=usage, automation=automation, _session_widget=explorer, _quit_timer=Mock(),
                           pill=Mock(), _save_main_settings=Mock(), _quick_notes=None, _queue_window=None)
    quit_app = Mock()
    monkeypatch.setattr('ui.main_window.QApplication.quit', quit_app)
    usage.has_running_workers.return_value = True          # a usage poll is still running
    automation.has_running_workers.return_value = False
    explorer.has_running_workers.return_value = False
    MainWindow._finish_quit(host)
    quit_app.assert_not_called()
    usage.has_running_workers.return_value = False
    explorer.has_running_workers.return_value = True
    MainWindow._finish_quit(host)
    quit_app.assert_not_called()
    explorer.has_running_workers.return_value = False
    MainWindow._finish_quit(host)
    quit_app.assert_called_once()
    host.pill.close_pill.assert_called_once()
