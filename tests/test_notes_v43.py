"""4.3 Notes: preview crash fix, crash guard, links, find, list editing, import."""
import sys
import types
from pathlib import Path

import pytest
from PyQt6.QtCore import QMimeData, QPointF, QUrl, Qt
from PyQt6.QtTest import QTest

from core.notes_store import NotesStore
from ui.notes_markdown import render_markdown, toggle_task, slugify, local_path

ELLIPSIS = chr(8230)


def make_store(tmp_path):
    return NotesStore(tmp_path / 'Notes', tmp_path / 'meta.json')


def make_page(store):
    from ui.notes_page import NotesPage
    page = NotesPage(store=store)
    page.resize(1200, 800)
    return page


# Each of these crashed 4.2.1 (IndexError in block_code) and closed the whole app.
CRASHERS = ['```\ncode\n```', 'para\n\n    indented code\n', '\tstarts with a tab', '```   \ncode\n```',
            '```\n```', '~~~\ntilde\n~~~']


@pytest.mark.parametrize('source', CRASHERS)
def test_code_without_language_renders(source):
    html, blocks, _ = render_markdown(source)
    assert 'copycode:0' in html and len(blocks) == 1


def test_note_with_plain_fence_opens_in_preview(qapp, tmp_path):
    db = make_store(tmp_path)
    (db.root / 'Daemon.md').write_text('# Fix\n\n```\nsc query\n```\n', encoding='utf-8')
    db.scan()
    page = make_page(db)
    try:
        page.select_note('Daemon.md')
        assert page.mode == 'preview' and page.content_stack.currentWidget() is page.preview
        assert 'sc query' in page.preview.toPlainText() and page.code_blocks == ['sc query\n']
    finally:
        page.close()


def test_preview_failure_falls_back_to_plain_text(qapp, tmp_path, monkeypatch):
    from ui import notes_page
    db = make_store(tmp_path)
    note = db.create('Broken')
    db.save(note.key, '**text** <b>kept</b>', note.revision)

    def explode(*_args, **_kwargs):
        raise IndexError('renderer bug')
    monkeypatch.setattr(notes_page, 'render_markdown', explode)
    page = make_page(db)
    messages = []
    page.status.connect(messages.append)
    try:
        page.select_note(note.key)
        assert page.content_stack.currentWidget() is page.preview
        assert '**text** <b>kept</b>' in page.preview.toPlainText()
        assert any('preview failed' in m for m in messages)
    finally:
        page.close()


def test_huge_note_opens_as_raw_text(qapp, tmp_path, monkeypatch):
    from ui import notes_page
    monkeypatch.setattr(notes_page, 'PREVIEW_LIMIT', 10)
    db = make_store(tmp_path)
    note = db.create('Huge')
    note = db.save(note.key, 'x' * 50, note.revision)
    page = make_page(db)
    try:
        page.select_note(note.key)
        assert page.mode == 'raw' and page.content_stack.currentWidget() is page.editor
    finally:
        page.close()


def test_crash_guard_logs_and_reports_instead_of_aborting():
    from core import crash_guard
    seen = []
    crash_guard.set_notifier(seen.append)
    try:
        try:
            [][0]
        except IndexError as error:
            crash_guard.handle(type(error), error, error.__traceback__)
    finally:
        crash_guard.set_notifier(None)
    log = crash_guard.log_path().read_text(encoding='utf-8')
    assert 'IndexError: list index out of range' in log and 'test_crash_guard' in log
    assert seen and 'AI Manager kept running' in seen[0] and 'errors.log' in seen[0]
    previous = sys.excepthook
    try:
        crash_guard.install()
        assert sys.excepthook is crash_guard.handle
    finally:
        sys.excepthook = previous


def test_nested_and_quoted_tasks_toggle_the_clicked_line():
    source = '- [ ] parent\n  - [ ] child\n- [ ] last\n'
    html, _, total = render_markdown(source)
    assert total == 3
    assert html.index('task:0') < html.index('parent') < html.index('task:1') < html.index('child')
    assert toggle_task(source, 0, total) == '- [x] parent\n  - [ ] child\n- [ ] last\n'
    assert toggle_task(source, 1, total) == '- [ ] parent\n  - [x] child\n- [ ] last\n'
    quoted = '> - [ ] quoted\n'
    assert toggle_task(quoted, 0, render_markdown(quoted)[2]) == '> - [x] quoted\n'
    assert toggle_task(source, 0, 4) == source  # counts disagree: never guess a line


