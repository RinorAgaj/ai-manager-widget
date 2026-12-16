"""Reusable view pieces shared by the AI Manager pages."""
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget, QScrollArea


def section(title: str, subtitle: str = ''):
    """A titled card. Returns (frame, body_layout)."""
    frame = QFrame()
    frame.setObjectName('Section')
    outer = QVBoxLayout(frame)
    outer.setContentsMargins(16, 12, 16, 14)
    outer.setSpacing(8)
    head = QLabel(title.upper())
    head.setObjectName('SectionTitle')
    outer.addWidget(head)
    if subtitle:
        sub = QLabel(subtitle)
        sub.setObjectName('MutedText')
        sub.setWordWrap(True)
        outer.addWidget(sub)
    body = QVBoxLayout()
    body.setSpacing(8)
    outer.addLayout(body)
    return frame, body


def page_header(title: str, subtitle: str) -> QWidget:
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 6)
    lay.setSpacing(2)
    t = QLabel(title)
    t.setObjectName('PageTitle')
    s = QLabel(subtitle)
    s.setObjectName('PageSubtitle')
    s.setWordWrap(True)
    lay.addWidget(t)
    lay.addWidget(s)
    return w


def scroll_page(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(content)
    return area


def row(*widgets, stretch_last=False):
    lay = QHBoxLayout()
    lay.setSpacing(8)
    for w in widgets:
        if isinstance(w, int):
            lay.addSpacing(w)
        elif w is None:
            lay.addStretch()
        else:
            lay.addWidget(w)
    if stretch_last:
        lay.addStretch()
    return lay


def plain_label(text: str = '', object_name: str = '', wrap: bool = True) -> QLabel:
    """Label that never interprets rich text (session titles, prompts, paths)."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if object_name:
        label.setObjectName(object_name)
    return label


def set_status(label: QLabel, state: str, detail: str = ''):
    """Render the helper state using the shared palette."""
    colors = {'Idle': '#9399b2', 'Active': '#a6e3a1', 'Paused': '#f9e2af', 'Scheduled': '#89b4fa',
              'Launched': '#a6e3a1', 'Completed': '#a6e3a1', 'Cancelled': '#9399b2', 'Error': '#f38ba8'}
    label.setStyleSheet(f"color: {colors.get(state, '#cdd6f4')}; font-weight: 600;")
    label.setText(state + (f' — {detail}' if detail else ''))


class Task(QThread):
    """Run a blocking callable off the GUI thread."""
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn())
        except Exception as error:  # noqa: BLE001
            self.failed.emit(str(error))


_TASKS = set()


def run_async(parent, fn, on_done, on_fail=None):
    task = Task(fn, parent)
    _TASKS.add(task)
    task.done.connect(on_done)
    if on_fail:
        task.failed.connect(on_fail)
    task.finished.connect(lambda: (_TASKS.discard(task), task.deleteLater()))
    task.start()
    return task


def running_tasks() -> bool:
    return any(t.isRunning() for t in list(_TASKS))
