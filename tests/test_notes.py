"""Notes tests always use the isolated root installed by conftest."""
from pathlib import Path

import pytest
from PyQt6.QtTest import QTest

from core.notes_store import NotesStore, NoteConflict, valid_name
from ui.notes_markdown import render_markdown, toggle_task, looks_like_markdown_block, apply_format


def store(tmp_path):
    root = tmp_path / 'Notes'
    return NotesStore(root, tmp_path / 'meta.json')


def test_root_format_discovery_and_binary_filter(tmp_path):
    root = tmp_path / 'Notes'
    db = store(tmp_path)
    assert root.is_dir()
    (root / 'hello.md').write_text('# Hello', encoding='utf-8')
    (root / 'other.markdown').write_text('Other', encoding='utf-8')
    (root / 'plain.txt').write_text('Plain', encoding='utf-8')
    (root / 'image.png').write_bytes(b'not a note')
    (root / 'binary.txt').write_bytes(b'\x00\x01\xff')
    assert len(db.scan()) == 3
    assert set(db.notes) == {'hello.md', 'other.markdown', 'plain.txt'}
    assert db.notes['plain.txt'].kind == 'Text'


def test_create_save_preserves_format_encoding_and_newlines(tmp_path):
    db = store(tmp_path)
    md = db.create('First', extension='.md')
    txt = db.create('First', extension='.txt')
    assert md.path.exists() and txt.path.exists()
    saved = db.save(txt.key, 'A\nB', txt.revision)
    assert saved.path.suffix == '.txt' and saved.path.read_bytes() == b'A\nB'
    assert saved.created == txt.created
    assert NotesStore(db.root, db.metadata_path).notes[txt.key].created == txt.created
    path = db.root / 'legacy.markdown'
    path.write_bytes(b'\xef\xbb\xbfA\r\nB')
    db.scan()
    legacy = db.notes['legacy.markdown']
    db.save(legacy.key, 'A\nC', legacy.revision)
    assert path.read_bytes() == b'\xef\xbb\xbfA\r\nC'
    utf16 = db.root / 'wide.txt'
    utf16.write_bytes(b'\xfe\xff' + 'A\r\nB'.encode('utf-16-be'))
    db.scan()
    db.save('wide.txt', 'A\nC', db.notes['wide.txt'].revision)
    assert utf16.read_bytes() == b'\xfe\xff' + 'A\r\nC'.encode('utf-16-be')


def test_temporarily_missing_root_keeps_index(tmp_path):
    db = store(tmp_path)
    note = db.create('Retained')
    db.root.rename(tmp_path / 'offline')
    assert db.scan() == set()
    assert note.key in db.notes
    (tmp_path / 'offline').rename(db.root)
    assert note.key in db.notes and db.scan() == set()


def test_scan_external_create_edit_delete_and_search_sort(tmp_path):
    db = store(tmp_path)
    first = db.create('Alpha')
    db.save(first.key, 'orange content', first.revision)
    second = db.create('Beta')
    (db.root / 'Beta.md').write_text('blue content', encoding='utf-8')
    db.scan()
    assert db.notes[second.key].text == 'blue content'
    assert [n.title for n in db.all(query='orange')] == ['Alpha']
    assert [n.title for n in db.all(query='beta')] == ['Beta']
    assert [n.title for n in db.all(sort='title')] == ['Alpha', 'Beta']
    (db.root / 'Beta.md').unlink()
    assert second.key in db.scan() and second.key not in db.notes


def test_external_revision_conflict_and_intentional_overwrite(tmp_path):
    db = store(tmp_path)
    note = db.create('Conflict')
    note.path.write_text('external', encoding='utf-8')
    with pytest.raises(NoteConflict):
        db.save(note.key, 'mine', note.revision)
    assert note.path.read_text(encoding='utf-8') == 'external'
    assert db.save(note.key, 'mine', note.revision, overwrite=True).text == 'mine'


def test_failed_atomic_write_keeps_old_file(tmp_path, monkeypatch):
    db = store(tmp_path)
    note = db.create('Fail')
    db.save(note.key, 'before', note.revision)
    revision = db.notes[note.key].revision
    def fail(*_args):
        raise OSError('disk full')
    monkeypatch.setattr('core.notes_store.atomic_write_bytes', fail)
    with pytest.raises(OSError):
        db.save(note.key, 'after', revision)
    assert note.path.read_text(encoding='utf-8') == 'before'