def test_checklist_click_keeps_scroll_and_is_undoable(qapp, tmp_path):
    db = make_store(tmp_path)
    note = db.create('Long')
    source = ''.join(f'Paragraph {i} with enough words to fill the preview.\n\n' for i in range(120))
    source += '- [ ] parent\n  - [ ] child\n'
    note = db.save(note.key, source, note.revision)
    page = make_page(db)
    try:
        page.show()
        page.select_note(note.key)
        QTest.qWait(30)
        bar = page.preview.verticalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        page._preview_link(QUrl('task:1'))
        QTest.qWait(30)
        assert note.path.read_text(encoding='utf-8').endswith('- [ ] parent\n  - [x] child\n')
        assert bar.value() > bar.maximum() // 2
        page.editor.undo()
        assert page.editor.toPlainText() == source
    finally:
        page.close()


def test_heading_anchors_footnotes_and_autolinks(qapp, tmp_path):
    html, _, _ = render_markdown('## Far Section\n\n## Far Section\n\nsee https://example.com/page.\n\n'
                                 'note[^1]\n\n[^1]: detail')
    assert 'id="far-section"' in html and 'id="far-section-1"' in html
    assert '<a href="https://example.com/page">' in html and 'id="fn-1"' in html
    assert slugify('Setup &amp; <code>Run</code>!') == 'setup--run'
    db = make_store(tmp_path)
    note = db.create('Toc')
    note = db.save(note.key, '[Jump](#far-section)\n\n' + 'filler line\n\n' * 150 + '## Far Section\n\ntext\n',
                   note.revision)
    page = make_page(db)
    messages = []
    page.status.connect(messages.append)
    try:
        page.show()
        page.select_note(note.key)
        QTest.qWait(30)
        bar = page.preview.verticalScrollBar()
        assert bar.value() == 0
        page._preview_link(QUrl('#far-section'))
        far = bar.value()
        assert far > 0
        page._preview_link(QUrl('#missing'))
        assert bar.value() == far and 'No section named' in messages[-1]
    finally:
        page.close()


def test_links_open_notes_and_files_but_never_programs(qapp, tmp_path, monkeypatch):
    from ui import notes_page
    db = make_store(tmp_path)
    db.add_group('Work')
    (db.root / 'Work' / 'Target note.md').write_text('# Target\n\n## Part two\n', encoding='utf-8')
    (db.root / 'Home.md').write_text('[t](Work/Target%20note.md#part-two)', encoding='utf-8')
    (db.root / 'tool.exe').write_bytes(b'MZ')
    (db.root / 'report.pdf').write_bytes(b'%PDF')
    db.scan()
    launches, opened, messages = [], [], []
    monkeypatch.setattr(notes_page.subprocess, 'Popen', lambda args, **kw: launches.append(args))
    monkeypatch.setattr(notes_page, 'QDesktopServices',
                        types.SimpleNamespace(openUrl=lambda url: opened.append(url.toLocalFile()) or True))
    page = make_page(db)
    page.status.connect(messages.append)
    try:
        page.select_note('Home.md')
        page._preview_link(QUrl('tool.exe'))
        assert launches == [f'explorer.exe /select,"{db.root / "tool.exe"}"'] and not opened
        page._preview_link(QUrl('report.pdf'))
        assert Path(opened[-1]) == db.root / 'report.pdf'
        page._preview_link(QUrl('missing.md'))
        assert 'Linked file not found' in messages[-1]
        page._preview_link(QUrl('Work/Target%20note.md#part-two'))
        assert page.current_key == 'Work/Target note.md'
        assert db.key_for(db.root / 'Work' / 'Target note.md') == 'Work/Target note.md'
        assert db.key_for(tmp_path / 'elsewhere.md') is None
    finally:
        page.close()


