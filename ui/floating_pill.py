"""Account widget and desktop automation strip."""
from typing import Dict, Optional

from core.app_paths import isolated_settings
from PyQt6.QtCore import Qt, QTimer, QPoint, QSettings, pyqtSignal, QSize
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QMenu, QFrame, QProgressBar, QPushButton
)
from PyQt6.QtGui import QPainter, QColor, QPen, QBrush, QCursor, QGuiApplication

from core.config import (profile_display_name, account_color, provider_of, CLAUDE_COLOR,
                         CODEX_PROVIDER_COLOR, PROVIDER_CLAUDE)
from ui.styles import get_progress_bar_style

try:
    from ui import windows_desktop_host as _desk
except Exception:  # pragma: no cover - import safety on non-Windows dev
    _desk = None  # type: ignore

from core.config import ACTIVE_ACCOUNTS, load_settings


def grid_order():
    visible = load_settings().get('widget_rows')
    rows = [k for k in ACTIVE_ACCOUNTS if visible is None or k in visible]
    return tuple(tuple(rows[i:i+2]) for i in range(0, len(rows), 2))


MODE_DESKTOP = "desktop"
MODE_TOPMOST = "topmost"

# "QuickNote" and "Send" from the Windows icon fonts (Segoe Fluent Icons on
# Windows 11, Segoe MDL2 Assets on Windows 10): vector glyphs, crisp at any scaling.
NOTES_GLYPH = chr(0xE70B)
QUEUE_GLYPH = chr(0xE724)
BELL_GLYPH = chr(0xEA8F)

_BG_COLOR = QColor(24, 24, 37, 230)
_BORDER_COLOR = QColor(69, 71, 90, 220)
_RADIUS = 14

_NEUTRAL_BAR_STYLE = """
QProgressBar {
    background-color: #313244;
    border: none;
    border-radius: 3px;
    height: 6px;
    text-align: center;
    qproperty-textVisible: 0;
}
QProgressBar::chunk {
    background-color: #6c7086;
    border-radius: 3px;
}
"""


def _style(widget, css: str) -> None:
    """setStyleSheet only when it changes (each call re-polishes the widget)."""
    if widget.styleSheet() != css:
        widget.setStyleSheet(css)


def _expired(data: object, which: str) -> bool:
    try:
        return bool(data.window_expired(which))
    except Exception:
        return False


def _short(seconds: float) -> str:
    """Compact minute-granularity countdown for the strip (never seconds)."""
    sec = max(0, int(seconds))
    if sec < 3600:
        return f"{max(1, -(-sec // 60))}m" if sec else "now"
    if sec < 86400:
        return f"{sec // 3600}h {(sec % 3600) // 60:02d}m"
    return f"{sec // 86400}d {(sec % 86400) // 3600}h"


