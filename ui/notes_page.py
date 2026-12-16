"""Native file-backed Notes workspace."""
from __future__ import annotations

import re
import subprocess
from core.environment import clean
import time
from pathlib import Path

from core.app_paths import isolated_settings
from PyQt6.QtCore import Qt, QTimer, QFileSystemWatcher, QSettings, QSize, QUrl, pyqtSignal
from PyQt6.QtGui import (QColor, QDesktopServices, QKeySequence, QPainter, QShortcut, QTextCharFormat,
                         QTextCursor, QTextDocument)
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QLineEdit, QMenu,
                             QComboBox, QScrollArea, QSplitter, QPlainTextEdit, QTextBrowser, QTextEdit,
                             QStackedWidget, QInputDialog, QMessageBox, QApplication, QSizePolicy, QFileDialog)

from core import cli_resolver
from core.notes_store import EXTENSIONS, NotesStore, NoteConflict, valid_name
from ui.notes_markdown import (PREVIEW_LIMIT, render_markdown, plain_preview, toggle_task, looks_like_markdown_block,
                               apply_format, continue_list, local_path, slugify)

# Linked local files of these types open in their default app from the preview;
# anything else (programs, scripts, shortcuts) is only revealed in Explorer.
SAFE_TO_OPEN = {'.md', '.markdown', '.txt', '.log', '.csv', '.json', '.xml', '.yaml', '.yml', '.pdf', '.png',
                '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.svg', '.docx', '.doc', '.xlsx', '.xls', '.pptx',
                '.ppt', '.odt', '.rtf', '.html', '.htm', '.mp3', '.mp4', '.wav'}
FIND_LIMIT = 1000


def _button(text: str, callback=None, kind='') -> QPushButton:
    button = QPushButton(text)
    if kind:
        button.setProperty('noteKind', kind)
    if callback:
        button.clicked.connect(callback)
    return button


def _row(*widgets, stretch=False):
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    for widget in widgets:
        layout.addWidget(widget)
    if stretch:
        layout.addStretch(1)
    return layout


def _relative_time(timestamp: float) -> str:
    delta = max(0, int(time.time() - timestamp))
    if delta < 60:
        return 'Just now'
    if delta < 3600:
        return f'{delta // 60}m ago'
    if delta < 86400:
        return f'{delta // 3600}h ago'
    if delta < 172800:
        return 'Yesterday'
    return time.strftime('%b %d', time.localtime(timestamp))


# Separator and fence lines (=====, ----, |---|---|, ```python) say nothing about a note.
_RULE_LINE = re.compile(r'^\s*(?:(?:[=\-*_~#+|:]\s*){3,}|`{3,}.*|~{3,}.*)$')


def _excerpt(text: str, query: str = '') -> str:
    text = '\n'.join(line for line in text.splitlines() if not _RULE_LINE.match(line))
    text = re.sub(r'(?m)^\s*(?:#{1,6}|>|[-*+]\s*\[[ xX]\]|[-*+]|\d+[.)])\s*', '', text)
    text = re.sub(r'[`*_~]', '', text)
    flat = ' '.join(text.split())
    terms = query.split()
    match = re.search(re.escape(terms[0]), flat, re.IGNORECASE) if terms else None
    if match and match.start() > 60:
        # Show the words around the first search hit rather than the note's opening.
        start = flat.rfind(' ', 0, match.start() - 40) + 1
        flat = '…' + flat[start:]
    return flat[:160] or 'Empty note'


def _dropped_paths(mime) -> list[Path]:
    return [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile() and url.toLocalFile()]


class _ElidedLabel(QLabel):
    """One-line label that ends in … instead of being clipped mid-letter."""

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self):
        return QSize(0, super().sizeHint().height())

    def paintEvent(self, _event):
        painter = QPainter(self)
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)


class SourceEditor(QPlainTextEdit):
    markdown_pasted = pyqtSignal()
    files_dropped = pyqtSignal(list)
    lists_enabled = False  # Markdown notes continue "- ", "1." and "- [ ]" items on Enter

    def insertFromMimeData(self, source):
        text = source.text()
        super().insertFromMimeData(source)
        if looks_like_markdown_block(text):
            QTimer.singleShot(0, self.markdown_pasted.emit)

    def keyPressEvent(self, event):
        if (self.lists_enabled and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and event.modifiers() in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)
                and continue_list(self)):
            return
        super().keyPressEvent(event)

    # Files dragged onto the editor are imported as notes instead of pasting
    # their file:// URLs into the text.
    def dragEnterEvent(self, event):
        if _dropped_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if _dropped_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        paths = _dropped_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.files_dropped.emit(paths)
        else:
            super().dropEvent(event)