def test_groups_collision_other_and_pinning_persist(tmp_path):
    db = store(tmp_path)
    db.add_group('Work')
    one = db.create('Same')
    two = db.create('Same')
    assert one.path != two.path
    moved = db.move_group(one.key, 'Work')
    db.set_pinned(moved.key, True)
    assert db.all(group='Work')[0].pinned
    assert db.all(group='Other')[0].key == two.key
    reloaded = NotesStore(db.root, db.metadata_path)
    assert reloaded.notes[moved.key].pinned
    assert [n.key for n in reloaded.all(pinned=True)] == [moved.key]
    (db.root / 'External').mkdir()
    reloaded.scan()
    assert 'External' in reloaded.groups


def test_archive_trash_restore_and_permanent_confirmation(tmp_path):
    db = store(tmp_path)
    db.add_group('Work')
    original = db.create('Plan', 'Work')
    archive = db.archive(original.key)
    assert archive.collection == 'archive' and not db.all()
    assert len(db.all('archive')) == 1
    restored = db.restore(archive.key)
    assert restored.key == original.key
    trash = db.trash(restored.key)
    assert trash.collection == 'trash' and len(db.all('trash')) == 1
    with pytest.raises(ValueError, match='confirmation'):
        db.delete_permanently(trash.key)
    (db.root / 'Work' / 'Plan.md').write_text('collision', encoding='utf-8')
    restored = db.restore(trash.key)
    assert restored.key != original.key
    assert (db.root / 'Work' / 'Plan.md').read_text(encoding='utf-8') == 'collision'
    trash = db.trash(restored.key)
    db.delete_permanently(trash.key, confirmed=True)
    assert trash.key not in db.notes


def test_unsafe_names_and_escape_rejected(tmp_path):
    db = store(tmp_path)
    for name in ('CON', 'a/b', 'trailing.', '.trash', 'bad:name'):
        with pytest.raises(ValueError):
            valid_name(name)
    with pytest.raises(ValueError):
        db._path('../outside.md')


def test_markdown_preview_and_tasks_are_source_preserving():
    source = '# Heading\n\n- [ ] First\n- [x] Second\n\n```python\nprint(1)\n```'
    html, blocks, tasks = render_markdown(source)
    assert '<h1 id="heading">Heading</h1>' in html and tasks == 2
    assert 'task:0' in html and 'task:1' in html
    assert 'copycode:0' in html and blocks == ['print(1)\n']
    assert toggle_task(source, 0).count('[x]') == 2
    fenced = '```\n- [ ] example\n```\n- [ ] real'
    assert toggle_task(fenced, 0) == '```\n- [ ] example\n```\n- [x] real'
    assert looks_like_markdown_block(source)
    assert not looks_like_markdown_block('plain sentence')
    image_html, _, _ = render_markdown('![diagram](https://example.com/diagram.png)')
    assert '<img' not in image_html and 'https://example.com/diagram.png' in image_html


def test_toolbar_source_commands(qapp):
    from PyQt6.QtWidgets import QPlainTextEdit
    from PyQt6.QtGui import QTextCursor
    edit = QPlainTextEdit()
    edit.setPlainText('word')
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    edit.setTextCursor(cursor)
    apply_format(edit, 'bold')
    assert edit.toPlainText() == '**word**'
    edit.setPlainText('line')
    apply_format(edit, 'check')
    assert edit.toPlainText() == '- [ ] line'
    apply_format(edit, 'check')
    assert edit.toPlainText() == 'line'
    edit.setPlainText('label')
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    edit.setTextCursor(cursor)
    apply_format(edit, 'link', 'https://example.com')
    assert edit.toPlainText() == '[label](https://example.com)'
    edit.setPlainText('alpha\nbeta')
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    edit.setTextCursor(cursor)
    apply_format(edit, 'bullet')
    assert edit.toPlainText() == '- alpha\n- beta'
    edit.undo()
    assert edit.toPlainText() == 'alpha\nbeta'
    edit.setPlainText('topic')
    apply_format(edit, 'heading')
    assert edit.toPlainText() == '# topic'
    edit.setPlainText('word')
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    edit.setTextCursor(cursor)
    apply_format(edit, 'italic')
    assert edit.toPlainText() == '*word*'
    edit.setPlainText('word')
    cursor = edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    edit.setTextCursor(cursor)
    apply_format(edit, 'code')
    assert edit.toPlainText() == '`word`'


