"""4.4 Quick Notes: one Notes view that moves between AI Manager and a small window."""
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox


@pytest.fixture
def window(qapp, monkeypatch):
    from core import usage_service
    from ui import main_window
    monkeypatch.setattr(usage_service.UsageService, 'start', lambda self: None)
    win = main_window.MainWindow()
    root = win.notes.store.root
    (root / 'Alpha.md').write_text('# Alpha\n\nfirst note\n', encoding='utf-8')
    (root / 'Beta.md').write_text('# Beta\n\nsecond note\n', encoding='utf-8')
    win.notes.rescan()
    win.notes.select_note(win.notes.store.key_for(root / 'Alpha.md'))
    win.notes.set_mode('raw')
    yield win
    win._force_exit = True
    win.quick_notes.shutdown()
    win.session_widget.begin_shutdown()
    win.usage.begin_shutdown()
    win.automation.begin_shutdown()
    win.pill.close_pill()
    win.close()


def settle(qapp):
    """Run deferred work (QTimer.singleShot(0) and the page's _defer)."""
    for _ in range(4):
        qapp.processEvents()


def in_popup(win):
    return win.quick_notes.isVisible() and win.quick_notes.isAncestorOf(win.notes)


def at_home(win):
    return not win.quick_notes.isVisible() and win.notes_host.isAncestorOf(win.notes)


def note_text(win, name):
    return (win.notes.store.root / name).read_text(encoding='utf-8')


def test_widget_button_opens_quick_notes_while_manager_is_in_the_tray(window, qapp):
    assert not window.isVisible() and at_home(window)
    window.pill.notes_button.click()
    settle(qapp)
    assert in_popup(window) and window.notes.popup_layout()
    page = window.notes
    assert page.header_bar.isHidden() and page.meta_bar.isHidden() and page.footer_bar.isHidden()
    assert not page.right_pane.isHidden() and page.left_pane.isHidden()      # the selected note, no list
    assert window.notes_host.findChildren(type(page)) == []                   # never two Notes views
    window.pill.notes_button.click()                                          # again: same window, no copy
    assert in_popup(window)


def test_opening_ai_manager_saves_and_closes_quick_notes_then_it_comes_back(window, qapp):
    window.open_quick_notes()
    window.notes.editor.moveCursor(window.notes.editor.textCursor().MoveOperation.End)
    window.notes.editor.insertPlainText('typed in the popup\n')
    assert window.notes.dirty
    window.show_window()                                                      # tray / double-click / --show
    assert at_home(window) and window.quick_notes.suspended
    assert 'typed in the popup' in note_text(window, 'Alpha.md')              # saved before it closed
    page = window.notes
    assert not page.popup_layout() and not page.header_bar.isHidden() and not page.left_pane.isHidden()
    window.close()                                                            # back to the tray
    settle(qapp)
    assert in_popup(window) and not window.quick_notes.suspended
    window.show_window()
    window.go_to('settings')
    window.close()
    settle(qapp)
    assert in_popup(window)                                                   # every round trip


def test_closing_quick_notes_yourself_keeps_it_closed(window, qapp):
    window.open_quick_notes()
    window.notes.editor.insertPlainText('closing edit ')
    window.quick_notes.close()                                                # title-bar X
    assert at_home(window) and not window.quick_notes.suspended
    assert 'closing edit' in note_text(window, 'Alpha.md')
    window.show_window()
    window.close()
    settle(qapp)
    assert at_home(window)                                                    # was not open -> stays closed


def test_widget_button_with_ai_manager_open_shows_its_notes_page(window, qapp):
    window.show_window()
    window.go_to('overview')
    window.pill.notes_button.click()
    settle(qapp)
    assert at_home(window) and window.stack.currentWidget() is window.notes_host


def test_open_in_ai_manager_button_hands_over_and_returns(window, qapp):
    window.open_quick_notes()
    window.quick_notes.full_button.click()
    assert at_home(window) and window.isVisible() and window.stack.currentWidget() is window.notes_host
    window.close()
    settle(qapp)
    assert in_popup(window)


def test_escape_closes_find_first_then_the_window(window, qapp):
    window.open_quick_notes()
    page = window.notes
    page.open_find()
    QTest.keyClick(page.find_input, Qt.Key.Key_Escape)
    assert not page.find_bar.isVisible() and in_popup(window)
    QTest.keyClick(page.editor, Qt.Key.Key_Escape)
    assert at_home(window) and not window.quick_notes.suspended