class KeepSwitch(QWidget):
    """Compact on/off switch for Keep Active (Unlimited).

    It never starts or stops anything itself: a click emits `toggled_by_user`
    and the shared AutomationService drives the AHK helper, then pushes the
    real state back through set_state(). So the widget and the main window
    always show the same helper state.
    """

    toggled_by_user = pyqtSignal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._on = False
        self._paused = False
        self.setFixedSize(30, 16)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setToolTip("Keep Active (Unlimited) — click to turn on/off")

    def is_on(self) -> bool:
        return self._on

    def set_state(self, on: bool, paused: bool = False) -> None:
        if (on, paused) != (self._on, self._paused):
            self._on, self._paused = bool(on), bool(paused)
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()          # never starts a widget drag

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.toggled_by_user.emit(not self._on)
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        event.accept()          # a fast double click must not open the manager

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        track = QColor("#a6e3a1" if self._on and not self._paused else ("#f9e2af" if self._on else "#45475a"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        r = self.rect().adjusted(1, 1, -1, -1)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        knob = r.height() - 4
        x = r.right() - knob - 2 if self._on else r.left() + 2
        p.setBrush(QColor("#11111b") if self._on else QColor("#cdd6f4"))
        p.drawEllipse(x, r.top() + 2, knob, knob)
        p.end()


class BellButton(QPushButton):
    """Notifications box: the bell glyph, plus a red dot while anything is unread."""

    def __init__(self, parent=None) -> None:
        super().__init__(BELL_GLYPH, parent)
        self._unread = 0

    def set_unread(self, count: int) -> None:
        if count != self._unread:
            self._unread = count
            self.update()

    def unread(self) -> int:
        return self._unread

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._unread:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(QPen(QColor('#181825'), 1.2))
            p.setBrush(QColor('#f38ba8'))
            size = 7
            p.drawEllipse(self.width() - size - 1, 1, size, size)
            p.end()


class _ProfileCell(QWidget):
    """One 2x2 cell.

    Name row:    colored name (left) + banked B1 (right, bold, only if > 0).
    5h row:      '5h XX%' (left) + reset countdown h+m (right).
    Weekly row:  'Weekly XX%' (left, bold) + reset countdown d+h (right).
    Bars show QUOTA REMAINING (100% = full). Countdowns are right-aligned
    to use the empty right half of each row.
    """

    def __init__(self, pkey: str, parent=None) -> None:
        super().__init__(parent)
        self._pkey = pkey
        self._color = account_color(pkey)
        self._provider = provider_of(pkey)
        self._border = QColor(CLAUDE_COLOR if self._provider == PROVIDER_CLAUDE else CODEX_PROVIDER_COLOR)
        if self._provider != PROVIDER_CLAUDE:
            self._border.setAlpha(175)
        self.setMinimumWidth(132)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(1)

        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(4)
        self.name_label = QLabel(profile_display_name(pkey), self)
        self.name_label.setToolTip(profile_display_name(pkey))
        self.name_label.setMinimumWidth(0)
        self.name_label.setMaximumWidth(140)
        self.name_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.name_label.setStyleSheet(
            f"background: transparent; border: none; color: {self._color}; "
            "font-family: 'Segoe UI'; font-size: 9pt; font-weight: 700;"
        )
        name_row.addWidget(self.name_label, 1)
        self.provider_label = QLabel((self._provider or "").upper(), self)
        self.provider_label.setStyleSheet(
            f"background: transparent; border: none; color: {self._border.name()}; "
            "font-family: 'Segoe UI'; font-size: 6.5pt; font-weight: 700; letter-spacing: 0.5px;")
        name_row.addWidget(self.provider_label, 0)
        # "Claude" is both the account name and the provider; the tag would
        # only repeat it. Codex cells keep their CODEX tag.
        self.provider_label.setVisible(self._provider != PROVIDER_CLAUDE)
        self.state_label = QLabel('', self)
        self.state_label.setStyleSheet('color: #f9e2af; font-size: 8pt; border: none;')
        name_row.addWidget(self.state_label)
        self.bank_label = QLabel("", self)
        self.bank_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.bank_label.setStyleSheet(
            "background: transparent; border: none; color: #a6adc8; "
            "font-family: 'Segoe UI'; font-size: 8pt; font-weight: 700;"
        )
        self.bank_label.setVisible(False)
        name_row.addWidget(self.bank_label, 0)
        lay.addLayout(name_row)

        five_row = QHBoxLayout()
        five_row.setContentsMargins(0, 0, 0, 0)
        five_row.setSpacing(4)
        self.five_label = QLabel("5h --%", self)
        self.five_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.five_label.setStyleSheet(
            "background: transparent; border: none; color: #cdd6f4; "
            "font-family: 'Segoe UI'; font-size: 8pt;"
        )
        five_row.addWidget(self.five_label, 1)
        self.five_cd_label = QLabel("N/A", self)
        self.five_cd_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.five_cd_label.setStyleSheet(
            "background: transparent; border: none; color: #a6adc8; "
            "font-family: 'Segoe UI'; font-size: 8pt;"
        )
        five_row.addWidget(self.five_cd_label, 0)
        lay.addLayout(five_row)

        self.five_bar = QProgressBar(self)
        self.five_bar.setRange(0, 100)
        self.five_bar.setValue(100)
        self.five_bar.setTextVisible(False)
        self.five_bar.setFixedHeight(6)
        self.five_bar.setStyleSheet(get_progress_bar_style(100))
        lay.addWidget(self.five_bar)

        week_row = QHBoxLayout()
        week_row.setContentsMargins(0, 0, 0, 0)
        week_row.setSpacing(4)
        self.week_label = QLabel("Weekly --", self)
        self.week_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.week_label.setStyleSheet(
            "background: transparent; border: none; color: #cdd6f4; "
            "font-family: 'Segoe UI'; font-size: 8pt; font-weight: 700;"
        )
        week_row.addWidget(self.week_label, 1)
        self.week_cd_label = QLabel("N/A", self)
        self.week_cd_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.week_cd_label.setStyleSheet(
            "background: transparent; border: none; color: #a6adc8; "
            "font-family: 'Segoe UI'; font-size: 8pt;"
        )
        week_row.addWidget(self.week_cd_label, 0)
        lay.addLayout(week_row)

        self.week_bar = QProgressBar(self)
        self.week_bar.setRange(0, 100)
        self.week_bar.setValue(100)
        self.week_bar.setTextVisible(False)
        self.week_bar.setFixedHeight(6)
        self.week_bar.setStyleSheet(get_progress_bar_style(100))
        lay.addWidget(self.week_bar)

        # All mouse interaction belongs to the pill (drag / menus).
        for child in (self.name_label, self.provider_label, self.state_label, self.bank_label, self.five_label,
                      self.five_cd_label, self.five_bar, self.week_label,
                      self.week_cd_label, self.week_bar):
            try:
                child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            except Exception:
                pass

    def render(self, data: object) -> None:
        if data is None:
            self.state_label.setText('—' if self._provider in ('claude','codex') else 'No usage data')
            self.five_label.setText("5h --%")
            self.five_cd_label.setText("N/A")
            self.five_bar.setValue(100)
            _style(self.five_bar, _NEUTRAL_BAR_STYLE)
            self.week_label.setText("Weekly --")
            self.week_cd_label.setText("N/A")
            self.week_bar.setValue(100)
            _style(self.week_bar, _NEUTRAL_BAR_STYLE)
            self.bank_label.setVisible(False)
            self.setToolTip(f"{profile_display_name(self._pkey)}: waiting for sync")
            return
        try:
            rem5 = int(round(float(data.five_hour_remaining_percent)))
        except Exception:
            rem5 = 100
        rem5 = max(0, min(100, rem5))
        p_label = data.primary_label() if hasattr(data, "primary_label") else "5h"
        w_label = data.secondary_label() if hasattr(data, "secondary_label") else "Weekly"
        self.five_label.setText(f"{p_label} {rem5}%")
        try:
            self.five_cd_label.setText(data.format_five_hour_hm())
        except Exception:
            self.five_cd_label.setText("N/A")
        self.five_bar.setValue(rem5)
        _style(self.five_bar, get_progress_bar_style(rem5))
        if not data.primary_available():
            self.five_label.setText(f'{p_label} N/A')
            self.five_bar.setValue(0)
            _style(self.five_bar, _NEUTRAL_BAR_STYLE)
        elif _expired(data, 'primary'):
            # The observed window has reset; the old percentage no longer
            # applies and a reset is not proof of a full allowance.
            self.five_label.setText(f'{p_label} reset')
            self.five_cd_label.setText('refresh pending')
            self.five_bar.setValue(0)
            _style(self.five_bar, _NEUTRAL_BAR_STYLE)
        try:
            has_week = bool(getattr(data, "has_secondary_window", False))
        except Exception:
            has_week = False
        if has_week and data.primary_available():
            try:
                remw = int(round(float(data.weekly_remaining_percent)))
            except Exception:
                remw = 100
            remw = max(0, min(100, remw))
            self.week_label.setText(f"{w_label} {remw}%")
            try:
                self.week_cd_label.setText(data.format_weekly_dh())
            except Exception:
                self.week_cd_label.setText("N/A")
            self.week_bar.setValue(remw)
            _style(self.week_bar, get_progress_bar_style(remw))
            if _expired(data, 'secondary'):
                self.week_label.setText(f"{w_label} reset")
                self.week_cd_label.setText("refresh pending")
                self.week_bar.setValue(0)
                _style(self.week_bar, _NEUTRAL_BAR_STYLE)
        else:
            self.week_label.setText(f"{w_label} N/A")
            self.week_cd_label.setText("N/A")
            self.week_bar.setValue(100)
            _style(self.week_bar, _NEUTRAL_BAR_STYLE)
        try:
            banked = int(getattr(data, "banked_resets", 0) or 0)
        except Exception:
            banked = 0
        if banked > 0:
            self.bank_label.setText(f"B{banked}")
            self.bank_label.setToolTip(
                f"{banked} banked reset{'s' if banked != 1 else ''} available")
            self.bank_label.setVisible(True)
        else:
            self.bank_label.setText("")
            self.bank_label.setVisible(False)
        stale = bool(getattr(data, "is_stale", False))
        online = bool(getattr(data, "is_online", False))
        freshness = data.freshness_text()
        claude = getattr(data, "source", "") == "claude-statusline"
        if claude:
            self.state_label.setText('' if online else ('Last seen' if stale else 'Unknown'))
        else:
            self.state_label.setText('Stale' if freshness.startswith('Stale') else ('Offline' if not online else ''))
        if getattr(data, "ordinary_usage_allowed", None) is False:
            self.state_label.setText('Limit')
        extra = ""
        if getattr(data, "context_used_percent", None) is not None:
            extra = f"\nLast observed session context: {data.context_used_percent:.0f}% (session-scoped, not allowance)"
        self.setToolTip(f'{profile_display_name(self._pkey)} — {freshness}\n{data.status_message}{extra}')

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(self._border, 1.4 if self._provider == PROVIDER_CLAUDE else 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 8, 8)
        painter.end()


class FloatingQuotaPill(QWidget):
    """Fixed-size desktop-resident (default) 2x2 quota widget. Parent-less so
    tray-minimize never hides it."""

    visibility_changed = pyqtSignal(bool)
    lock_changed = pyqtSignal(bool)
    open_manager_requested = pyqtSignal()
    open_notes_requested = pyqtSignal()
    sync_requested = pyqtSignal()
    mode_changed = pyqtSignal(str)
    keep_toggle_requested = pyqtSignal(bool)
    open_project_requested = pyqtSignal()
    open_project_terminal_requested = pyqtSignal()
    quick_notes_requested = pyqtSignal()
    session_queue_requested = pyqtSignal()
    prime_all_requested = pyqtSignal()
    notifications_requested = pyqtSignal()

    def __init__(self) -> None:
        # Parent MUST be None: a child of MainWindow would hide when the
        # main window hides to tray. Parent-less keeps pill alive in tray mode.
        super().__init__(None)
        self.setWindowTitle("AI Manager + Widget")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        # Pill visibility must never quit the app (tray owns lifetime).
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMouseTracking(True)

        self._settings = isolated_settings(QSettings, "AIManagerPublic", "Widget")
        self._quota: Dict[str, object] = {}
        self._locked: bool = False
        self._drag_offset: Optional[QPoint] = None
        self._press_global: Optional[QPoint] = None
        self._moved_far: bool = False
        self._initial_visible: bool = True
        self._display_mode: str = MODE_DESKTOP
        self._last_sync_text: str = "Last sync: --"
        self._auto_text: str = "Auto: Every 300s (5 min)"

        self._init_ui()
        self._restore_settings()
        self._apply_window_flags(first=True)
        self._refresh_all()
        self._update_cursor()

        # NOTE: no 1-second data timer. Countdowns display hours/minutes
        # (5h) and days/hours (weekly), so a 30-second LOCAL re-render is
        # plenty. No disk reads, no API calls — render cached data only.
        # Reset-second countdowns live in the main app, which keeps its own
        # local 1-second timer.
        self._refresh30 = QTimer(self)
        self._refresh30.timeout.connect(self._on_local_refresh)
        self._refresh30.start(30000)
        # Lightweight desktop-attach health check (Win32 handle only, no I/O,
        # never moves the widget).
        self._health = QTimer(self)
        self._health.timeout.connect(self._on_health_check)
        self._health.start(5000)

    def _on_local_refresh(self) -> None:
        """30s tick: re-render cached quota + strip (countdown text only). Zero I/O."""
        try:
            self._refresh_all()
            self._render_strip()
        except Exception:
            pass

    # ------------------------------------------------------------------ UI
    def _init_ui(self) -> None:
        self.setMinimumWidth(320)
        self.setMaximumWidth(420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        self._cells: Dict[str, _ProfileCell] = {}
        rows = grid_order()
        if not rows:
            title = QLabel("AI Manager + Widget · Double-click to open")
            title.setStyleSheet('color:#cdd6f4; font-weight:600;')
            layout.addWidget(title)
        for row_idx, keys in enumerate(rows):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            for key in keys:
                cell = _ProfileCell(key, self)
                self._cells[key] = cell
                row.addWidget(cell, 1)
                if key != keys[-1]:
                    vsep = QFrame(self)
                    vsep.setFrameShape(QFrame.Shape.VLine)
                    vsep.setStyleSheet("color: #313244; background: #313244; border: none;")
                    vsep.setFixedWidth(1)
                    vsep.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                    row.addWidget(vsep)
            layout.addLayout(row)
            if row_idx < len(rows) - 1:
                hsep = QFrame(self)
                hsep.setFrameShape(QFrame.Shape.HLine)
                hsep.setStyleSheet("background: #313244; border: none; max-height: 1px;")
                hsep.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                layout.addWidget(hsep)

        # Automation strip: fixed height, one line; details in the tooltip.
        strip = QHBoxLayout()
        strip.setContentsMargins(2, 0, 2, 0)
        strip.setSpacing(6)
        self.keep_switch = KeepSwitch(self)
        self.keep_switch.toggled_by_user.connect(self.keep_toggle_requested.emit)
        strip.addWidget(self.keep_switch, 0, Qt.AlignmentFlag.AlignVCenter)
        self.strip_label = QLabel("", self)
        self.strip_label.setFixedHeight(18)
        self.strip_label.setStyleSheet(
            "background: transparent; border: none; color: #a6adc8; "
            "font-family: 'Segoe UI'; font-size: 7.5pt;")
        self.strip_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        strip.addWidget(self.strip_label, 1)
        # Buttons sit in a tight group so the status text keeps its room
        # (e.g. "Keep paused · Msg 23h 59m" still fits next to all five).
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(3)
        def button_style(font: str) -> str:
            return ("QPushButton { background: #313244; border: 1px solid #45475a; border-radius: 4px; "
                    f"color: #cdd6f4; {font} padding: 0 4px; }}"
                    "QPushButton:hover { background: #45475a; }")
        text_style = button_style("font-family: 'Segoe UI'; font-size: 7.5pt;")
        self.open_tx_button = self._strip_button(buttons, text_style, "VS", "Open Project in VS Code",
                                                 self.open_project_requested)
        self.open_term_button = self._strip_button(buttons, text_style, "T", "Open Project in Terminal",
                                                   self.open_project_terminal_requested)
        icon_style = button_style("font-family: 'Segoe Fluent Icons', 'Segoe MDL2 Assets'; font-size: 8pt;")
        self.notes_button = self._strip_button(
            buttons, icon_style,
            NOTES_GLYPH, "Quick Notes — a small Notes window\n(shows AI Manager's Notes page if AI Manager is open)",
            self.quick_notes_requested)
        self.queue_button = self._strip_button(
            buttons, icon_style, QUEUE_GLYPH,
            "Session Queue — schedule a message to an open or recent\nClaude / Codex session",
            self.session_queue_requested)
        self.bell_button = BellButton(self)
        self.bell_button.setFixedHeight(18)
        self.bell_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.bell_button.setStyleSheet(icon_style)
        self.bell_button.setToolTip("Notifications")
        self.bell_button.clicked.connect(lambda: self.notifications_requested.emit())
        buttons.addWidget(self.bell_button)
        settings = load_settings()
        if settings['paths'].get('vscode_exe'):
            self.open_tx_button.setText('Edit')
            self.open_tx_button.setToolTip('Open project in selected editor')
        actions = settings['quick_actions']
        for action, button in zip(('editor','terminal','notes','queue','bell'), (self.open_tx_button,
                self.open_term_button, self.notes_button, self.queue_button, self.bell_button)):
            button.setVisible(action in actions)
        strip.addLayout(buttons)
        layout.addLayout(strip)
        self._summary: dict = {}
        self._summary_at = 0.0
        self._render_strip()

        self.setLayout(layout)

    def set_unread(self, count: int) -> None:
        """Red dot on the bell; pushed by MainWindow from the NotificationCenter."""
        self.bell_button.set_unread(count)
        self.bell_button.setToolTip(f"Notifications — {count} new" if count else "Notifications")

    def _strip_button(self, layout, style: str, text: str, tip: str, signal) -> QPushButton:
        button = QPushButton(text, self)
        button.setFixedHeight(18)
        if len(text) <= 2:
            button.setMinimumWidth(22)       # VS / T / icons: compact square-ish boxes
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setToolTip(tip)
        button.setStyleSheet(style)
        button.clicked.connect(lambda: signal.emit())
        layout.addWidget(button)
        return button

    # ------------------------------------------------------------- painting
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QBrush(_BG_COLOR))
        painter.setPen(QPen(_BORDER_COLOR, 1))
        painter.drawRoundedRect(rect, _RADIUS, _RADIUS)
        painter.end()

    def sizeHint(self) -> QSize:
        return QSize(340, 66 if not self._cells else 40 + 96 * ((len(self._cells)+1)//2))

    # --------------------------------------------------------------- events
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._moved_far = False
            if not self._locked:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None and not self._locked and self._drag_offset is not None:
            if (event.globalPosition().toPoint() - self._press_global).manhattanLength() > 5:
                self._moved_far = True
            new_top = event.globalPosition().toPoint() - self._drag_offset
            self.move(self._clamp_to_screens(new_top, self.size()))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            was_drag = self._moved_far
            self._drag_offset = None
            self._press_global = None
            self._moved_far = False
            if was_drag:
                # Drag release: this position is final. Persist it; nothing
                # else in this widget may move or restore geometry afterwards.
                self.save_settings()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_manager_requested.emit()
            super().mouseDoubleClickEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._settings.setValue("visible", True)
        self.visibility_changed.emit(True)
        if self._display_mode == MODE_DESKTOP:
            # Defer so the native hwnd exists before Win32 parenting.
            QTimer.singleShot(120, self._attach_desktop_deferred)

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._settings.setValue("visible", False)
        self.visibility_changed.emit(False)

    def closeEvent(self, event) -> None:  # noqa: N802
        # Never let the pill close quit the app; tray Exit uses close_pill().
        try:
            self.save_settings()
        except Exception:
            pass
        super().closeEvent(event)

    def _show_context_menu(self, global_pos) -> None:
        menu = QMenu(self)
        open_action = menu.addAction("Open AI Manager + Widget")
        open_action.triggered.connect(lambda: self.open_manager_requested.emit())
        queue_action = menu.addAction("Session Queue…")
        queue_action.triggered.connect(lambda: self.session_queue_requested.emit())
        notes_action = menu.addAction("Open Notes")
        notes_action.triggered.connect(lambda: self.open_notes_requested.emit())
        sync_action = menu.addAction("Refresh usage")
        sync_action.triggered.connect(lambda: self.sync_requested.emit())
        prime_action = menu.addAction("Prime all Codex now…")
        from core.config import ACTIVE_CODEX_PROFILES
        prime_action.setVisible(bool(ACTIVE_CODEX_PROFILES))
        prime_action.triggered.connect(lambda: self.prime_all_requested.emit())
        menu.addSeparator()
        mode_menu = menu.addMenu("Widget Mode")
        desktop_action = mode_menu.addAction("Desktop")
        desktop_action.setCheckable(True)
        desktop_action.setChecked(self._display_mode == MODE_DESKTOP)
        desktop_action.triggered.connect(lambda: self.set_display_mode(MODE_DESKTOP))
        topmost_action = mode_menu.addAction("Always On Top")
        topmost_action.setCheckable(True)
        topmost_action.setChecked(self._display_mode == MODE_TOPMOST)
        topmost_action.triggered.connect(lambda: self.set_display_mode(MODE_TOPMOST))
        menu.addSeparator()
        lock_action = menu.addAction("Lock Position")
        lock_action.setCheckable(True)
        lock_action.setChecked(self._locked)
        lock_action.triggered.connect(lambda checked: self.set_locked(bool(checked)))
        hide_action = menu.addAction("Hide Widget")
        hide_action.triggered.connect(lambda: self.set_pill_visible(False))
        menu.exec(global_pos)

    # ---------------------------------------------------------------- data
    def update_single(self, profile_key: str, data: object) -> None:
        """Slot for the shared usage signal (pushed by MainWindow). Zero I/O, render only."""
        self._quota[profile_key] = data
        cell = self._cells.get(profile_key)
        if cell is not None:
            cell.render(data)

    def set_automation_summary(self, summary: dict) -> None:
        """Push-only: rendered from AutomationService.summary(). Zero I/O."""
        import time as _time
        self._summary = summary or {}
        self._summary_at = _time.monotonic()
        self._render_strip()

    def _render_strip(self) -> None:
        """Keep Active ON/OFF, next agent/power job."""
        import time as _time
        s = self._summary or {}
        elapsed = _time.monotonic() - self._summary_at if self._summary_at else 0
        parts, tips = [], []
        keep = s.get("keep") or {}
        phase = keep.get("phase", "Idle")
        running = phase in ("Active", "Paused")
        self.keep_switch.set_state(running, phase == "Paused")
        if running and keep.get("mode") == "Timed":
            left = max(0, keep.get("remainingMs", 0) / 1000 - (elapsed if phase == "Active" else 0))
            parts.append(f"Keep {'paused' if phase == 'Paused' else 'ON'} {_short(left)}")
        elif running:
            parts.append("Keep paused" if phase == "Paused" else "Keep ON")
        else:
            parts.append("Keep OFF")
        tips.append(f"Keep Active (AHK helper): {phase}" + (f" · {keep.get('mode')}" if running else ""))
        message = s.get("message")
        if message:
            job, remaining = message
            parts.append(f"Msg {_short(remaining - elapsed)}")
            more = s.get("messages", 1) - 1
            tips.append(f"Next message: {job.title} — {job.local_text}" + (f" (+{more} more)" if more > 0 else ""))
        for key, label in (("agent", "Agent"), ("power", "Power")):
            item = s.get(key)
            if item:
                job, remaining = item
                parts.append(f"{label} {_short(remaining - elapsed)}")
                tips.append(f"{label}: {job.title} — {job.local_text}")
        if s.get("review"):
            parts.append(f"⚠ {s['review']}")
            tips.append(f"{s['review']} job(s) need review in AI Manager")
        if s.get("paused"):
            parts.insert(0, "⏸")
            tips.append("Automations are paused")
        text = " · ".join(parts)
        self._strip_text = text
        if self.strip_label.isVisible():   # elide to the real width once laid out
            metrics = self.strip_label.fontMetrics()
            text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, max(60, self.strip_label.width()))
        self.strip_label.setText(text)
        self.strip_label.setToolTip("\n".join(tips) or "No active automations")

    def _refresh_all(self) -> None:
        for pkey, cell in self._cells.items():
            cell.render(self._quota.get(pkey))

    # ------------------------------------------------------- display modes
    def display_mode(self) -> str:
        return self._display_mode

    def set_display_mode(self, mode: str) -> None:
        mode = MODE_TOPMOST if mode == MODE_TOPMOST else MODE_DESKTOP
        if mode == self._display_mode:
            return
        self._display_mode = mode
        try:
            self._settings.setValue("display_mode", mode)
        except Exception:
            pass
        self._apply_window_flags()
        self.mode_changed.emit(mode)

    def _base_flags(self):
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._display_mode == MODE_TOPMOST:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        return flags

    def _apply_window_flags(self, first: bool = False) -> None:
        """Switch Desktop <-> Always On Top without restarting the app.

        Preserves the owner's chosen position across the switch: the current
        geometry is captured before flags change and restored after show.
        """
        try:
            was_visible = self.isVisible() if not first else self._initial_visible
            geom = self.geometry() if not first else None
            # Detach from desktop BEFORE changing flags when leaving Desktop.
            if self._display_mode == MODE_TOPMOST and _desk is not None:
                try:
                    _desk.detach_widget_from_desktop(int(self.winId()))
                except Exception:
                    pass
            self.setWindowFlags(self._base_flags())
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
            if geom is not None:
                try:
                    self.setGeometry(geom)
                except Exception:
                    pass
            if was_visible:
                self.show()
                if self._display_mode == MODE_DESKTOP:
                    QTimer.singleShot(120, self._attach_desktop_deferred)
                elif _desk is not None:
                    try:
                        _desk.set_topmost(int(self.winId()), True)
                    except Exception:
                        pass
        except Exception:
            pass

    def _attach_desktop_deferred(self) -> None:
        if self._display_mode != MODE_DESKTOP:
            return
        if _desk is None:
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        try:
            ok, _desc = _desk.attach_widget_to_desktop(hwnd)
            if not ok:
                # Bottom-fallback already applied inside helper when possible.
                try:
                    _desk.lower_to_bottom(hwnd)
                except Exception:
                    pass
        except Exception:
            pass

    def _on_health_check(self) -> None:
        """Every 5s, verify desktop attachment (Explorer restart safety).

        Never moves the widget: only SetParent/SetWindowPos with
        SWP_NOMOVE|SWP_NOSIZE, and only when theWorkerW host exists.
        """
        if self._display_mode != MODE_DESKTOP:
            return
        if not self.isVisible():
            return
        if _desk is None:
            return
        try:
            hwnd = int(self.winId())
            if _desk.is_attached_to_desktop(hwnd):
                return
            # If a WorkerW host exists we should be parented to it; otherwise
            # make sure we are at least lowered (covered-by-apps invariant).
            worker = _desk.ensure_worker_w()
            if worker:
                _desk.attach_widget_to_desktop(hwnd)
            else:
                _desk.lower_to_bottom(hwnd)
        except Exception:
            pass

    # ------------------------------------------------------------- settings
    def _restore_settings(self) -> None:
        try:
            pos = self._settings.value("pos", None)
            locked = self._settings.value("locked", False)
            mode = self._settings.value("display_mode", MODE_DESKTOP)
            self._locked = str(locked).lower() in ("1", "true", "yes") if isinstance(locked, str) else bool(locked)
            # Owner decision: the widget ALWAYS auto-shows on app launch.
            # Hiding it later via the menu/tray is session-scoped; the next
            # launch shows it again. ("visible" is still persisted so the
            # tray checkbox stays truthful while running.)
            self._initial_visible = True
            if isinstance(mode, str) and mode in (MODE_DESKTOP, MODE_TOPMOST):
                self._display_mode = mode
            else:
                self._display_mode = MODE_DESKTOP
            if pos is not None and hasattr(pos, "x"):
                try:
                    qpos = QPoint(int(pos.x()), int(pos.y()))
                except Exception:
                    qpos = self._default_position()
                self.move(self._clamp_to_screens(qpos, self.sizeHint()))
            else:
                self.move(self._default_position())
            self.adjustSize()
        except Exception:
            try:
                self.move(self._default_position())
            except Exception:
                pass

    def _clamp_to_screens(self, pos: QPoint, size: QSize) -> QPoint:
        """Clamp restored geometry to an available screen (supports negative
        virtual coordinates, never restores entirely off-screen)."""
        try:
            screens = QGuiApplication.screens()
            if not screens:
                return pos
            w = max(int(size.width() or 0), 200)
            h = max(int(size.height() or 0), 40)
            # If the point is on any available geometry (with a tolerance so
            # at least a grabbable corner stays visible), keep it.
            for scr in screens:
                ag = scr.availableGeometry()
                # Accept positions where at least 60x24 of the widget is visible.
                inter_left = max(pos.x(), ag.left())
                inter_top = max(pos.y(), ag.top())
                inter_right = min(pos.x() + w, ag.right())
                inter_bottom = min(pos.y() + h, ag.bottom())
                if inter_right - inter_left >= 60 and inter_bottom - inter_top >= 24:
                    return pos
            # Otherwise fall back to the primary screen's top-right default
            # area, honoring negative-coordinate layouts via availableGeometry.
            primary = QGuiApplication.primaryScreen()
            ag = primary.availableGeometry() if primary else screens[0].availableGeometry()
            x = max(ag.left(), min(pos.x(), ag.right() - 120))
            y = max(ag.top(), min(pos.y(), ag.bottom() - 40))
            return QPoint(x, y)
        except Exception:
            return pos

    def _default_position(self) -> QPoint:
        try:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                ag = screen.availableGeometry()
                w = max(self.sizeHint().width(), 312)
                return QPoint(ag.right() - w - 16, ag.top() + 48)
        except Exception:
            pass
        return QPoint(200, 60)

    def should_show_on_startup(self) -> bool:
        return bool(self._initial_visible)

    def is_locked(self) -> bool:
        return bool(self._locked)

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        try:
            self._settings.setValue("locked", self._locked)
        except Exception:
            pass
        self._update_cursor()
        self.lock_changed.emit(self._locked)

    def set_pill_visible(self, visible: bool) -> None:
        if visible:
            self.show()
        else:
            self.hide()
        try:
            self._settings.setValue("visible", bool(visible))
        except Exception:
            pass

    def save_settings(self) -> None:
        try:
            self._settings.setValue("pos", self.pos())
            self._settings.setValue("visible", self.isVisible())
            self._settings.setValue("locked", self._locked)
            self._settings.setValue("display_mode", self._display_mode)
            self._settings.sync()
        except Exception:
            pass

    def close_pill(self) -> None:
        """Called only from MainWindow.force_quit (full Exit)."""
        try:
            self._refresh30.stop()
        except Exception:
            pass
        try:
            self._health.stop()
        except Exception:
            pass
        try:
            if _desk is not None and self._display_mode == MODE_DESKTOP:
                try:
                    _desk.detach_widget_from_desktop(int(self.winId()))
                except Exception:
                    pass
        except Exception:
            pass
        self.save_settings()
        self.close()

    def _update_cursor(self) -> None:
        try:
            if self._locked:
                self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            else:
                self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
        except Exception:
            pass