def test_ui_autosave_conflict_and_copy(qapp, tmp_path):
    from ui.notes_page import NotesPage
    from PyQt6.QtWidgets import QApplication
    db = store(tmp_path)
    note = db.create('UI')
    page = NotesPage(store=db)
    events = []
    page.status.connect(events.append)
    try:
        page.select_note(note.key)
        page.set_mode('raw')
        page.editor.setPlainText('first')
        # Pump Qt until the delayed write finishes even on a busy build machine.
        for _ in range(80):
            QTest.qWait(25)
            if note.path.read_text(encoding='utf-8') == 'first':
                break
        assert note.path.read_text(encoding='utf-8') == 'first', (events,page.save_state.text())
        assert page.save_state.text().endswith('Saved locally')
        page.copy_note()
        assert QApplication.clipboard().text() == 'first'
        page.editor.setPlainText('local unsaved')
        note.path.write_text('external changed', encoding='utf-8')
        page.rescan()
        assert page.conflict and page.editor.toPlainText() == 'local unsaved'
        assert not page.flush() and note.path.read_text(encoding='utf-8') == 'external changed'
        page.save_mine_as_new()
        assert any(n.text == 'local unsaved' for n in db.notes.values())
        assert note.path.read_text(encoding='utf-8') == 'external changed'
    finally:
        page.close()


def test_ui_external_clean_reload_and_keep_mine(qapp, tmp_path):
    from ui.notes_page import NotesPage
    db = store(tmp_path)
    note = db.create('Live')
    page = NotesPage(store=db)
    try:
        page.select_note(note.key)
        note.path.write_text('external first', encoding='utf-8')
        page.rescan()
        assert page.editor.toPlainText() == 'external first' and not page.conflict
        page.set_mode('raw')
        page.editor.setPlainText('mine')
        note.path.write_text('external second', encoding='utf-8')
        page.rescan()
        assert page.conflict
        page.keep_mine()
        assert note.path.read_text(encoding='utf-8') == 'mine'
        assert not page.conflict and not page.dirty
    finally:
        page.close()


def test_watcher_discovers_external_file_without_manual_rescan(qapp, tmp_path):
    from ui.notes_page import NotesPage
    import time
    db = store(tmp_path)
    page = NotesPage(store=db)
    try:
        assert str(db.root) in page._watcher.directories()
        (db.root / 'Arrived.md').write_text('from Explorer', encoding='utf-8')
        deadline = time.monotonic() + 4
        while 'Arrived.md' not in db.notes and time.monotonic() < deadline:
            QTest.qWait(50)
        assert 'Arrived.md' in db.notes
        assert page.total_label.text().startswith('1 notes')
    finally:
        page.close()


def test_ui_failed_save_keeps_editor_and_text_format(qapp, tmp_path, monkeypatch):
    from ui.notes_page import NotesPage
    db = store(tmp_path)
    note = db.create('Plain', extension='.txt')
    page = NotesPage(store=db)
    try:
        page.select_note(note.key)
        assert page.copy_button.text() == 'Copy Contents'
        assert page.preview_button.isEnabled()
        assert page.format_buttons['bold'].isEnabled()
        page.editor.setPlainText('still here')
        monkeypatch.setattr(db, 'save', lambda *a, **k: (_ for _ in ()).throw(OSError('full disk')))
        assert not page.flush()
        assert page.editor.toPlainText() == 'still here' and page.dirty
        assert page.save_state.text().endswith('Save failed')
    finally:
        page.close()


