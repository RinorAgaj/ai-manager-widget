"""Quick Notes: the Notes page in a small standalone window, opened from the widget.

There is only ever ONE Notes view. The same NotesPage instance moves between
the main window's Notes tab and this window, so the editor text, undo history,
autosave timer and file watcher are never duplicated and two views can never
disagree about a note.

Owner rules (2026-10-15):
  * The widget's notes button opens this window while AI Manager is closed to the
    tray (or minimised). If AI Manager is open, its Notes page is shown instead.
  * Opening AI Manager closes this window (saving first) and remembers that it
    was open; closing AI Manager to the tray (or minimising it) brings it back.
  * Closing this window yourself (X or Esc) saves and forgets it.
"""
from core.app_paths import isolated_settings
from PyQt6.QtCore import Qt, QTimer, QSettings, pyqtSignal
from PyQt6.QtGui import QCursor, QGuiApplication
from PyQt6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout,
                             QWidget)

from ui.styles import DARK_STYLESHEET

DEFAULT_SIZE = (620, 720)
MINIMUM_SIZE = (440, 360)
STATUS_MS = 8000

QUICK_STYLE = """
QWidget#QuickNotes { background: #0f131d; }
QWidget#QuickBar { background: #101722; border-bottom: 1px solid #252e3e; }
QWidget#QuickBar QPushButton { background: #1c2535; color: #cbd8eb; border: 1px solid #303c51;
 border-radius: 5px; padding: 5px 10px; font-size: 12px; }
QWidget#QuickBar QPushButton:hover { background: #27354c; border-color: #4c77ac; }
QWidget#QuickBar QPushButton:checked { background: #283b59; color: #c4dcff; border-color: #538dec; }
QWidget#QuickBar QPushButton[noteKind="primary"] { background: #367fed; color: white; border-color: #69a5ff;
 font-weight: 600; }
QLabel#QuickStatus { background: #141b28; color: #aebdd3; border-top: 1px solid #252e3e; padding: 5px 12px;
 font-family: Consolas; font-size: 11px; }
"""


