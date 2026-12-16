"""Overview allowance rows: one wide row per account, stacked vertically.

    [identity]   [5h window ▓▓▓░ 32% left]   [Weekly window ▓▓░ 65% left]   [freshness]

Only allowance, reset timing and freshness are shown here; session context,
transcript tokens and cost estimates are deliberately not part of Overview.
Provider identity: Claude = orange outline/accent, Codex = blue (profile
accents appear only as a small dot next to the profile name).
"""
import time
import webbrowser

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QProgressBar, QFrame, QPushButton)

from core.config import (ACTIVE_ACCOUNTS, profile_display_name, account_color, provider_of, PROVIDER_CLAUDE,
                         CLAUDE_COLOR, CODEX_PROVIDER_COLOR)
from core.quota_tracker import ProfileQuotaData, format_compact_duration
from ui.styles import get_progress_bar_style

CLAUDE_USAGE_URL = 'https://claude.ai/settings/usage'
_NEUTRAL_BAR = ('QProgressBar { background-color: #313244; border: none; border-radius: 4px; }'
                'QProgressBar::chunk { background: #45475a; border-radius: 4px; }')


def format_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _rgba(hex_color: str, alpha: float) -> str:
    """Qt style sheets read 8-digit hex as #AARRGGBB, so use rgba() for tints."""
    h = hex_color.lstrip('#')
    return f'rgba({int(h[0:2], 16)}, {int(h[2:4], 16)}, {int(h[4:6], 16)}, {alpha})'