def test_preview_code_copy_and_checklist_click(qapp, tmp_path):
    from ui.notes_page import NotesPage
    from PyQt6.QtCore import QUrl
    from PyQt6.QtWidgets import QApplication
    db = store(tmp_path)
    note = db.create('Controls')
    note = db.save(note.key, '- [ ] pending\n\n```text\ncopy me\n```', note.revision)
    page = NotesPage(store=db)
    try:
        page.select_note(note.key)
        page._preview_link(QUrl('copycode:0'))
        assert QApplication.clipboard().text() == 'copy me\n'
        page._preview_link(QUrl('task:0'))
        assert note.path.read_text(encoding='utf-8').startswith('- [x] pending')
    finally:
        page.close()


def test_navigation_position_and_empty_page(qapp):
    from ui.main_window import PAGES
    from ui.notes_page import NotesPage
    assert [key for key, _ in PAGES] == ['overview', 'queue', 'sessions', 'agents', 'automations', 'notes', 'settings']
    page = NotesPage()
    try:
        assert page.current_key is None
        assert 'No note selected' in page.empty.text()
        assert page.store.root == Path(__import__('os').environ['AIM_PUBLIC_NOTES_DIR']).resolve()
    finally:
        page.close()


def test_format_switch_preserves_bytes_and_note_metadata(tmp_path):
    db = store(tmp_path)
    note = db.create('Example', extension='.txt')
    raw = b'# Title\r\n\r\n**caf\xe9**\r\n'
    note.path.write_bytes(raw)
    db.scan()
    note = db.notes[note.key]
    db.set_pinned(note.key, True)
    db.set_view_mode(note.key, 'preview')
    md = db.change_format(note.key, '.md')
    assert md.path.read_bytes() == raw
    assert md.kind == 'Markdown' and md.pinned
    assert db.view_mode(md.key) == 'preview'
    assert note.key not in db.notes
    txt = db.change_format(md.key, '.txt')
    assert txt.path.read_bytes() == raw
    assert txt.kind == 'Text' and db.view_mode(txt.key) == 'preview'
    reloaded = NotesStore(db.root, db.metadata_path)
    assert reloaded.view_mode(txt.key) == 'preview'
    assert reloaded.notes[txt.key].pinned


def test_format_switch_avoids_existing_file_collision(tmp_path):
    db = store(tmp_path)
    txt = db.create('Same', extension='.txt')
    md = db.create('Same', extension='.md')
    txt.path.write_text('text copy', encoding='utf-8')
    md.path.write_text('markdown copy', encoding='utf-8')
    converted = db.change_format(txt.key, '.md')
    assert converted.title == 'Same (2)'
    assert converted.path.read_text(encoding='utf-8') == 'text copy'
    assert md.path.read_text(encoding='utf-8') == 'markdown copy'


def test_ui_instant_new_note_title_format_and_view_memory(qapp, tmp_path):
    from ui.notes_page import NotesPage
    db = store(tmp_path)
    page = NotesPage(store=db)
    try:
        events = []
        page.status.connect(events.append)
        page.show()
        page.new_note()
        QTest.qWait(40)
        assert page.current_key == 'Untitled Note.md'
        assert page.mode == 'raw' and page.editor.hasFocus()
        page.editor.setPlainText('# Hello\n\n**bold**')
        assert page.flush(), (events, page.save_state.text())
        page.title_edit.selectAll()
        QTest.keyClicks(page.title_edit, 'Draft')
        QTest.qWait(800)
        assert page.current_key == 'Draft.md' and (db.root / 'Draft.md').exists()
        page.format_select.setCurrentIndex(1)
        assert page.current_key == 'Draft.txt'
        assert (db.root / 'Draft.txt').read_text(encoding='utf-8') == '# Hello\n\n**bold**'
        page.set_mode('preview')
        assert page.mode == 'preview' and 'bold' in page.preview.toHtml()
        second = db.create('Second')
        page.select_note(second.key)
        page.select_note('Draft.txt')
        assert page.mode == 'preview'
    finally:
        page.close()
    fresh = NotesPage(store=NotesStore(db.root, db.metadata_path))
    try:
        fresh.select_note('Draft.txt')
        assert fresh.mode == 'preview'
        fresh.set_mode('raw')
        assert fresh.editor.toPlainText() == '# Hello\n\n**bold**'
        fresh.format_select.setCurrentIndex(0)
        assert fresh.current_key == 'Draft.md' and fresh.mode == 'raw'
    finally:
        fresh.close()


