"""No cross-provider copy/move/import/conversion pathway exists anywhere."""
from pathlib import Path

import pytest

from core import session_transfer, launch
from core.config import CLAUDE_KEY, PROFILES
from core.provider_policy import CrossProviderError, assert_codex_to_codex, copy_targets, assert_session_matches
from core.session_indexer import copy_session, SessionItem
from tests.helpers import SID, transcript


def _snapshot(root):
    return {str(p): p.stat().st_mtime_ns for p in Path(root).rglob('*')}


@pytest.mark.parametrize('source,target', [(CLAUDE_KEY, 'SAMPLE'), ('SAMPLE', CLAUDE_KEY), (CLAUDE_KEY, CLAUDE_KEY)])
def test_copy_refused_both_directions_before_any_write(tmp_path, homes, monkeypatch, source, target):
    transcript(homes[0])
    before = _snapshot(tmp_path)
    touched = []
    monkeypatch.setattr(session_transfer, 'scan_profile_transcripts', lambda *a: touched.append(a) or {})
    ok, message = copy_session(SID, source, target)
    assert not ok and 'Cross-provider' in message
    assert touched == []                       # refused before any filesystem inspection
    assert _snapshot(tmp_path) == before       # and nothing was written


@pytest.mark.parametrize('source,target', [(CLAUDE_KEY, 'STUDIO'), ('STUDIO', CLAUDE_KEY)])
def test_service_level_transfer_refuses_directly(source, target):
    with pytest.raises(CrossProviderError):
        session_transfer.transfer_session(SID, source, target)


def test_move_does_not_exist():
    from core import session_indexer
    assert not hasattr(session_indexer, 'move_session')   # copy only, never move


def test_menus_offer_same_provider_targets_only():
    assert copy_targets('claude', CLAUDE_KEY) == []
    assert CLAUDE_KEY not in copy_targets('codex', 'SAMPLE')
    assert set(copy_targets('codex', 'SAMPLE')) == set(PROFILES) - {'SAMPLE'}
    # A forged "codex" reference pointing at the Claude account gets nothing.
    assert copy_targets('codex', CLAUDE_KEY) == []


def test_session_references_must_match_their_provider():
    assert_session_matches('claude', CLAUDE_KEY)
    assert_session_matches('codex', 'SAMPLE')
    for provider, key in (('claude', 'SAMPLE'), ('codex', CLAUDE_KEY), ('other', 'SAMPLE')):
        with pytest.raises(CrossProviderError):
            assert_session_matches(provider, key)
    # Persisted jobs go through the same check when their argv is built.
    with pytest.raises(CrossProviderError):
        launch.build_argv(launch.LaunchSpec('claude', 'STUDIO', 'resume', SID, 'C:/x'), resolve=False)
    with pytest.raises(CrossProviderError):
        launch.build_argv(launch.LaunchSpec('codex', CLAUDE_KEY, 'resume', SID, 'C:/x'), resolve=False)


def test_explorer_refuses_claude_copy_even_if_invoked_directly(qapp, monkeypatch):
    from ui import session_widget
    warnings = []
    monkeypatch.setattr(session_widget.QMessageBox, 'warning', lambda *a: warnings.append(a[2]))
    monkeypatch.setattr(session_widget, 'copy_session', lambda *a, **k: pytest.fail('copy attempted'))
    widget = session_widget.SessionExplorerWidget()
    try:
        claude = SessionItem(SID, CLAUDE_KEY, 't', '', None, 'C:/x')
        claude.provider = 'claude'
        widget._execute_copy(claude, 'SAMPLE')
        forged = SessionItem(SID, 'SAMPLE', 't', '', None, 'C:/x')
        widget._execute_copy(forged, CLAUDE_KEY)
        assert len(warnings) == 2 and all('Cross-provider' in w for w in warnings)
        assert not widget.table.dragEnabled() and not widget.table.acceptDrops()
    finally:
        widget.begin_shutdown()
        widget.close()


def test_claude_is_never_a_codex_profile():
    assert CLAUDE_KEY not in PROFILES
    with pytest.raises(CrossProviderError):
        assert_codex_to_codex('SAMPLE', CLAUDE_KEY)