def test_local_images_render_inline_and_remote_images_stay_links(qapp, tmp_path):
    from PyQt6.QtGui import QColor, QImage
    image = QImage(1500, 300, QImage.Format.Format_RGB32)
    image.fill(QColor('red'))
    image.save(str(tmp_path / 'wide shot.png'))
    html, _, _ = render_markdown('![local](wide%20shot.png) ![web](https://example.com/a.png)', tmp_path, 600)
    assert '<img src="file:///' in html and 'width="600"' in html
    assert 'href="https://example.com/a.png">[Image: web]' in html
    assert local_path('C:/x/y.md', None) == Path('C:/x/y.md')
    assert local_path('https://a.b/c', tmp_path) is None


def test_multi_word_search_and_excerpts(tmp_path):
    from ui.notes_page import _excerpt
    db = make_store(tmp_path)
    first = db.create('Codex daemon')
    db.save(first.key, 'Job Object fix for the service', first.revision)
    second = db.create('Other')
    db.save(second.key, 'daemon only', second.revision)
    assert [n.title for n in db.all(query='fix daemon')] == ['Codex daemon']
    assert sorted(n.title for n in db.all(query='  DAEMON  ')) == ['Codex daemon', 'Other']
    assert _excerpt('=====\nTITLE\n=====\n|---|---|\n```python\ncode\n```\nbody') == 'TITLE code body'
    long = 'intro ' * 40 + 'needle here'
    assert _excerpt(long, 'needle').startswith(ELLIPSIS) and 'needle here' in _excerpt(long, 'needle')


def test_import_copies_and_never_moves_the_original(tmp_path):
    db = make_store(tmp_path)
    outside = tmp_path / 'Desktop'
    outside.mkdir()
    source = outside / 'Plan.md'
    source.write_bytes(b'# Plan\r\n')
    note = db.import_file(source)
    assert note.key == 'Plan.md' and note.path.read_bytes() == b'# Plan\r\n'
    assert source.read_bytes() == b'# Plan\r\n'
    assert db.import_file(source).key == 'Plan (2).md'
    assert db.import_file(note.path).key == 'Plan.md'  # already inside Notes: no copy
    db.add_group('Work')
    assert db.import_file(source, 'Work').key == 'Work/Plan.md'
    (outside / 'bin.txt').write_bytes(bytes([0, 1, 255]))
    with pytest.raises(ValueError):
        db.import_file(outside / 'bin.txt')
    (outside / 'doc.pdf').write_bytes(b'%PDF')
    with pytest.raises(ValueError, match='Only'):
        db.import_file(outside / 'doc.pdf')
    assert not (db.root / 'bin.txt').exists() and not (db.root / 'doc.pdf').exists()


def test_dropping_files_imports_into_the_current_group(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QDropEvent
    db = make_store(tmp_path)
    db.add_group('Work')
    outside = tmp_path / 'Desktop'
    outside.mkdir()
    (outside / 'Dropped.txt').write_text('dropped text', encoding='utf-8')
    (outside / 'photo.png').write_bytes(b'png')
    page = make_page(db)
    errors, messages = [], []
    monkeypatch.setattr(page, '_error', errors.append)
    page.status.connect(messages.append)

    def drop_event():
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(outside / 'Dropped.txt')), QUrl.fromLocalFile(str(outside / 'photo.png'))])
        return QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.NoButton,
                          Qt.KeyboardModifier.NoModifier), mime
    try:
        page.set_filter('group:Work')
        event, _mime = drop_event()
        page.dropEvent(event)
        assert page.current_key == 'Work/Dropped.txt' and (outside / 'Dropped.txt').exists()
        assert errors and 'photo.png' in errors[0] and 'originals were not moved' in messages[-1]
        dropped = []
        page.editor.files_dropped.connect(dropped.append)
        event, _mime = drop_event()
        page.editor.dropEvent(event)
        assert [p.name for p in dropped[0]] == ['Dropped.txt', 'photo.png']
        assert page.editor.toPlainText() == 'dropped text'  # no file:// URL pasted into the note
    finally:
        page.close()