class NotesPage(QWidget):
    status = pyqtSignal(str)
    list_toggled = pyqtSignal(bool)  # popup layout: the note list replaced / gave back the note

    def __init__(self, parent=None, store=None):
        super().__init__(parent)
        self.store = store or NotesStore()
        self.current_key = None
        self.loaded_revision = None
        self.loaded_note = None
        self.dirty = False
        self.conflict = False
        self.mode = 'preview'
        self.filter = 'all'
        self.code_blocks = []
        self.task_total = 0
        self._cards = {}
        self._card_order = []
        self._shown_key = None  # note whose text the editor/preview currently shows
        self._preview_has_images = False
        self._anchors = set()
        self._find_open = False
        self._deferred = []
        self._loading = False
        self._compact = False
        self._normal_splitter_sizes = [355, 950]
        # Popup layout (Quick Notes window): one pane at a time, list or note.
        self._popup_layout = False
        self._list_open = False
        self._docked_splitter_state = None
        self._settings = isolated_settings(QSettings, 'AIManagerPublic', 'Notes')
        self._defer_timer = QTimer(self)
        self._defer_timer.setSingleShot(True)
        self._defer_timer.timeout.connect(self._run_deferred)
        self._build()
        self._connect()
        self._rebuild_filters()
        self._refresh_list()
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._schedule_scan)
        self._watcher.fileChanged.connect(self._schedule_scan)
        self._last_groups = list(self.store.groups)
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.timeout.connect(self.rescan)
        self._safety_timer = QTimer(self)
        self._safety_timer.timeout.connect(self.rescan)
        self._safety_timer.start(30000)
        self._sync_watches()
        self._update_footer()
        try:
            sizes = self._settings.value('splitter')
            if sizes:
                self.splitter.restoreState(sizes)
        except Exception:
            pass

    def _build(self):
        self.setObjectName('NotesPage')
        self.setStyleSheet(NOTES_STYLE)
        self.setAcceptDrops(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QWidget()
        hl = QHBoxLayout(header)
        hl.setContentsMargins(20, 12, 20, 12)
        hl.setSpacing(12)
        title = QLabel('Notes')
        title.setObjectName('NotesHeading')
        hl.addWidget(title)
        self.path_label = QLabel('▱  Storage:  ' + str(self.store.root))
        self.path_label.setObjectName('NotesPath')
        self.path_label.setToolTip(str(self.store.root))
        self.path_label.setMinimumWidth(0)
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hl.addWidget(self.path_label, 1)
        self.import_button = _button('⇪  Import', self.import_dialog)
        self.import_button.setToolTip('Copy .md / .txt files into Notes (you can also drag files onto this page).')
        hl.addWidget(self.import_button)
        hl.addWidget(_button('▱  Open Notes Folder', self.open_folder))
        self.total_label = QLabel()
        self.total_label.setObjectName('NotesMono')
        hl.addWidget(self.total_label)
        root.addWidget(header)
        self.header_bar = header

        self.filter_scroller = QScrollArea()
        self.filter_scroller.setObjectName('FilterScroller')
        self.filter_scroller.setWidgetResizable(True)
        self.filter_scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.filter_scroller.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.filter_scroller.setFixedHeight(57)
        root.addWidget(self.filter_scroller)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        root.addWidget(self.splitter, 1)
        left = QWidget()
        left.setObjectName('NotesLeft')
        left.setMinimumWidth(255)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(12, 12, 12, 8)
        ll.setSpacing(10)
        search_row = _row()
        self.search = QLineEdit()
        self.search.setPlaceholderText('⌕   Search notes by title or content...')
        self.search.setToolTip('Ctrl+K to focus note search. Every word must match, in any order.\n'
                               'Alt+Up / Alt+Down open the previous / next note in the list.')
        self.search.setClearButtonEnabled(True)
        search_row.addWidget(self.search, 1)
        shortcut = QLabel('Ctrl+K')
        shortcut.setObjectName('NotesMono')
        search_row.addWidget(shortcut)
        ll.addLayout(search_row)
        sort_row = _row(QLabel('Sort:'))
        self.sort = QComboBox()
        self.sort.addItem('Last modified (Recent first)', 'modified')
        self.sort.addItem('Title (A–Z)', 'title')
        self.sort.addItem('Created date', 'created')
        sort_row.addWidget(self.sort, 1)
        self.list_count = QLabel()
        self.list_count.setObjectName('NotesMono')
        sort_row.addWidget(self.list_count)
        ll.addLayout(sort_row)
        self.list_scroll = QScrollArea()
        self.list_scroll.setWidgetResizable(True)
        self.list_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_content = QWidget()
        self.list_layout = QVBoxLayout(self.list_content)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(7)
        self.list_scroll.setWidget(self.list_content)
        ll.addWidget(self.list_scroll, 1)
        self.splitter.addWidget(left)
        self.left_pane = left

        right = QWidget()
        right.setObjectName('NotesRight')
        right.setMinimumWidth(320)
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        actions = QWidget()
        action_layout = QVBoxLayout(actions)
        action_layout.setContentsMargins(14, 9, 14, 9)
        action_layout.setSpacing(7)
        al = QHBoxLayout()
        al.setSpacing(8)
        self.title_edit = QLineEdit()
        self.title_edit.setObjectName('NotesTitleEdit')
        self.title_edit.setPlaceholderText('Select or create a note')
        self.title_edit.setMinimumWidth(120)
        al.addWidget(self.title_edit, 1)
        self.format_label = QLabel('Format:')
        al.addWidget(self.format_label)
        self.format_select = QComboBox()
        self.format_select.addItem('Markdown (.md)', '.md')
        self.format_select.addItem('Text (.txt)', '.txt')
        self.format_select.setToolTip('Changes only the file extension; note contents are preserved.')
        al.addWidget(self.format_select)
        self.group_label = QLabel('Group:')
        al.addWidget(self.group_label)
        self.group_select = QComboBox()
        self.group_select.setMinimumWidth(120)
        al.addWidget(self.group_select)
        action_layout.addLayout(al)
        al = QHBoxLayout()
        al.setSpacing(8)
        self.pin_button = _button('★ Pin', self.toggle_pin)
        al.addWidget(self.pin_button)
        self.save_state = QLabel('Ready')
        self.save_state.setObjectName('NotesState')
        al.addWidget(self.save_state)
        al.addStretch(1)
        self.archive_button = _button('Archive', self.archive_selected)
        self.delete_button = _button('Move to Trash', self.trash_selected)
        al.addWidget(self.archive_button)
        al.addWidget(self.delete_button)
        self.more_button = _button('Actions ▾')
        more_menu = QMenu(self.more_button)
        self.restore_action = more_menu.addAction('Archive / Restore', self.archive_selected)
        more_menu.addAction('Move to Trash / Delete', self.trash_selected)
        more_menu.addAction('Open in VS Code', self.open_vscode)
        more_menu.addAction('Open in Notepad', self.open_notepad)
        more_menu.addAction('Reveal in File Explorer', self.reveal_note)
        more_menu.addAction('Copy Contents', self.copy_note)
        more_menu.addAction('Copy Path', self.copy_path)
        self.more_button.setMenu(more_menu)
        self.more_button.hide()
        al.addWidget(self.more_button)
        action_layout.addLayout(al)
        rl.addWidget(actions)

        self.conflict_bar = QWidget()
        cb = _row(QLabel('External change detected. Choose which content to keep.'),
                  _button('Reload external', self.reload_external),
                  _button('Keep mine', self.keep_mine),
                  _button('Save mine as new', self.save_mine_as_new))
        cb.setContentsMargins(14, 7, 14, 7)
        self.conflict_bar.setLayout(cb)
        self.conflict_bar.setObjectName('ConflictBar')
        self.conflict_bar.hide()
        rl.addWidget(self.conflict_bar)

        meta = QWidget()
        ml = QVBoxLayout(meta)
        ml.setContentsMargins(18, 5, 18, 8)
        self.meta_label = QLabel('Select a note to read or edit.')
        self.meta_label.setObjectName('NotesMono')
        self.meta_label.setWordWrap(True)
        ml.addWidget(self.meta_label)
        rl.addWidget(meta)
        self.meta_bar = meta

        toolbar = QWidget()
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(14, 6, 14, 6)
        tb.setSpacing(3)
        self.format_buttons = {}
        self.format_actions = {}
        format_menu = QMenu(self)
        for action, label, tip in [('bold', 'B', 'Bold (Ctrl+B)'), ('italic', 'I', 'Italic (Ctrl+I)'),
                                   ('code', '</>', 'Inline code'), ('bullet', '☷', 'Bulleted list'),
                                   ('check', '☑', 'Checklist'), ('heading', 'T', 'Heading'),
                                   ('link', '↗', 'Link')]:
            button = _button(label, lambda _=False, a=action: self.format_note(a))
            button.setToolTip(tip)
            button.setObjectName('FormatButton')
            button.setFixedWidth(34)
            self.format_buttons[action] = button
            tb.addWidget(button)
            self.format_actions[action] = format_menu.addAction(tip.split(' (')[0],
                lambda _=False, a=action: self.format_note(a))
        self.format_menu_button = _button('Format ▾')
        self.format_menu_button.setMenu(format_menu)
        self.format_menu_button.hide()
        tb.addWidget(self.format_menu_button)
        tb.addStretch(1)
        self.find_button = _button('⌕', self.open_find)
        self.find_button.setObjectName('FormatButton')
        self.find_button.setFixedWidth(34)
        self.find_button.setToolTip('Find in note (Ctrl+F)')
        tb.addWidget(self.find_button)
        self.raw_button = _button('Raw / Edit', lambda: self.set_mode('raw'))
        self.preview_button = _button('Preview', lambda: self.set_mode('preview'))
        self.raw_button.setToolTip('Edit the source text (Ctrl+E toggles)')
        self.preview_button.setToolTip('Rendered Markdown (Ctrl+E toggles)')
        tb.addWidget(self.raw_button)
        tb.addWidget(self.preview_button)
        rl.addWidget(toolbar)

        self.find_bar = QWidget()
        self.find_bar.setObjectName('FindBar')
        fb = QHBoxLayout(self.find_bar)
        fb.setContentsMargins(14, 5, 14, 5)
        fb.setSpacing(4)
        self.find_input = QLineEdit()
        self.find_input.setPlaceholderText('Find in this note')
        self.find_input.setClearButtonEnabled(True)
        fb.addWidget(self.find_input, 1)
        self.find_count = QLabel()
        self.find_count.setObjectName('NotesMono')
        self.find_count.setMinimumWidth(78)
        self.find_count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        fb.addWidget(self.find_count)
        for text, tip, callback in (('↑', 'Previous match (Shift+Enter, Shift+F3)', lambda: self.find_next(True)),
                                    ('↓', 'Next match (Enter, F3)', lambda: self.find_next()),
                                    ('✕', 'Close (Esc)', self.close_find)):
            button = _button(text, callback)
            button.setObjectName('FormatButton')
            button.setFixedWidth(30)
            button.setToolTip(tip)
            fb.addWidget(button)
        self.find_bar.hide()
        rl.addWidget(self.find_bar)

        self.content_stack = QStackedWidget()
        self.editor = SourceEditor()
        self.editor.setObjectName('NotesSource')
        self.editor.setPlaceholderText('Write here. Markdown is saved as plain text.')
        self.preview = QTextBrowser()
        self.preview.setObjectName('NotesPreview')
        self.preview.setOpenLinks(False)
        self.preview.setOpenExternalLinks(False)
        self.empty = QLabel('No note selected\n\nCreate a note or choose one from the list.\n'
                            'Drop .md or .txt files here to import them.')
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setObjectName('NotesEmpty')
        self.content_stack.addWidget(self.editor)
        self.content_stack.addWidget(self.preview)
        self.content_stack.addWidget(self.empty)
        rl.addWidget(self.content_stack, 1)

        footer = QWidget()
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(14, 8, 14, 8)
        fl.setSpacing(8)
        self.watcher_label = QLabel()
        self.watcher_label.setObjectName('NotesMono')
        self.conflict_label = QLabel()
        self.conflict_label.setObjectName('NotesMono')
        fl.addWidget(self.watcher_label)
        fl.addWidget(self.conflict_label)
        fl.addStretch(1)
        self.vscode_button = _button('↗  Open in VS Code', self.open_vscode)
        self.notepad_button = _button('Open in Notepad', self.open_notepad)
        self.copy_button = _button('Copy Contents', self.copy_note)
        for button in (self.vscode_button, self.notepad_button, self.copy_button):
            fl.addWidget(button)
        rl.addWidget(footer)
        self.footer_bar = footer
        self.splitter.addWidget(right)
        self.right_pane = right
        self.splitter.setSizes([355, 950])
        self._set_selected_enabled(False)
        self.content_stack.setCurrentWidget(self.empty)
        self.editor.ensurePolished()
        self.editor.setTabStopDistance(self.editor.fontMetrics().horizontalAdvance(' ') * 4)

    def _connect(self):
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(lambda: self._refresh_list(keep_scroll=False))
        self.search.textChanged.connect(lambda: self._search_timer.start(120))
        self.sort.currentIndexChanged.connect(lambda: self._refresh_list(keep_scroll=False))
        self.group_select.currentTextChanged.connect(self.change_group)
        self.format_select.currentIndexChanged.connect(self.change_format)
        self.editor.textChanged.connect(self._edited)
        self.editor.markdown_pasted.connect(self._markdown_pasted)
        self.editor.files_dropped.connect(self.import_files)
        self.editor.installEventFilter(self)
        self.find_input.installEventFilter(self)
        self.find_input.textChanged.connect(self._find_changed)
        self.title_edit.editingFinished.connect(self.rename_selected)
        self.title_edit.textEdited.connect(self._title_edited)
        self.preview.anchorClicked.connect(self._preview_link)
        self.preview.highlighted.connect(self._link_hovered)
        QShortcut(QKeySequence('Ctrl+K'), self, activated=self.focus_search)
        QShortcut(QKeySequence('Ctrl+N'), self, activated=self.new_note)
        QShortcut(QKeySequence('Ctrl+S'), self, activated=self.flush)
        QShortcut(QKeySequence('Ctrl+B'), self, activated=lambda: self.format_note('bold'))
        QShortcut(QKeySequence('Ctrl+I'), self, activated=lambda: self.format_note('italic'))
        QShortcut(QKeySequence('Ctrl+E'), self, activated=self.toggle_mode)
        QShortcut(QKeySequence('Ctrl+F'), self, activated=self.open_find)
        QShortcut(QKeySequence('F3'), self, activated=lambda: self.find_next())
        QShortcut(QKeySequence('Shift+F3'), self, activated=lambda: self.find_next(True))
        QShortcut(QKeySequence('Alt+Up'), self, activated=lambda: self.select_adjacent(-1))
        QShortcut(QKeySequence('Alt+Down'), self, activated=lambda: self.select_adjacent(1))
        self._escape = QShortcut(QKeySequence('Escape'), self, activated=self.close_find)
        self._escape.setEnabled(False)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self.flush)
        self.title_timer = QTimer(self)
        self.title_timer.setSingleShot(True)
        self.title_timer.timeout.connect(self.rename_selected)
        self._rerender_timer = QTimer(self)
        self._rerender_timer.setSingleShot(True)
        self._rerender_timer.timeout.connect(self._rerender_preview)

    def _defer(self, callback):
        """Run after Qt finishes the pending layout (scroll ranges are final then)."""
        self._deferred.append(callback)
        self._defer_timer.start(0)

    def _run_deferred(self):
        callbacks, self._deferred = self._deferred, []
        for callback in callbacks:
            callback()

    def _title_edited(self):
        if not self._loading and self.current_key:
            self.title_timer.start(700)

    def eventFilter(self, obj, event):
        if obj is self.editor and event.type() == event.Type.FocusOut:
            self.flush()
        elif obj is self.find_input and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.close_find()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.find_next(bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
                return True
        return super().eventFilter(obj, event)

    def focus_search(self):
        if self._popup_layout:
            self.set_list_visible(True)
        self.search.setFocus()
        self.search.selectAll()

    # ------------------------------------------------------ popup layout
    def set_popup_layout(self, popup):
        """Quick Notes window layout: no page header, metadata or footer, the
        title gets its whole row (format and group stay in the full page),
        and the note list REPLACES the note (one pane at a time) instead of
        sitting beside it. The main window's layout comes back unchanged."""
        popup = bool(popup)
        if popup == self._popup_layout:
            return
        if popup:
            self._docked_splitter_state = self.splitter.saveState()
        self._popup_layout = popup
        for widget in (self.header_bar, self.meta_bar, self.footer_bar, self.format_label, self.format_select,
                       self.group_label, self.group_select):
            widget.setVisible(not popup)
        if popup:
            self.set_list_visible(self.current_key is None)
            return
        self._list_open = False
        self.filter_scroller.show()
        self.left_pane.show()
        self.right_pane.show()
        if self._docked_splitter_state is not None:
            self.splitter.restoreState(self._docked_splitter_state)
            self._docked_splitter_state = None

    def popup_layout(self):
        return self._popup_layout

    def list_visible(self):
        return self._list_open if self._popup_layout else True

    def set_list_visible(self, visible):
        """Popup layout only: show the note list (with filters) or the note."""
        if not self._popup_layout:
            return
        visible = bool(visible) or self.current_key is None   # nothing to show but the list
        self._list_open = visible
        self.filter_scroller.setVisible(visible)
        self.left_pane.setVisible(visible)
        self.right_pane.setVisible(not visible)
        if visible:
            self._update_card_selection()
            self.search.setFocus()
        else:
            self.focus_content()
        self.list_toggled.emit(visible)

    def focus_content(self):
        """Put the keyboard where the reader is: the editor (Raw) or the preview."""
        if self._popup_layout and self._list_open:
            self.search.setFocus()
        elif self.current_key and self.content_stack.currentWidget() in (self.editor, self.preview):
            self.content_stack.currentWidget().setFocus()

    def _open_card(self, key):
        self.select_note(key)
        if self._popup_layout and self.current_key == key:
            self.set_list_visible(False)

    def _rebuild_filters(self):
        position = self.filter_scroller.horizontalScrollBar().value()
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(14, 7, 14, 7)
        row.setSpacing(7)
        row.addWidget(_button('+  New Note', self.new_note, 'primary'))
        active = self.store.all()
        specs = [('all', f'All Notes  {len(active)}'),
                 ('pinned', f'★ Pinned  {sum(n.pinned for n in active)}')]
        for group in self.store.groups:
            specs.append((f'group:{group}', f'● {group}  {sum(n.group.casefold() == group.casefold() for n in active)}'))
        if any(n.group == 'Other' for n in active) and not any(g.casefold() == 'other' for g in self.store.groups):
            specs.append(('group:Other', f'● Other  {sum(n.group == "Other" for n in active)}'))
        for key, label in specs:
            button = _button(label, lambda _=False, value=key: self.set_filter(value))
            button.setProperty('active', key == self.filter)
            row.addWidget(button)
        row.addWidget(_button('+ Add Group', self.add_group))
        for key, label in (('archive', f'Archived  {len(self.store.all("archive"))}'),
                           ('trash', f'Trash  {len(self.store.all("trash"))}')):
            button = _button(label, lambda _=False, value=key: self.set_filter(value))
            button.setProperty('active', key == self.filter)
            row.addWidget(button)
        row.addStretch(1)
        self.filter_scroller.setWidget(box)
        self._defer(lambda: self.filter_scroller.horizontalScrollBar().setValue(position))
        self.total_label.setText(f'{len(active)} notes  ·  {len(self.store.groups)} groups')
        old = self.group_select.currentText()
        self.group_select.blockSignals(True)
        self.group_select.clear()
        self.group_select.addItems(['Other'] + [g for g in self.store.groups if g.casefold() != 'other'])
        self.group_select.setCurrentText(old)
        self.group_select.blockSignals(False)

    def set_filter(self, value):
        if not self.flush():
            return
        self.filter = value
        self._rebuild_filters()
        self._refresh_list(keep_scroll=False)

    def _visible_notes(self):
        filter_key = self.filter
        collection = filter_key if filter_key in ('archive', 'trash') else 'active'
        group = filter_key[6:] if filter_key.startswith('group:') else None
        return self.store.all(collection, group, filter_key == 'pinned',
                              self.search.text(), self.sort.currentData())

    def _refresh_list(self, keep_scroll=True):
        bar = self.list_scroll.verticalScrollBar()
        position = bar.value() if keep_scroll else 0
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        notes = self._visible_notes()
        self._cards = {}
        self._card_order = [note.key for note in notes]
        self.list_count.setText(f'{len(notes)} notes')
        if not notes:
            message = ('No search matches.' if self.search.text().strip() else
                       'Trash is empty.' if self.filter == 'trash' else
                       'Archive is empty.' if self.filter == 'archive' else
                       'No notes here yet. Create one or drop .md / .txt files here.')
            label = QLabel(message)
            label.setObjectName('NotesEmptyList')
            label.setWordWrap(True)
            self.list_layout.addWidget(label)
        for note in notes:
            card = self._make_card(note)
            self._cards[note.key] = card
            self.list_layout.addWidget(card)
        self.list_layout.addStretch(1)
        self._defer(lambda: bar.setValue(position))

    def _make_card(self, note):
        card = QPushButton()
        card.setObjectName('NoteCard')
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        card.setMinimumHeight(114)
        card.clicked.connect(lambda _=False, key=note.key: self._open_card(key))
        card.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        card.customContextMenuRequested.connect(
            lambda pos, button=card, key=note.key: self._show_note_menu(key, button.mapToGlobal(pos)))
        body = QVBoxLayout(card)
        body.setContentsMargins(10, 9, 10, 8)
        body.setSpacing(4)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        card.title_label = _ElidedLabel()
        card.title_label.setObjectName('CardTitle')
        card.title_label.setMaximumHeight(22)
        top.addWidget(card.title_label, 1)
        card.age_label = QLabel()
        card.age_label.setObjectName('CardDetail')
        top.addWidget(card.age_label)
        body.addLayout(top)
        card.excerpt_label = QLabel()
        card.excerpt_label.setObjectName('CardExcerpt')
        card.excerpt_label.setWordWrap(True)
        card.excerpt_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        card.excerpt_label.ensurePolished()
        # Exactly two lines: a third line used to show up cut in half.
        card.excerpt_label.setFixedHeight(card.excerpt_label.fontMetrics().lineSpacing() * 2)
        body.addWidget(card.excerpt_label)
        card.detail_label = QLabel()
        card.detail_label.setObjectName('CardDetail')
        body.addWidget(card.detail_label)
        self._fill_card(card, note)
        return card

    def _fill_card(self, card, note):
        title = ('★  ' if note.pinned else '') + note.title
        card.setProperty('selected', note.key == self.current_key)
        card.setToolTip(str(note.path))
        card.title_label.setText(title)
        card.title_label.setToolTip(note.title)
        card.age_label.setText(_relative_time(note.modified))
        card.excerpt_label.setText(_excerpt(note.text, self.search.text()))
        card.detail_label.setText(f'{note.group}   ·   {note.size / 1024:.1f} KB   ·   {note.path.suffix}')
        card.style().unpolish(card)
        card.style().polish(card)

    def _sync_list(self):
        """Update cards in place when the visible order is unchanged; rebuild otherwise."""
        notes = self._visible_notes()
        if [note.key for note in notes] != self._card_order:
            self._refresh_list()
            return
        for note in notes:
            self._fill_card(self._cards[note.key], note)

    def _update_card_selection(self):
        if self.current_key and self.current_key not in self._cards:
            self._refresh_list()
            return
        for key, card in self._cards.items():
            if bool(card.property('selected')) != (key == self.current_key):
                card.setProperty('selected', key == self.current_key)
                card.style().unpolish(card)
                card.style().polish(card)
        card = self._cards.get(self.current_key)
        if card is not None:
            # Skipped if the list was rebuilt meanwhile (that card is then deleted).
            self._defer(lambda: card in self._cards.values() and self.list_scroll.ensureWidgetVisible(card, 0, 8))

    def select_adjacent(self, step):
        keys = self._card_order
        if not keys:
            return
        index = keys.index(self.current_key) + step if self.current_key in keys else 0
        self.select_note(keys[max(0, min(len(keys) - 1, index))])

    def _show_note_menu(self, key, global_pos):
        self.select_note(key)
        if self.current_key != key:
            return
        note = self.store.notes[key]
        menu = QMenu(self)
        menu.addAction('Unpin' if note.pinned else 'Pin', self.toggle_pin)
        if note.collection == 'active':
            groups = menu.addMenu('Move to Group')
            for group in ['Other'] + [g for g in self.store.groups if g.casefold() != 'other']:
                action = groups.addAction(group, lambda _=False, name=group: self.group_select.setCurrentText(name))
                action.setCheckable(True)
                action.setChecked(group.casefold() == note.group.casefold())
            groups.addSeparator()
            groups.addAction('New Group...', self._move_to_new_group)
        menu.addSeparator()
        menu.addAction('Open in VS Code', self.open_vscode)
        menu.addAction('Open in Notepad', self.open_notepad)
        menu.addAction('Reveal in File Explorer', self.reveal_note)
        menu.addAction('Copy Path', self.copy_path)
        menu.addSeparator()
        menu.addAction('Archive' if note.collection == 'active' else 'Restore', self.archive_selected)
        menu.addAction('Delete Permanently' if note.collection == 'trash' else 'Move to Trash', self.trash_selected)
        menu.exec(global_pos)

    def _move_to_new_group(self):
        name, ok = QInputDialog.getText(self, 'New Group', 'Group name:')
        if not ok:
            return
        try:
            group = self.store.add_group(name)
            self._rebuild_filters()
            self._sync_watches()
            self.group_select.setCurrentText(group)
        except (OSError, ValueError) as error:
            self._error(error)

    def _set_selected_enabled(self, enabled):
        for widget in (self.title_edit, self.format_select, self.group_select, self.pin_button, self.archive_button,
                       self.delete_button, self.vscode_button, self.notepad_button, self.copy_button,
                       self.raw_button, self.preview_button, self.editor, self.format_menu_button,
                       self.find_button, *self.format_buttons.values()):
            widget.setEnabled(enabled)

    def select_note(self, key, focus=True):
        if key == self.current_key:
            return
        if not self.flush():
            return
        if not self.rename_selected():
            return
        note = self.store.notes.get(key)
        if not note:
            self.rescan()
            return
        self.current_key = key
        self.loaded_revision = note.revision
        self.loaded_note = note
        self.dirty = False
        self.conflict = False
        self.conflict_bar.hide()
        self._loading = True
        self.editor.setPlainText(note.text)
        self.editor.lists_enabled = note.kind == 'Markdown'
        self.title_edit.setText(note.title)
        self.title_edit.setCursorPosition(0)  # long titles show their beginning, not their end
        self.format_select.setCurrentIndex(0 if note.kind == 'Markdown' else 1)
        self.group_select.setCurrentText(note.group)
        self._loading = False
        self._set_selected_enabled(True)
        self.group_select.setEnabled(note.collection == 'active')
        self.archive_button.setText('Restore' if note.collection != 'active' else 'Archive')
        self.delete_button.setText('Delete Permanently' if note.collection == 'trash' else 'Move to Trash')
        self.pin_button.setText('★ Pinned' if note.pinned else '★ Pin')
        self._update_meta()
        self._set_state('Ready')
        self.set_mode(self.store.view_mode(key), remember=False, focus=focus)
        self._update_card_selection()
        self._sync_watches()
        self._update_footer()

    def _clear_selection(self):
        self.current_key = None
        self.loaded_revision = None
        self.loaded_note = None
        self._shown_key = None
        self.dirty = self.conflict = False
        self.save_timer.stop()
        self.title_timer.stop()
        self.conflict_bar.hide()
        self._loading = True
        self.editor.clear()
        self.title_edit.clear()
        self.format_select.setCurrentIndex(0)
        self._loading = False
        self.meta_label.setText('Select a note to read or edit.')
        self.content_stack.setCurrentWidget(self.empty)
        self.close_find()
        self._set_selected_enabled(False)
        self._refresh_list()
        self._sync_watches()
        self._update_footer()
        # Popup: with no note left to show, offer the list. Deferred, because
        # archive/trash clear the selection and then select the moved note.
        self._defer(lambda: self._popup_layout and self.current_key is None and self.set_list_visible(True))

    def _update_meta(self):
        note = self.store.notes.get(self.current_key)
        if not note:
            return
        text = self.editor.toPlainText()
        count = len(text.split())
        self.meta_label.setText(f'{note.path}   ·   {count} words   ·   {len(text)} characters   ·   {note.kind}')
        self.meta_label.setToolTip(str(note.path))

    def _set_state(self, value):
        self.save_state.setText('●  ' + value)
        self.save_state.setProperty('state', value)
        self.save_state.style().unpolish(self.save_state)
        self.save_state.style().polish(self.save_state)

    def _edited(self):
        if self._loading or not self.current_key:
            return
        self.dirty = True
        self._set_state('Conflict' if self.conflict else 'Modified')
        self._update_meta()
        self.save_timer.start(350)
        if self._find_open:
            self._highlight_matches()

    def flush(self, overwrite=False):
        self.save_timer.stop()
        if not self.current_key or not self.dirty:
            return True
        if self.conflict and not overwrite:
            self._set_state('Conflict')
            return False
        self._set_state('Saving...')
        try:
            note = self.store.save(self.current_key, self.editor.toPlainText(), self.loaded_revision, overwrite)
        except NoteConflict:
            self.conflict = True
            self.conflict_bar.show()
            self._set_state('Conflict')
            self._update_footer()
            return False
        except (OSError, UnicodeError, ValueError) as error:
            self._set_state('Save failed')
            self.status.emit(f'Notes save failed: {error}')
            return False
        self.loaded_revision = note.revision
        self.loaded_note = note
        self.dirty = False
        self.conflict = False
        self.conflict_bar.hide()
        self._set_state('Saved locally')
        self._sync_list()
        self._sync_watches()
        self._update_footer()
        return True

    # ------------------------------------------------------------ viewing
    @staticmethod
    def _fraction(widget):
        bar = widget.verticalScrollBar()
        return bar.value() / bar.maximum() if bar.maximum() > 0 else 0.0

    def _scroll(self, widget, value=None, fraction=None):
        def apply():
            bar = widget.verticalScrollBar()
            bar.setValue(value if value is not None else round((fraction or 0.0) * bar.maximum()))
        apply()
        self._defer(apply)

    def toggle_mode(self):
        if self.current_key:
            self.set_mode('preview' if self.mode == 'raw' else 'raw')

    def set_mode(self, mode, remember=True, focus=True):
        note = self.store.notes.get(self.current_key)
        if not note:
            return
        if mode not in ('raw', 'preview'):
            return
        source = self.editor.toPlainText()
        if mode == 'preview' and len(source) > PREVIEW_LIMIT:
            self.status.emit('This note is too large to render as Markdown; showing the raw text.')
            mode, remember = 'raw', False
        previous = self.content_stack.currentWidget()
        same_note = self._shown_key == note.key
        fraction = self._fraction(previous) if same_note and previous in (self.editor, self.preview) else 0.0
        self.mode = mode
        if remember:
            try:
                self.store.set_view_mode(note.key, mode)
            except OSError as error:
                self.status.emit(f'Could not remember note view: {error}')
        if mode == 'preview':
            keep = self.preview.verticalScrollBar().value() if same_note and previous is self.preview else None
            self._render_preview(note, source)
            self.content_stack.setCurrentWidget(self.preview)
            self._scroll(self.preview, value=keep, fraction=fraction)
        else:
            self.content_stack.setCurrentWidget(self.editor)
            if same_note and previous is self.preview:
                self._scroll(self.editor, fraction=fraction)
                self._defer(self._cursor_into_view)
            if focus:
                self.editor.setFocus()
        self._shown_key = note.key
        for button, active in ((self.raw_button, mode == 'raw'), (self.preview_button, mode == 'preview')):
            button.setProperty('active', active)
            button.style().unpolish(button)
            button.style().polish(button)
        if self._find_open:
            self._highlight_matches()

    def _render_preview(self, note, source):
        width = max(480, self.preview.viewport().width() - 70)
        try:
            rendered, self.code_blocks, self.task_total = render_markdown(source, note.path.parent, width)
        except Exception as error:  # noqa: BLE001 - a preview must never take the app down
            rendered, self.code_blocks, self.task_total = plain_preview(source), [], 0
            self.status.emit(f'Markdown preview failed ({type(error).__name__}: {error}); showing plain text.')
        self._preview_has_images = '<img ' in rendered
        self._anchors = set(re.findall(r' id="([^"]+)"', rendered))
        self.preview.setHtml(rendered)

    def _rerender_preview(self):
        if self.current_key and self.mode == 'preview' and self.content_stack.currentWidget() is self.preview:
            self.set_mode('preview', remember=False, focus=False)

    def _cursor_into_view(self):
        """After a preview→raw switch, typing continues where the reader was looking."""
        viewport = self.editor.viewport().rect()
        if not viewport.contains(self.editor.cursorRect()):
            self.editor.setTextCursor(self.editor.cursorForPosition(viewport.topLeft()))

    def _markdown_pasted(self):
        note = self.store.notes.get(self.current_key)
        if note and note.kind == 'Markdown':
            self.set_mode('preview')

    def _link_hovered(self, url):
        value = url.toString()
        self.preview.setToolTip('' if url.isEmpty() else
                                'Copy this code block' if value.startswith('copycode:') else
                                'Tick / untick this item (saved to the file)' if value.startswith('task:') else
                                'Jump to this section' if value.startswith('#') else value)

    def _preview_link(self, url):
        value = url.toString()
        if value.startswith('copycode:'):
            try:
                QApplication.clipboard().setText(self.code_blocks[int(value.split(':', 1)[1])])
                self.status.emit('Code block copied.')
            except (IndexError, ValueError):
                pass
        elif value.startswith('task:'):
            try:
                self._toggle_task(int(value.split(':', 1)[1]))
            except ValueError:
                pass
        elif url.scheme().lower() in ('https', 'http', 'mailto'):
            QDesktopServices.openUrl(url)
        elif value.startswith('#'):
            self._scroll_to_anchor(url.fragment())
        else:
            self._open_local_link(value)

    def _toggle_task(self, ordinal):
        source = self.editor.toPlainText()
        updated = toggle_task(source, ordinal, self.task_total)
        if updated == source:
            self.status.emit('That checklist item could not be matched to one source line; '
                             'change it in Raw / Edit instead.')
            return
        index = next(i for i, (a, b) in enumerate(zip(source, updated)) if a != b)
        # One-character edit through the document keeps Ctrl+Z working.
        # Qt counts UTF-16 units, so emoji before the box shift the position.
        position = len(source[:index].encode('utf-16-le')) // 2
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(position)
        cursor.setPosition(position + 1, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(updated[index])
        self.set_mode('preview', focus=False)
        self.flush()

    def _scroll_to_anchor(self, fragment):
        # Qt scrolls to the top for an unknown anchor, so only real ones are used.
        name = next((n for n in (fragment, fragment.lower(), slugify(fragment)) if n in self._anchors), None)
        if name:
            self.preview.scrollToAnchor(name)
        else:
            self.status.emit(f'No section named "{fragment}" in this note.')

    def _open_local_link(self, value):
        note = self.store.notes.get(self.current_key)
        path = local_path(value, note.path.parent if note else None)
        if path is None:
            self.status.emit(f'Link not opened: {value}')
            return
        fragment = value.split('#', 1)[1] if '#' in value else ''
        key = self.store.key_for(path)
        if key:
            target = self.store.notes[key]
            if key not in self._cards:
                self.filter = target.collection if target.collection != 'active' else 'all'
                self._rebuild_filters()
            self.select_note(key)
            if fragment and self.current_key == key and self.mode == 'preview':
                self._scroll_to_anchor(fragment)
        elif path.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        elif path.is_file() and path.suffix.lower() in SAFE_TO_OPEN:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        elif path.is_file():
            self._reveal(path)
            self.status.emit(f'{path.name} was shown in File Explorer; program files are never started from a note.')
        else:
            self.status.emit(f'Linked file not found: {path}')

    # --------------------------------------------------------------- find
    def _find_target(self):
        widget = self.content_stack.currentWidget()
        return widget if widget in (self.editor, self.preview) and self.current_key else None

    def open_find(self):
        target = self._find_target()
        if target is None:
            return
        self._find_open = True
        self._escape.setEnabled(True)
        self.find_bar.show()
        selected = target.textCursor().selectedText()
        if selected and '\u2029' not in selected and len(selected) < 200:
            self.find_input.setText(selected)
        elif not self.find_input.text() and self.search.text().strip():
            self.find_input.setText(self.search.text().strip())
        self.find_input.setFocus()
        self.find_input.selectAll()
        self._highlight_matches()

    def close_find(self):
        if not self._find_open:
            return
        self._find_open = False
        self._escape.setEnabled(False)
        self.find_bar.hide()
        for widget in (self.editor, self.preview):
            widget.setExtraSelections([])
        target = self._find_target()
        if target is not None:
            target.setFocus()

    def _find_changed(self):
        target = self._find_target()
        if not self._find_open:
            return
        if target is not None:
            cursor = target.textCursor()
            cursor.setPosition(cursor.selectionStart())
            target.setTextCursor(cursor)
        self.find_next()

    def find_next(self, backward=False):
        target = self._find_target()
        if target is None:
            return
        if not self._find_open:
            self.open_find()
            return
        query = self.find_input.text()
        if query:
            flags = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
            if not target.find(query, flags):
                cursor = target.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start)
                target.setTextCursor(cursor)
                target.find(query, flags)
        self._highlight_matches()

    def _highlight_matches(self):
        for widget in (self.editor, self.preview):
            widget.setExtraSelections([])
        target = self._find_target()
        query = self.find_input.text() if self._find_open else ''
        if target is None or not query:
            self.find_count.setText('')
            return
        style = QTextCharFormat()
        style.setBackground(QColor('#6b5415'))
        style.setForeground(QColor('#fff3c4'))
        document = target.document()
        cursor = QTextCursor(document)
        selections, starts = [], []
        while len(selections) < FIND_LIMIT:
            cursor = document.find(query, cursor)
            if cursor.isNull():
                break
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format = style
            selections.append(selection)
            starts.append(cursor.selectionStart())
        target.setExtraSelections(selections)
        current = target.textCursor()
        if not starts:
            self.find_count.setText('No matches')
        else:
            index = starts.index(current.selectionStart()) + 1 if current.selectionStart() in starts \
                and current.hasSelection() else 0
            total = f'{len(starts)}+' if len(starts) >= FIND_LIMIT else str(len(starts))
            self.find_count.setText(f'{index} of {total}' if index else f'{total} matches')

    # ------------------------------------------------------------ editing
    def format_note(self, action):
        note = self.store.notes.get(self.current_key)
        if not note:
            return
        self.set_mode('raw')
        url = ''
        if action == 'link':
            url, ok = QInputDialog.getText(self, 'Insert Link', 'URL (https://):', text='https://')
            if not ok or not url.startswith(('https://', 'http://', 'mailto:')):
                return
        apply_format(self.editor, action, url)
        self.editor.setFocus()

    def new_note(self):
        if not self.flush() or not self.rename_selected():
            return
        group = self.filter[6:] if self.filter.startswith('group:') else 'Other'
        try:
            note = self.store.create('Untitled Note', group, '.md')
        except (OSError, ValueError) as error:
            self._error(error)
            return
        self.filter = 'all'
        self._rebuild_filters()
        self.select_note(note.key)
        if self._popup_layout:
            self.set_list_visible(False)
        self.set_mode('raw')
        self.editor.setFocus()
        QTimer.singleShot(0, self.editor.setFocus)
        self._sync_watches()

    def import_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, 'Import into Notes', str(self.store.root.parent),
                                                'Notes (*.md *.markdown *.txt)')
        if paths:
            self.import_files([Path(p) for p in paths])

    def import_files(self, paths):
        """Copy dropped/chosen files into the current group; originals are untouched."""
        if not self.flush() or not self.rename_selected():
            return
        group = self.filter[6:] if self.filter.startswith('group:') else 'Other'
        imported, problems, copied = [], [], 0
        for path in paths:
            outside = self.store.key_for(path) is None
            try:
                imported.append(self.store.import_file(path, group))
                copied += outside
            except (OSError, ValueError) as error:
                problems.append(f'{Path(path).name}: {error}')
        if imported:
            if any(note.key not in self._visible_keys() for note in imported):
                self.filter = 'all' if imported[-1].collection == 'active' else imported[-1].collection
            self._rebuild_filters()
            self._refresh_list()
            self._sync_watches()
            self.select_note(imported[-1].key)
            self.status.emit(f'{copied} file(s) copied into Notes ({group}); the originals were not moved.'
                             if copied else 'That file is already in Notes.')
        if problems:
            self._error('Not imported:\n' + '\n'.join(problems)
                        + f'\n\nNotes accepts {", ".join(sorted(EXTENSIONS))} text files.')

    def _visible_keys(self):
        return {note.key for note in self._visible_notes()}

    def dragEnterEvent(self, event):
        if _dropped_paths(event.mimeData()):
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if _dropped_paths(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = _dropped_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self.import_files(paths)

    def add_group(self):
        name, ok = QInputDialog.getText(self, 'Add Group', 'Group name:')
        if not ok:
            return
        try:
            group = self.store.add_group(name)
            self.set_filter(f'group:{group}')
            self._sync_watches()
        except (OSError, ValueError) as error:
            self._error(error)

    def rename_selected(self):
        note = self.store.notes.get(self.current_key)
        self.title_timer.stop()
        if not note or self.title_edit.text() == note.title:
            return True
        try:
            valid_name(self.title_edit.text())
        except ValueError as error:
            self._set_state('Invalid title')
            self.status.emit(str(error))
            return False
        if not self.flush():
            return False
        try:
            moved = self.store.rename(note.key, self.title_edit.text())
            self.current_key = moved.key
            self._shown_key = moved.key
            self.loaded_revision = moved.revision
            self.loaded_note = moved
            self.title_edit.setText(moved.title)
            self._update_meta()
            self._set_state('Saved locally')
            self._rebuild_filters()
            self._refresh_list()
            self._sync_watches()
            return True
        except (OSError, ValueError) as error:
            self._set_state('Rename failed')
            self.status.emit(f'Notes rename failed: {error}')
            return False

    def change_format(self):
        note = self.store.notes.get(self.current_key)
        if self._loading or not note:
            return
        extension = self.format_select.currentData()
        if note.path.suffix.lower() == extension or (note.path.suffix.lower() == '.markdown' and extension == '.md'):
            return
        if not self.flush() or not self.rename_selected():
            self.format_select.blockSignals(True)
            self.format_select.setCurrentIndex(0 if note.kind == 'Markdown' else 1)
            self.format_select.blockSignals(False)
            return
        note = self.store.notes[self.current_key]
        try:
            moved = self.store.change_format(note.key, extension)
            self.current_key = moved.key
            self._shown_key = moved.key
            self.loaded_revision = moved.revision
            self.loaded_note = moved
            self.editor.lists_enabled = moved.kind == 'Markdown'
            self._update_meta()
            self._set_state('Saved locally')
            self._rebuild_filters()
            self._refresh_list()
            self._sync_watches()
        except (OSError, ValueError) as error:
            self.format_select.blockSignals(True)
            self.format_select.setCurrentIndex(0 if note.kind == 'Markdown' else 1)
            self.format_select.blockSignals(False)
            self._error(error)

    def change_group(self, group):
        note = self.store.notes.get(self.current_key)
        if self._loading or not note or note.collection != 'active' or group == note.group:
            return
        if not self.flush() or not self.rename_selected():
            self.group_select.setCurrentText(note.group)
            return
        note = self.store.notes[self.current_key]
        try:
            moved = self.store.move_group(note.key, group)
            self.current_key = moved.key
            self._shown_key = moved.key
            self.loaded_revision = moved.revision
            self.loaded_note = moved
            self._update_meta()
            self._rebuild_filters()
            self._refresh_list()
            self._sync_watches()
        except (OSError, ValueError) as error:
            self.group_select.setCurrentText(note.group)
            self._error(error)

    def toggle_pin(self):
        note = self.store.notes.get(self.current_key)
        if note:
            try:
                note = self.store.set_pinned(note.key, not note.pinned)
                self.pin_button.setText('★ Pinned' if note.pinned else '★ Pin')
                self._rebuild_filters()
                self._refresh_list()
            except (OSError, ValueError) as error:
                self._error(error)

    def archive_selected(self):
        note = self.store.notes.get(self.current_key)
        if not note or not self.flush() or not self.rename_selected():
            return
        note = self.store.notes[self.current_key]
        try:
            moved = self.store.restore(note.key) if note.collection != 'active' else self.store.archive(note.key)
            self.filter = 'all' if note.collection != 'active' else 'archive'
            self._rebuild_filters()
            self._clear_selection()
            self.select_note(moved.key)
            self._sync_watches()
        except (OSError, ValueError) as error:
            self._error(error)

    def trash_selected(self):
        note = self.store.notes.get(self.current_key)
        if not note or not self.flush() or not self.rename_selected():
            return
        note = self.store.notes[self.current_key]
        if note.collection == 'trash':
            answer = QMessageBox.question(self, 'Delete Permanently',
                                          f'Permanently delete {note.path.name}? This cannot be undone.',
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                          QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                self.store.delete_permanently(note.key, confirmed=True)
                self._clear_selection()
                self._rebuild_filters()
            except (OSError, ValueError) as error:
                self._error(error)
            return
        try:
            moved = self.store.trash(note.key)
            self.filter = 'trash'
            self._rebuild_filters()
            self._clear_selection()
            self.select_note(moved.key)
            self._sync_watches()
        except (OSError, ValueError) as error:
            self._error(error)

    def _reload_current(self):
        """Show the file's new disk content, keeping the reader's place."""
        key = self.current_key
        position = self.editor.textCursor().position()
        scroll = self.editor.verticalScrollBar().value()
        self.current_key = None
        self.select_note(key, focus=False)
        if self.current_key == key:
            cursor = self.editor.textCursor()
            cursor.setPosition(min(position, self.editor.document().characterCount() - 1))
            self.editor.setTextCursor(cursor)
            self._scroll(self.editor, value=scroll)

    def reload_external(self):
        if not self.current_key:
            return
        self.store.scan()
        self.dirty = False
        self.conflict = False
        if self.current_key in self.store.notes:
            self._reload_current()
        else:
            self._clear_selection()

    def keep_mine(self):
        self.flush(overwrite=True)

    def save_mine_as_new(self):
        old = self.loaded_note
        if not old:
            return
        try:
            new = self.store.create(old.title + ' (conflicted)', old.group, old.path.suffix.lower())
            saved = self.store.save(new.key, self.editor.toPlainText(), new.revision)
            self.current_key = None
            self.dirty = False
            self.select_note(saved.key)
            self._rebuild_filters()
        except (OSError, UnicodeError, ValueError) as error:
            self._error(error)

    # ----------------------------------------------------- outside the app
    def open_folder(self):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.root))):
            self._error('Windows could not open the Notes folder.')

    def _saved_note(self):
        """The selected note after pending edits and title changes are on disk."""
        note = self.store.notes.get(self.current_key)
        if not note or not self.flush() or not self.rename_selected():
            return None
        return self.store.notes[self.current_key]

    def open_vscode(self):
        note = self._saved_note()
        if not note:
            return
        exe = cli_resolver.vscode_exe()
        if not exe:
            self._error('Visual Studio Code could not be found. Configure its path in AI Manager settings.')
            return
        try:
            subprocess.Popen([exe, str(note.path)], cwd=str(note.path.parent), env=clean())
        except OSError as error:
            self._error(error)

    def open_notepad(self):
        note = self._saved_note()
        if not note:
            return
        try:
            subprocess.Popen(['notepad.exe', str(note.path)], cwd=str(note.path.parent), env=clean())
        except OSError as error:
            self._error(error)

    def reveal_note(self):
        note = self._saved_note()
        if note:
            self._reveal(note.path)

    def _reveal(self, path):
        try:
            # Windows paths cannot contain '"', so the quoted argument is exact.
            subprocess.Popen(f'explorer.exe /select,"{path}"', env=clean())
        except OSError as error:
            self._error(error)

    def copy_note(self):
        if self.current_key:
            note = self.store.notes.get(self.current_key)
            text = self.editor.toPlainText() if self.dirty or note is None else note.text
            QApplication.clipboard().setText(text)
            self.status.emit('Note source copied.')

    def copy_path(self):
        note = self._saved_note()
        if note:
            QApplication.clipboard().setText(str(note.path))
            self.status.emit('Note path copied.')

    # ----------------------------------------------------------- watching
    def _schedule_scan(self, *_):
        self._scan_timer.start(350)

    def _sync_watches(self):
        desired = {str(self.store.root), *(str(self.store.root / g) for g in self.store.groups)}
        for name in ('.archive', '.trash'):
            base = self.store.root / name
            if base.is_dir():
                desired.add(str(base))
        for note in self.store.notes.values():
            desired.add(str(note.path.parent))
        existing = set(self._watcher.directories())
        remove = list(existing - desired)
        if remove:
            self._watcher.removePaths(remove)
        add = [p for p in desired - existing if Path(p).is_dir()]
        if add:
            self._watcher.addPaths(add)
        selected = self.store.notes.get(self.current_key)
        desired_files = {str(selected.path)} if selected and selected.path.is_file() else set()
        existing_files = set(self._watcher.files())
        if existing_files - desired_files:
            self._watcher.removePaths(list(existing_files - desired_files))
        if desired_files - existing_files:
            self._watcher.addPaths(list(desired_files - existing_files))
        self._update_footer()

    def rescan(self):
        changed = self.store.scan()
        note = self.store.notes.get(self.current_key)
        if self.current_key in changed:
            if note is None:
                if self.dirty:
                    self.conflict = True
                    self.conflict_bar.show()
                    self._set_state('Conflict')
                else:
                    self._clear_selection()
            elif note.revision != self.loaded_revision:
                if self.dirty:
                    self.conflict = True
                    self.conflict_bar.show()
                    self._set_state('Conflict')
                else:
                    self._reload_current()
        if changed or self.store.groups != getattr(self, '_last_groups', None):
            self._rebuild_filters()
            self._refresh_list()
            self._sync_watches()
        self._last_groups = list(self.store.groups)
        self._update_footer()

    def _update_footer(self):
        if not hasattr(self, '_watcher'):
            return
        active = str(self.store.root) in self._watcher.directories()
        self.watcher_label.setText('● External file watcher active' if active else '● Watcher unavailable · periodic scan active')
        self.watcher_label.setProperty('active', active)
        count = int(self.conflict)
        self.conflict_label.setText(f'·  {count} conflict{"" if count == 1 else "s"} detected')
        for label in (self.watcher_label, self.conflict_label):
            label.style().unpolish(label)
            label.style().polish(label)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, 'more_button'):
            return
        if self._preview_has_images:
            self._rerender_timer.start(250)  # inline images follow the preview width
        compact = self.width() < 850
        if compact == self._compact:
            return
        self._compact = compact
        self.archive_button.setVisible(not compact)
        self.delete_button.setVisible(not compact)
        self.more_button.setVisible(compact)
        self.format_menu_button.setVisible(compact)
        for button in self.format_buttons.values():
            button.setVisible(not compact)
        for button in (self.vscode_button, self.notepad_button, self.copy_button):
            button.setVisible(not compact)
        self.group_select.setMinimumWidth(90 if compact else 120)
        self.raw_button.setText('Raw' if compact else 'Raw / Edit')
        for button, width in ((self.raw_button, 54), (self.preview_button, 70)):
            if compact:
                button.setFixedWidth(width)
            else:
                button.setMinimumWidth(0)
                button.setMaximumWidth(16777215)
        if compact:
            if self.splitter.width() > 900:
                self._normal_splitter_sizes = self.splitter.sizes()
            self.splitter.setSizes([270, max(360, self.width() - 270)])
        else:
            left = self._normal_splitter_sizes[0]
            self.splitter.setSizes([left, max(500, self.width() - left)])

    def _error(self, error):
        QMessageBox.warning(self, 'Notes', str(error))
        self.status.emit(str(error))

    def prepare_exit(self) -> bool:
        if not self.flush() or not self.rename_selected():
            QMessageBox.warning(self, 'Unsaved Note',
                                'The current note or title is unsaved. Resolve the error before exiting.')
            return False
        # In the popup layout a pane is hidden; remember the main window's split.
        state = self._docked_splitter_state if self._popup_layout else self.splitter.saveState()
        if state is not None:
            self._settings.setValue('splitter', state)
        self._settings.sync()
        return True


