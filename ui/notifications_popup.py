"""The widget's notifications box: a small popup next to the bell.

Newest first. Each entry can open its session in Session Queue, and a
"stopped at the usage limit" entry offers Continue at reset (2+ minutes after
the reset). Opening the popup marks everything read, which clears the red dot.
Clicking anywhere else closes it (Qt popup window).
"""
import time

from PyQt6.QtCore import Qt, QRect, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from ui.styles import DARK_STYLESHEET

KIND_COLORS = {'reply': '#a6e3a1', 'limit': '#f38ba8', 'sent': '#89b4fa', 'failed': '#f38ba8', 'review': '#f9e2af',
               'primer': '#94e2d5', 'info': '#9399b2'}
WIDTH, MAX_HEIGHT, SHOWN = 400, 480, 60

POPUP_STYLE = """
QFrame#NotifyPopup { background: #181825; border: 1px solid #45475a; border-radius: 10px; }
QFrame#NotifyItem { background: #1e1e2e; border: 1px solid #313244; border-radius: 8px; }
QFrame#NotifyItem[unread="true"] { border-color: #585b70; background: #232336; }
QFrame#NotifyPopup QLabel { background: transparent; border: none; }
QLabel#NotifyTitle { color: #cdd6f4; font-weight: 700; font-size: 12px; }
QLabel#NotifyBody { color: #bac2de; font-size: 11px; }
QLabel#NotifyTime { color: #7f849c; font-size: 10px; }
QLabel#NotifyHead { color: #cdd6f4; font-weight: 800; font-size: 13px; }
QFrame#NotifyPopup QPushButton { padding: 2px 8px; font-size: 11px; }
QPushButton#NotifyLink { background: transparent; border: none; color: #89b4fa; padding: 0 4px; }
QPushButton#NotifyLink:hover { color: #b4befe; text-decoration: underline; }
"""


def _ago(at: float) -> str:
    seconds = max(0, int(time.time() - at))
    if seconds < 60:
        return 'just now'
    if seconds < 3600:
        return f'{seconds // 60} min ago'
    if seconds < 86400:
        return time.strftime('%H:%M', time.localtime(at))
    return time.strftime('%a %d %b %H:%M', time.localtime(at))


class NotificationsPopup(QFrame):
    open_session = pyqtSignal(dict)                 # session payload
    continue_session = pyqtSignal(dict, dict)       # session payload, limit

    def __init__(self, center, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.center = center
        self.setObjectName('NotifyPopup')
        self.setStyleSheet(DARK_STYLESHEET + POPUP_STYLE)
        self.setFixedWidth(WIDTH)
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        head = QHBoxLayout()
        title = QLabel('Notifications')
        title.setObjectName('NotifyHead')
        head.addWidget(title)
        head.addStretch()
        self.clear_button = QPushButton('Clear all')
        self.clear_button.clicked.connect(self._clear)
        head.addWidget(self.clear_button)
        root.addLayout(head)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet('QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }')
        root.addWidget(self.scroll, 1)
        self.rebuild()

    # ---------------------------------------------------------------- items
    def rebuild(self):
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        items = self.center.items[:SHOWN]
        if not items:
            empty = QLabel('Nothing new. Replies to your scheduled messages, sessions that stop at a usage limit '
                           'and anything that needs your attention show up here.')
            empty.setObjectName('NotifyBody')
            empty.setWordWrap(True)
            lay.addWidget(empty)
        for item in items:
            lay.addWidget(self._entry(item))
        lay.addStretch()
        self.scroll.setWidget(holder)
        self.clear_button.setEnabled(bool(items))
        holder.adjustSize()
        self.setFixedHeight(min(MAX_HEIGHT, 58 + max(60, holder.sizeHint().height())))

    def _entry(self, item):
        frame = QFrame()
        frame.setObjectName('NotifyItem')
        frame.setProperty('unread', not item.get('read'))
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(3)
        top = QHBoxLayout()
        dot = QLabel('●')
        dot.setStyleSheet(f"color: {KIND_COLORS.get(item.get('kind'), '#9399b2')}; font-size: 11px;")
        top.addWidget(dot)
        title = QLabel(item.get('title') or '')
        title.setObjectName('NotifyTitle')
        title.setToolTip(item.get('title') or '')
        metrics = title.fontMetrics()
        title.setText(metrics.elidedText(item.get('title') or '', Qt.TextElideMode.ElideRight, WIDTH - 150))
        top.addWidget(title, 1)
        when = QLabel(_ago(item.get('at') or time.time()))
        when.setObjectName('NotifyTime')
        top.addWidget(when)
        close = QPushButton('✕')
        close.setObjectName('NotifyLink')
        close.setToolTip('Remove')
        close.clicked.connect(lambda _c=False, i=item['id']: (self.center.remove(i), self.rebuild()))
        top.addWidget(close)
        lay.addLayout(top)
        body_text = ' '.join(str(item.get('body') or '').split())
        if body_text:
            body = QLabel(body_text if len(body_text) < 320 else body_text[:317] + '…')
            body.setObjectName('NotifyBody')
            body.setWordWrap(True)
            body.setTextFormat(Qt.TextFormat.PlainText)
            body.setMaximumHeight(body.fontMetrics().lineSpacing() * 3 + 4)
            body.setToolTip(str(item.get('body') or '')[:1500])
            lay.addWidget(body)
        actions = QHBoxLayout()
        actions.addStretch()
        session = item.get('session')
        if item.get('kind') == 'limit' and session and item.get('limit'):
            cont = QPushButton('Continue at reset')
            cont.setObjectName('PrimaryButton')
            cont.clicked.connect(lambda _c=False, s=session, lim=item['limit']: self._emit_later(
                self.continue_session, s, lim))
            actions.addWidget(cont)
        if session:
            open_button = QPushButton('Open session')
            open_button.clicked.connect(lambda _c=False, s=session: self._emit_later(self.open_session, s))
            actions.addWidget(open_button)
        if actions.count() > 1:
            lay.addLayout(actions)
        return frame

    def _emit_later(self, signal, *args):
        self.hide()
        signal.emit(*args)

    def _clear(self):
        self.center.clear()
        self.rebuild()

    # ------------------------------------------------------------ placement
    def show_near(self, anchor: QRect):
        """Above the anchor (the widget) when there is room, else below; on its screen."""
        self.rebuild()
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        x = min(max(area.left() + 4, anchor.right() - self.width()), area.right() - self.width() - 4)
        y = anchor.top() - self.height() - 6
        if y < area.top() + 4:
            y = min(anchor.bottom() + 6, area.bottom() - self.height() - 4)
        self.move(x, y)
        self.center.mark_all_read()      # seen: the red dot goes away (new entries stay highlighted in the box)
        self.show()
        self.raise_()
        self.activateWindow()