class QuickNotesWindow(QWidget):
    """Standalone window that borrows the NotesPage while it is shown."""

    open_full_requested = pyqtSignal()

    def __init__(self, notes, home_layout):
        # Parent-less top-level window: own taskbar button and Alt+Tab entry,
        # and it stays usable while the main window is hidden in the tray.
        super().__init__(None, Qt.WindowType.Window)
        self.notes = notes
        self._home = home_layout   # where the page lives whenever this window is closed
        self.suspended = False     # closed because AI Manager opened; reopens when it closes
        self._settings = isolated_settings(QSettings, 'AIManagerPublic', 'QuickNotes')
        self.setObjectName('QuickNotes')
        self.setWindowTitle('Notes — AI Manager + Widget')
        self.setWindowIcon(QApplication.windowIcon())
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setStyleSheet(DARK_STYLESHEET + QUICK_STYLE)
        self.setMinimumSize(*MINIMUM_SIZE)
        self._placed = False       # geometry is restored (or defaulted) on first open
        self._build()
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self.status_label.hide)

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QWidget()
        bar.setObjectName('QuickBar')
        row = QHBoxLayout(bar)
        row.setContentsMargins(10, 7, 10, 7)
        row.setSpacing(6)
        self.list_button = QPushButton('☰  All notes')
        self.list_button.setCheckable(True)
        self.list_button.setToolTip('Show the note list to search or switch notes (Ctrl+K)')
        self.list_button.clicked.connect(lambda checked: self.notes.set_list_visible(checked))
        self.new_button = QPushButton('+  New')
        self.new_button.setProperty('noteKind', 'primary')
        self.new_button.setToolTip('New note (Ctrl+N)')
        self.new_button.clicked.connect(lambda: self.notes.new_note())
        row.addWidget(self.list_button)
        row.addWidget(self.new_button)
        row.addStretch(1)
        self.on_top_button = QPushButton('Always on top')
        self.on_top_button.setCheckable(True)
        self.on_top_button.setToolTip('Keep this Notes window above other windows')
        self.on_top_button.setChecked(self._settings.value('on_top', False, type=bool))
        self.on_top_button.toggled.connect(self._set_on_top)
        self.full_button = QPushButton('Open in AI Manager')
        self.full_button.setToolTip('Continue in the full Notes page (this window closes, and comes back '
                                    'when AI Manager goes back to the tray)')
        self.full_button.clicked.connect(lambda: self.open_full_requested.emit())
        row.addWidget(self.on_top_button)
        row.addWidget(self.full_button)
        for button in (self.list_button, self.new_button, self.on_top_button, self.full_button):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)   # typing stays in the note
        root.addWidget(bar)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        root.addLayout(self.body, 1)
        self.status_label = QLabel()
        self.status_label.setObjectName('QuickStatus')
        self.status_label.hide()
        root.addWidget(self.status_label)
        if self.on_top_button.isChecked():
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)

    # ------------------------------------------------------------ lifecycle
    def open(self):
        """Show the window with the Notes page in it (or bring it forward)."""
        self.suspended = False
        if not self.isVisible():
            if not self._placed:
                self._restore_geometry()
                self._placed = True
            self._borrow()
            self.show()
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self.notes.focus_content)

    def close_by_user(self) -> bool:
        """X or Esc: save, close, and stay closed. Refuses while the note cannot be saved."""
        if not self.isVisible():
            return True
        if not (self.notes.flush() and self.notes.rename_selected()):
            QMessageBox.warning(self, 'Unsaved Note', 'The current note could not be saved. Resolve the save '
                                'error or conflict shown in the note first.')
            return False
        self.suspended = False
        self._close_and_return()
        return True

    def suspend(self):
        """AI Manager opened: hand the page back to it and remember to return.

        Saving is attempted first; if it cannot complete (a conflict), nothing
        is lost: the unsaved text travels with the page and the main window
        shows the same conflict bar."""
        if not self.isVisible():
            return
        self.notes.flush()
        self.suspended = True
        self._close_and_return()

    def resume(self):
        """AI Manager went back to the tray: reopen if it was open before."""
        if self.suspended:
            self.open()

    def shutdown(self):
        """App exit: remember the geometry; never reopen."""
        self.suspended = False
        if self.isVisible():
            self._close_and_return()

    def _borrow(self):
        self.notes.set_popup_layout(True)
        self.body.addWidget(self.notes)   # reparents it out of the main window
        self.notes.show()
        self.notes.status.connect(self.show_status)
        self.notes.list_toggled.connect(self.list_button.setChecked)
        self.list_button.setChecked(self.notes.list_visible())

    def _close_and_return(self):
        self._settings.setValue('geometry', self.saveGeometry())
        self.hide()
        if self.isAncestorOf(self.notes):
            self.notes.status.disconnect(self.show_status)
            self.notes.list_toggled.disconnect(self.list_button.setChecked)
            self.notes.set_popup_layout(False)
            self._home.addWidget(self.notes)
            self.notes.show()
        self.status_label.hide()

    # --------------------------------------------------------------- events
    def closeEvent(self, event):  # noqa: N802
        event.ignore()
        self.close_by_user()

    def keyPressEvent(self, event):  # noqa: N802
        # Reached only when nothing inside used the key: the find bar and open
        # menus or drop-downs handle their own Esc first.
        if event.key() == Qt.Key.Key_Escape and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            event.accept()
            self.close_by_user()
            return
        super().keyPressEvent(event)

    # ---------------------------------------------------------------- misc
    def show_status(self, message):
        self.status_label.setText(message)
        self.status_label.setToolTip(message)
        self.status_label.show()
        self._status_timer.start(STATUS_MS)

    def _set_on_top(self, on):
        self._settings.setValue('on_top', bool(on))
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))   # hides a visible window
        if visible:
            self.show()

    def _restore_geometry(self):
        """Last size/position; the first time, centred on the screen that was clicked."""
        geometry = self._settings.value('geometry')
        if geometry is not None and self.restoreGeometry(geometry):
            return
        self.resize(*DEFAULT_SIZE)
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.center().x() - DEFAULT_SIZE[0] // 2, area.center().y() - DEFAULT_SIZE[1] // 2)