def test_text_note_formatting_context_actions_and_notepad(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QTextCursor
    from PyQt6.QtWidgets import QApplication, QMenu
    from ui.notes_page import NotesPage
    from ui import notes_page
    db = store(tmp_path)
    db.add_group('Work')
    note = db.create('Plain', extension='.txt')
    page = NotesPage(store=db)
    try:
        page.select_note(note.key)
        page.editor.setPlainText('word')
        cursor = page.editor.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        page.editor.setTextCursor(cursor)
        page.format_note('bold')
        assert page.editor.toPlainText() == '**word**'
        page.set_mode('preview')
        assert 'font-weight:700' in page.preview.toHtml() and 'word' in page.preview.toHtml()
        page.copy_note()
        assert QApplication.clipboard().text() == '**word**'
        launches = []
        monkeypatch.setattr(notes_page.subprocess, 'Popen', lambda args, **kw: launches.append((args, kw)))
        page.open_notepad()
        assert launches[0][0] == ['notepad.exe', str(note.path)]
        actions = []
        def capture(menu, *_):
            actions.extend(action.text() for action in menu.actions())
            menu.actions()[0].trigger()
            group_menu = next(a.menu() for a in menu.actions() if a.text() == 'Move to Group')
            next(a for a in group_menu.actions() if a.text() == 'Work').trigger()
        monkeypatch.setattr(QMenu, 'exec', capture)
        card = next(page.list_layout.itemAt(i).widget() for i in range(page.list_layout.count())
                    if page.list_layout.itemAt(i).widget() and page.list_layout.itemAt(i).widget().objectName() == 'NoteCard')
        assert card.contextMenuPolicy().name == 'CustomContextMenu'
        card.customContextMenuRequested.emit(QPoint(1, 1))
        assert 'Pin' in actions and 'Move to Group' in actions
        assert page.store.notes[page.current_key].pinned
        assert page.store.notes[page.current_key].group == 'Work'
    finally:
        page.close()


def test_markdown_paste_still_opens_preview(qapp, tmp_path):
    from PyQt6.QtCore import QMimeData
    from ui.notes_page import NotesPage
    db = store(tmp_path)
    markdown = db.create('Markdown')
    plain = db.create('Plain', extension='.txt')
    page = NotesPage(store=db)
    try:
        page.select_note(markdown.key)
        page.set_mode('raw')
        source = QMimeData()
        source.setText('# Heading\n\n- item')
        page.editor.insertFromMimeData(source)
        QTest.qWait(30)
        assert page.mode == 'preview'
        page.select_note(plain.key)
        page.editor.insertFromMimeData(source)
        QTest.qWait(30)
        assert page.mode == 'raw'
    finally:
        page.close()


def test_pending_title_saved_before_archive(qapp, tmp_path):
    from ui.notes_page import NotesPage
    db = store(tmp_path)
    note = db.create('Original')
    page = NotesPage(store=db)
    try:
        page.select_note(note.key)
        page.title_edit.setText('Renamed')
        page.archive_selected()
        archived = db.notes[page.current_key]
        assert archived.collection == 'archive'
        assert archived.title == 'Renamed'
        assert archived.path.is_file()
    finally:
        page.close()


@pytest.mark.parametrize('external', [False, True])
def test_transient_write_lock_rechecks_revision(tmp_path, monkeypatch, external):
    from core import notes_store
    db = store(tmp_path)
    note = db.create('Busy')
    calls = []
    real = notes_store.atomic_write_bytes

    def simulate_busy(path, data):
        calls.append(1)
        if len(calls) == 1:
            if external:
                path.write_text('external', encoding='utf-8')
            raise PermissionError('sharing violation')
        real(path, data)
    monkeypatch.setattr(notes_store, 'atomic_write_bytes', simulate_busy)
    if external:
        with pytest.raises(NoteConflict):
            db.save(note.key, 'local', note.revision)
        assert note.path.read_text(encoding='utf-8') == 'external'
    else:
        assert db.save(note.key, 'local', note.revision).text == 'local'