def _clock(ts) -> str:
    try:
        return time.strftime('%a %H:%M', time.localtime(int(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


class _WindowBlock(QWidget):
    """One allowance window: title + % left, bar, reset line."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        head = QHBoxLayout()
        self.title = QLabel(title)
        self.title.setStyleSheet('color: #a6adc8; font-size: 12px; font-weight: 600;')
        self.value = QLabel('—')
        self.value.setStyleSheet('color: #cdd6f4; font-size: 13px; font-weight: 800;')
        head.addWidget(self.title)
        head.addStretch()
        head.addWidget(self.value)
        lay.addLayout(head)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        self.bar.setStyleSheet(_NEUTRAL_BAR)
        lay.addWidget(self.bar)
        self.reset = QLabel('Reset: —')
        self.reset.setStyleSheet('color: #7f849c; font-size: 11px;')
        lay.addWidget(self.reset)

    def show_value(self, remaining):
        remaining = max(0, min(100, int(round(remaining))))
        self.value.setText(f'{remaining}% left')
        self.bar.setValue(remaining)
        self.bar.setStyleSheet(get_progress_bar_style(remaining).replace('border-radius: 5px', 'border-radius: 4px'))

    def show_unknown(self, text='N/A'):
        self.value.setText(text)
        self.bar.setValue(0)
        self.bar.setStyleSheet(_NEUTRAL_BAR)


class QuotaCardWidget(QFrame):
    """One wide account row (Claude or a Codex profile)."""

    def __init__(self, profile_key: str, parent=None):
        super().__init__(parent)
        self.profile_key = profile_key
        self.provider = provider_of(profile_key)
        self.color = account_color(profile_key)
        self.provider_color = CLAUDE_COLOR if self.provider == PROVIDER_CLAUDE else CODEX_PROVIDER_COLOR
        self.quota_data = ProfileQuotaData(profile_key=profile_key, display_name=profile_display_name(profile_key),
                                           color=self.color, provider=self.provider,
                                           source='claude-statusline' if self.provider == PROVIDER_CLAUDE else 'app-server')
        self._init_ui()

    def _init_ui(self):
        self.setObjectName('AccountRow')
        self.setStyleSheet(f"""
            QFrame#AccountRow {{
                background-color: #1e1e2e;
                border: 1px solid {_rgba(self.provider_color, 0.45)};
                border-left: 4px solid {self.provider_color};
                border-radius: 10px;
            }}
            QFrame#AccountRow QLabel {{ border: none; background: transparent; }}
        """)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(22)

        ident = QVBoxLayout()
        ident.setSpacing(4)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        self.title_label = QLabel(profile_display_name(self.profile_key))
        self.title_label.setStyleSheet(f'font-size: 16px; font-weight: 800; color: '
                                       f'{CLAUDE_COLOR if self.provider == PROVIDER_CLAUDE else "#e6e9f5"};')
        name_row.addWidget(self.title_label)
        if self.provider != PROVIDER_CLAUDE:
            dot = QLabel('●')
            dot.setToolTip('Workspace accent')
            dot.setStyleSheet(f'color: {self.color}; font-size: 10px;')
            name_row.addWidget(dot)
        name_row.addStretch()
        ident.addLayout(name_row)
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self.provider_tag = QLabel((self.provider or '').upper())
        self.provider_tag.setStyleSheet(f'color: {self.provider_color}; font-size: 10px; font-weight: 800; '
                                        f'border: 1px solid {self.provider_color}; border-radius: 4px; padding: 0 5px;')
        self.plan_badge = QLabel('—')
        self.plan_badge.setStyleSheet('color: #a6adc8; font-size: 10px; font-weight: 800; background: #313244; '
                                      'border-radius: 4px; padding: 0 6px;')
        self.banked_label = QLabel('')
        self.banked_label.setStyleSheet('color: #a6e3a1; font-size: 10px; font-weight: 800;')
        self.limit_label = QLabel('')
        self.limit_label.setStyleSheet('color: #f38ba8; font-size: 10px; font-weight: 800;')
        for w in (self.provider_tag, self.plan_badge, self.banked_label, self.limit_label):
            chips.addWidget(w)
        chips.addStretch()
        ident.addLayout(chips)
        ident_box = QWidget()
        ident_box.setLayout(ident)
        ident_box.setFixedWidth(190)
        lay.addWidget(ident_box)

        self.five = _WindowBlock('5h window')
        self.week = _WindowBlock('Weekly window')
        lay.addWidget(self.five, 1)
        lay.addWidget(self.week, 1)
        # Backward-compatible handles used by tests and other views.
        self.five_h_val, self.five_h_bar, self.reset_5h_label = self.five.value, self.five.bar, self.five.reset
        self.weekly_val, self.weekly_bar, self.reset_weekly_label = self.week.value, self.week.bar, self.week.reset

        fresh = QVBoxLayout()
        fresh.setSpacing(3)
        self.status_label = QLabel('Waiting for data')
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet('color: #a6adc8; font-size: 11px; font-weight: 600;')
        self.countdown_label = QLabel('')
        self.countdown_label.setWordWrap(True)
        self.countdown_label.setStyleSheet('color: #7f849c; font-size: 11px;')
        fresh.addWidget(self.status_label)
        fresh.addWidget(self.countdown_label)
        if self.provider == PROVIDER_CLAUDE:
            self.usage_link = QPushButton('Live usage on claude.ai ↗')
            self.usage_link.setToolTip('Opens Anthropic\'s own usage page in your browser (your normal sign-in). '
                                       'AI Manager never fetches Claude usage itself.')
            self.usage_link.setStyleSheet(f'QPushButton {{ color: {CLAUDE_COLOR}; background: transparent; border: none; '
                                          f'padding: 0; text-align: left; font-size: 11px; }} '
                                          f'QPushButton:hover {{ text-decoration: underline; }}')
            self.usage_link.clicked.connect(lambda: webbrowser.open(CLAUDE_USAGE_URL))
            fresh.addWidget(self.usage_link)
        fresh.addStretch()
        fresh_box = QWidget()
        fresh_box.setLayout(fresh)
        fresh_box.setFixedWidth(200)
        lay.addWidget(fresh_box)

    # ----------------------------------------------------------------- data
    def update_data(self, data: ProfileQuotaData):
        self.quota_data = data
        plan = (data.plan_type or '').upper()
        self.plan_badge.setText(plan if plan and plan not in ('OFFLINE', 'UNKNOWN') else '—')
        self.five.title.setText(f'{data.primary_label()} window')
        self.week.title.setText(f'{data.secondary_label()} window')
        if not data.primary_available():
            self.five.show_unknown('N/A')
        elif data.window_expired('primary'):
            self.five.show_unknown('reset — refresh pending')
        else:
            self.five.show_value(data.five_hour_remaining_percent)
        if data.has_secondary_window and data.primary_available():
            if data.window_expired('secondary'):
                self.week.show_unknown('reset — refresh pending')
            else:
                self.week.show_value(data.weekly_remaining_percent)
        else:
            self.week.show_unknown('N/A')
        banked = int(getattr(data, 'banked_resets', 0) or 0)
        self.banked_label.setText(f'B{banked}' if banked and self.provider != PROVIDER_CLAUDE else '')
        self.banked_label.setToolTip(f'{banked} banked reset(s) available (display only; AI Manager never redeems them)')
        limited = getattr(data, 'ordinary_usage_allowed', None) is False
        self.limit_label.setText('LIMIT' if limited else '')
        self.limit_label.setToolTip('Provider reports the usage limit is reached' +
                                    (f' ({data.limit_reached.replace("_", " ")})' if data.limit_reached else ''))
        self.setToolTip(data.status_message)
        self.tick_timer()

    def tick_timer(self):
        """Local 1 s redraw of countdowns and freshness (no I/O)."""
        data = self.quota_data
        for block, ok, secs_fn, ts in ((self.five, data.five_hour_reset_valid() and not data.window_expired('primary'),
                                        data.get_five_hour_reset_seconds, data.five_hour_reset_timestamp),
                                       (self.week, data.weekly_reset_valid() and not data.window_expired('secondary'),
                                        data.get_weekly_reset_seconds, data.weekly_reset_timestamp)):
            if ok:
                block.reset.setText(f'Resets in {format_compact_duration(secs_fn())} · {_clock(ts)}')
            else:
                block.reset.setText('Reset: —')
        if self.provider not in ('claude','codex'):
            self.status_label.setText('Usage unavailable')
            self.countdown_label.setText('Launch from Agent Control. Check limits in the native tool.')
            return
        if data.source == 'claude-statusline':
            if not data.last_success:
                self.status_label.setText('Not observed yet')
                self.countdown_label.setText('Passive: updates when a Claude Code session responds')
            else:
                age = max(0, int(time.time() - data.last_success.timestamp()))
                when = 'just now' if age < 60 else format_compact_duration(age) + ' ago'
                self.status_label.setText(f'Last observed {when}')
                self.countdown_label.setText('Passive reading — Claude cannot be refreshed on demand without a model request')
            color = '#a6e3a1' if data.is_online else '#f9e2af'
        else:
            text = data.freshness_text()
            self.status_label.setText(text.replace(' — ', ' · '))
            self.countdown_label.setText('Fresh reading on Refresh usage (OpenAI metadata, no model use)')
            color = '#a6e3a1' if data.is_online else ('#f9e2af' if data.is_stale else '#7f849c')
        self.status_label.setStyleSheet(f'color: {color}; font-size: 11px; font-weight: 600;')


class QuotaDashboardWidget(QWidget):
    """Account rows, stacked vertically in display order."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cards = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for key in ACTIVE_ACCOUNTS:
            card = QuotaCardWidget(key, self)
            self.cards[key] = card
            layout.addWidget(card)
        self.sec_timer = QTimer(self)
        self.sec_timer.timeout.connect(self._on_tick)
        self.sec_timer.start(1000)

    def update_profile(self, profile_key: str, data: ProfileQuotaData):
        if profile_key in self.cards:
            self.cards[profile_key].update_data(data)

    def update_all(self, results: dict):
        for key, data in results.items():
            self.update_profile(key, data)

    def _on_tick(self):
        if self.isVisible():
            for card in self.cards.values():
                card.tick_timer()