def test_find_bar_counts_cycles_and_clears(qapp, tmp_path):
    db = make_store(tmp_path)
    note = db.create('Find', extension='.txt')
    note = db.save(note.key, 'alpha beta\nALPHA gamma\nalpha', note.revision)
    page = make_page(db)
    try:
        page.select_note(note.key)
        page.open_find()
        QTest.keyClicks(page.find_input, 'alpha')
        assert page.find_count.text() == '1 of 3'
        page.find_next()
        assert page.find_count.text() == '2 of 3'
        page.find_next()
        page.find_next()
        assert page.find_count.text() == '1 of 3'  # wraps around
        page.find_next(True)
        assert page.find_count.text() == '3 of 3'
        assert len(page.editor.extraSelections()) == 3
        page.set_mode('preview')
        assert len(page.preview.extraSelections()) == 3 and not page.editor.extraSelections()
        page.find_input.setText('zzz')
        assert page.find_count.text() == 'No matches'
        page.close_find()
        assert not page.preview.extraSelections() and not page._find_open
    finally:
        page.close()


def test_enter_continues_markdown_lists_only(qapp, tmp_path):
    from PyQt6.QtGui import QTextCursor
    db = make_store(tmp_path)
    markdown = db.create('Lists')
    plain = db.create('Plain', extension='.txt')
    page = make_page(db)
    try:
        page.select_note(markdown.key)
        page.set_mode('raw')
        editor = page.editor

        def type_then_enter(text, reset=None):
            if reset is not None:
                editor.setPlainText(reset)
            editor.moveCursor(QTextCursor.MoveOperation.End)
            QTest.keyClicks(editor, text)
            QTest.keyClick(editor, Qt.Key.Key_Return)
            return editor.toPlainText()
        assert type_then_enter('- first') == '- first\n- '
        QTest.keyClick(editor, Qt.Key.Key_Return)  # empty item ends the list
        assert editor.toPlainText() == '- first\n'
        assert type_then_enter('9. nine').endswith('9. nine\n10. ')
        assert type_then_enter('', '- [x] done') == '- [x] done\n- [ ] '
        assert type_then_enter('', '  * nested') == '  * nested\n  * '
        assert type_then_enter('', 'plain line') == 'plain line\n'
        page.select_note(plain.key)
        assert type_then_enter('', '- text file') == '- text file\n'
    finally:
        page.close()


def test_cards_update_in_place_and_keyboard_navigation(qapp, tmp_path):
    db = make_store(tmp_path)
    one = db.create('One')
    two = db.create('Two')
    page = make_page(db)
    try:
        cards = dict(page._cards)
        page.select_note(one.key)
        assert page._cards == cards  # selecting does not rebuild the list
        assert cards[one.key].property('selected') and not cards[two.key].property('selected')
        assert cards[one.key].title_label.minimumSizeHint().width() == 0  # long titles elide
        page.set_mode('raw')
        page.editor.setPlainText('fresh words')
        assert page.flush()
        card = page._cards[one.key]
        page.editor.setPlainText('third edit')
        assert page.flush()
        assert page._cards[one.key] is card and 'third edit' in card.excerpt_label.text()
        order = list(page._card_order)
        page.select_adjacent(1)
        assert page.current_key == order[min(order.index(one.key) + 1, len(order) - 1)]
        page.toggle_mode()
        mode = page.mode
        page.toggle_mode()
        assert page.mode != mode
        page.conflict = True
        page._update_footer()
        assert page.conflict_label.text().endswith('1 conflict detected')
        page.conflict = False
    finally:
        page.close()


def test_reveal_copy_path_and_reload_keeps_position(qapp, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui import notes_page
    db = make_store(tmp_path)
    note = db.create('Live', extension='.txt')
    content = '\n'.join(f'line {i}' for i in range(300))
    note = db.save(note.key, content, note.revision)
    launches = []
    monkeypatch.setattr(notes_page.subprocess, 'Popen', lambda args, **kw: launches.append(args))
    page = make_page(db)
    try:
        page.show()
        page.select_note(note.key)
        page.reveal_note()
        assert launches == [f'explorer.exe /select,"{note.path}"']
        page.copy_path()
        assert QApplication.clipboard().text() == str(note.path)
        cursor = page.editor.textCursor()
        cursor.setPosition(2000)
        page.editor.setTextCursor(cursor)
        note.path.write_text(content + '\nappended', encoding='utf-8')
        page.rescan()
        assert page.editor.toPlainText().endswith('appended') and not page.dirty
        assert page.editor.textCursor().position() == 2000
    finally:
        page.close()