def test_a_note_that_cannot_be_saved_keeps_the_window_open_and_loses_nothing(window, qapp, monkeypatch):
    window.open_quick_notes()
    page = window.notes
    page.editor.insertPlainText('unsaved ')
    page.conflict = True                                                      # external change detected
    warned = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **k: warned.append(a[2]))
    window.quick_notes.close()
    assert warned and in_popup(window)
    window.show_window()                                                      # AI Manager still opens
    assert at_home(window) and page.conflict and 'unsaved ' in page.editor.toPlainText()


def test_minimising_ai_manager_counts_as_closing_it(window, qapp):
    window.open_quick_notes()
    window.show_window()
    assert at_home(window)
    window.showMinimized()
    settle(qapp)
    assert window.isMinimized() and in_popup(window)
    window.show_window()                                                      # restored from the taskbar
    settle(qapp)
    assert at_home(window)


def test_exit_saves_and_never_reopens(window, qapp):
    window.open_quick_notes()
    window.notes.editor.insertPlainText('before exit ')
    assert window.notes.prepare_exit()
    assert 'before exit' in note_text(window, 'Alpha.md')
    window._force_exit = True
    window.quick_notes.shutdown()
    window.hide()
    settle(qapp)
    assert not window.quick_notes.isVisible() and not window.quick_notes.suspended


def test_list_and_note_swap_inside_the_popup(window, qapp):
    window.open_quick_notes()
    quick, page = window.quick_notes, window.notes
    quick.list_button.click()
    assert page.list_visible() and quick.list_button.isChecked()
    assert not page.left_pane.isHidden() and page.right_pane.isHidden() and not page.filter_scroller.isHidden()
    beta = page.store.key_for(page.store.root / 'Beta.md')
    page._cards[beta].click()
    assert page.current_key == beta and not page.list_visible() and not quick.list_button.isChecked()
    assert page.left_pane.isHidden() and not page.right_pane.isHidden() and page.filter_scroller.isHidden()
    page.focus_search()                                                       # Ctrl+K
    assert page.list_visible()
    quick.new_button.click()
    assert not page.list_visible() and page.mode == 'raw' and page.current_key not in (beta, None)
    quick.close()
    for part in (page.header_bar, page.filter_scroller, page.left_pane, page.right_pane, page.meta_bar,
                 page.footer_bar):
        assert not part.isHidden()                                            # main layout fully restored


def test_popup_shows_the_list_when_no_note_is_selected(window, qapp):
    window.notes._clear_selection()
    window.open_quick_notes()
    settle(qapp)
    assert window.notes.list_visible() and window.quick_notes.list_button.isChecked()


def test_status_messages_appear_in_the_popup(window, qapp):
    window.open_quick_notes()
    window.notes.status.emit('Code block copied.')
    assert window.quick_notes.status_label.text() == 'Code block copied.'
    assert not window.quick_notes.status_label.isHidden()


def test_widget_buttons_leave_room_for_keep_and_messages(qapp):
    from ui.floating_pill import FloatingQuotaPill, NOTES_GLYPH, QUEUE_GLYPH
    pill = FloatingQuotaPill()
    try:
        pill.resize(340, 232)
        pill.layout().activate()
        tx, term, notes, queue = pill.open_tx_button, pill.open_term_button, pill.notes_button, pill.queue_button
        assert (tx.text(), term.text(), notes.text(), queue.text()) == ('VS', 'T', NOTES_GLYPH, QUEUE_GLYPH)
        assert pill.strip_label.geometry().right() < tx.geometry().left()
        assert tx.geometry().right() < term.geometry().left() < term.geometry().right() < notes.geometry().left()
        bell = pill.bell_button
        assert notes.geometry().right() < queue.geometry().left() < queue.geometry().right() < bell.geometry().left()
        assert bell.geometry().right() < pill.width()
        assert all(b.width() <= 32 for b in (tx, term, notes, queue, bell))   # compact boxes
        # Real-font text room is measured by the packaged self-test (report
        # 'widget.strip_text_fits'); the offscreen test platform uses a
        # fallback font about twice as wide as Segoe UI.
        requests = []
        pill.quick_notes_requested.connect(lambda: requests.append(True))
        notes.click()
        assert requests == [True]
    finally:
        pill.close_pill()


def test_size_and_position_are_remembered_across_restarts(window, qapp):
    from PyQt6.QtWidgets import QVBoxLayout
    from ui.quick_notes import QuickNotesWindow
    window.open_quick_notes()
    window.quick_notes.resize(500, 450)
    window.quick_notes.close()
    later = QuickNotesWindow(window.notes, QVBoxLayout())                     # next app start
    later._restore_geometry()
    assert (later.width(), later.height()) == (500, 450)
    later.deleteLater()