NOTES_STYLE = """
QWidget#NotesPage { background: #0f131d; color: #dfe7f5; font-family: 'Segoe UI'; font-size: 12px; }
QWidget#NotesPage QPushButton { background: #1c2535; color: #cbd8eb; border: 1px solid #303c51;
 border-radius: 5px; padding: 6px 10px; }
QWidget#NotesPage QPushButton:hover { background: #27354c; border-color: #4c77ac; }
QWidget#NotesPage QPushButton:disabled { color: #607087; background: #151b27; border-color: #252e3e; }
QWidget#NotesPage QPushButton[noteKind="primary"] { background: #367fed; color: white; border-color: #69a5ff; font-weight: 600; }
QWidget#NotesPage QPushButton[active="true"] { background: #283b59; color: #c4dcff; border-color: #538dec; }
QWidget#NotesPage QPushButton::menu-indicator { image: none; width: 0px; }
QWidget#NotesPage QLineEdit, QWidget#NotesPage QComboBox { background: #111722; color: #e0e8f6;
 border: 1px solid #2d394c; border-radius: 5px; padding: 6px 8px; }
QWidget#NotesPage QLineEdit:focus { border-color: #548ff1; }
QLabel#NotesHeading { font-size: 23px; font-weight: 700; color: #f4f7fc; }
QLabel#NotesPath, QLabel#NotesMono, QLabel#CardDetail { color: #899ab4; font-family: Consolas; font-size: 11px; }
QScrollArea#FilterScroller { border-top: 1px solid #252e3e; border-bottom: 1px solid #252e3e;
 background: #101722; }
QWidget#NotesLeft { background: #10151f; border-right: 1px solid #263044; }
QWidget#NotesRight { background: #11151f; }
QPushButton#NoteCard { background: #161c28; border: 1px solid #29354a; border-radius: 7px;
 text-align: left; padding: 0; }
QPushButton#NoteCard[selected="true"] { background: #1b273c; border: 1px solid #5297ff; }
QLabel#CardTitle { color: #e7eefb; font-size: 13px; font-weight: 600; }
QLabel#CardExcerpt { color: #a7b5ca; font-size: 12px; }
QLabel#NotesEmptyList, QLabel#NotesEmpty { color: #8799b4; padding: 25px; }
QWidget#NotesPage QLineEdit#NotesTitleEdit { background: transparent; border: none; font-size: 20px; font-weight: 700;
 color: #f4f7fd; padding: 2px 0; }
QWidget#NotesPage QLineEdit#NotesTitleEdit:focus { border-bottom: 1px solid #4e8df4; }
QPlainTextEdit#NotesSource { background: #11151f; border: none; color: #dce5f4; padding: 24px 30px;
 font-family: Consolas; font-size: 13px; selection-background-color: #3d75c0; }
QTextBrowser#NotesPreview { background: #11151f; border: none; padding: 20px 28px; }
QPushButton#FormatButton { background: transparent; border: none; color: #b4c1d4; font-size: 14px;
 font-weight: 700; min-width: 23px; padding: 5px; }
QPushButton#FormatButton:hover { background: #263955; color: white; }
QWidget#FindBar { background: #141b28; border-top: 1px solid #252e3e; border-bottom: 1px solid #252e3e; }
QLabel#NotesState[state="Saved locally"] { color: #45caa4; font-family: Consolas; }
QLabel#NotesState[state="Conflict"], QLabel#NotesState[state="Save failed"] { color: #ff9c8f; }
QLabel#NotesState { color: #aebdd3; font-family: Consolas; }
QLabel#NotesMono[active="true"] { color: #45caa4; }
QWidget#ConflictBar { background: #432b2d; border-top: 1px solid #9c5c5c; border-bottom: 1px solid #9c5c5c; }
"""
