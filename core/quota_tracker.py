"""Shared allowance model and formatting helpers (provider-neutral).

"""
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# V3 reset-window helpers (pure, no I/O — safe to unit test without network)
# ---------------------------------------------------------------------------

#: Default Codex 5-hour primary window used when the server response does not
#: provide an explicit window duration. Only used for the *time* micro-bar.
DEFAULT_FIVE_HOUR_WINDOW_SECONDS = 5 * 3600

#: Plausibility bounds. Metadata outside these ranges is treated as
#: unavailable (N/A / neutral strip) instead of being clamped into nonsense.
PRIMARY_RESET_MIN_SECONDS = 60
PRIMARY_RESET_MAX_SECONDS = 6 * 3600
WEEKLY_RESET_MIN_SECONDS = 60
WEEKLY_RESET_MAX_SECONDS = 8 * 24 * 3600


def window_label(minutes: Optional[int], fallback: str) -> str:
    """Human label from a provider-supplied window duration."""
    try:
        m = int(minutes)
    except (TypeError, ValueError):
        return fallback
    if m <= 0:
        return fallback
    if m == 10080:
        return "Weekly"
    if m % 1440 == 0:
        return f"{m // 1440}d"
    if m % 60 == 0:
        return f"{m // 60}h"
    return f"{m}m"


def is_plausible_primary_reset(seconds: int) -> bool:
    try:
        s = int(seconds)
    except Exception:
        return False
    return PRIMARY_RESET_MIN_SECONDS <= s <= PRIMARY_RESET_MAX_SECONDS


def is_plausible_weekly_reset(seconds: int) -> bool:
    try:
        s = int(seconds)
    except Exception:
        return False
    return WEEKLY_RESET_MIN_SECONDS <= s <= WEEKLY_RESET_MAX_SECONDS


def format_compact_duration(total_seconds: int) -> str:
    """Compact countdown: '16m' (<1h), '4h 59m' (<24h), '2d 8h' (multi-day)."""
    try:
        sec = int(total_seconds)
    except Exception:
        return "N/A"
    if sec <= 0:
        return "now"
    if sec < 3600:
        m = max(1, sec // 60) if sec >= 60 else 1
        if sec < 60:
            return f"{sec}s"
        return f"{m}m"
    if sec < 24 * 3600:
        h = sec // 3600
        m = (sec % 3600) // 60
        if m:
            return f"{h}h {m}m"
        return f"{h}h"
    d = sec // 86400
    h = (sec % 86400) // 3600
    if h:
        return f"{d}d {h}h"
    return f"{d}d"


def format_hours_minutes(total_seconds: int) -> str:
    """Widget 5h countdown: hours + minutes only, never seconds.

    '4h 59m' / '4h' / '16m'. Returns 'N/A' when unknown/meaningless.
    Sub-hour values round UP so an imminent reset never shows '0m'.
    """
    try:
        sec = int(total_seconds)
    except Exception:
        return "N/A"
    if sec <= 0:
        return "N/A"
    if sec < 3600:
        return f"{max(1, -(-sec // 60))}m"
    h = sec // 3600
    m = (sec % 3600) // 60
    return f"{h}h {m}m" if m else f"{h}h"


def format_days_hours(total_seconds: int) -> str:
    """Widget weekly countdown: days + hours only, never minutes/seconds.

    '2d 8h' / '2d' / '8h'. Returns 'N/A' when unknown/meaningless.
    """
    try:
        sec = int(total_seconds)
    except Exception:
        return "N/A"
    if sec <= 0:
        return "N/A"
    if sec < 86400:
        return f"{max(1, -(-sec // 3600))}h"
    d = sec // 86400
    h = (sec % 86400) // 3600
    return f"{d}d {h}h" if h else f"{d}d"


@dataclass
class ProfileQuotaData:
    profile_key: str
    display_name: str
    color: str
    plan_type: str = "offline"
    email: str = ""
    account_id: str = ""

    # Server metadata (raw used percentages)
    five_hour_used_percent: float = 0.0
    weekly_used_percent: float = 0.0
    has_secondary_window: bool = False
    has_primary_window: bool = False
    banked_resets: int = 0

    # V3: separate reset metadata, captured from the SAME wham/usage response.
    # Primary (5h) window reset:
    five_hour_reset_seconds: int = 0
    five_hour_reset_timestamp: Optional[int] = None
    # Weekly (secondary) window reset:
    weekly_reset_seconds: int = 0
    weekly_reset_timestamp: Optional[int] = None

    # BACKWARD COMPAT: legacy single-reset names. Other UI code may still
    # reference next_reset_seconds / next_reset_timestamp; they mirror the
    # primary (5h) window. Kept as real fields so old pickles/attrs keep
    # working; fetch keeps them in sync with five_hour_*.
    next_reset_seconds: int = 0
    next_reset_timestamp: Optional[int] = None

    # Offline token metrics
    five_hour_tokens_in: int = 0
    five_hour_tokens_out: int = 0
    five_hour_tokens_total: int = 0

    seven_day_tokens_in: int = 0
    seven_day_tokens_out: int = 0
    seven_day_tokens_total: int = 0

    is_online: bool = False
    # V3: True when this object carries last-known-good server values after a
    # failed refresh (stale/offline/backoff). UI renders a STALE badge.
    is_stale: bool = False
    status_message: str = "Initializing..."
    last_updated: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_success: Optional[datetime] = None

    # AI Manager provenance. Window durations are provider data, not constants.
    provider: str = "codex"
    source: str = "app-server"           # app-server | claude-statusline
    five_hour_window_minutes: Optional[int] = None
    weekly_window_minutes: Optional[int] = None
    limit_reached: Optional[str] = None  # provider-reported limit state, display only
    ordinary_usage_allowed: Optional[bool] = None
    # Claude status-line extras: session-scoped, never account allowance.
    context_used_percent: Optional[float] = None
    session_cost_estimate_usd: Optional[float] = None
    observed_session_id: str = ""
    account_label: str = ""

    def primary_label(self) -> str:
        return window_label(self.five_hour_window_minutes, "5h")

    def secondary_label(self) -> str:
        return window_label(self.weekly_window_minutes, "Weekly")

    def window_expired(self, which: str) -> bool:
        """True when the observed window's reset time has passed.

        The old used-percentage no longer describes the current window, and a
        reset is not proof the allowance is full: callers show 'refresh pending'
        until fresh provider data arrives.
        """
        ts = self.five_hour_reset_timestamp if which == 'primary' else self.weekly_reset_timestamp
        if not ts:
            return False
        try:
            return int(ts) <= int(time.time())
        except (TypeError, ValueError):
            return False

    @property
    def five_hour_remaining_percent(self) -> float:
        """Returns 0.0 - 100.0 percent remaining for 5h window."""
        return max(0.0, min(100.0, 100.0 - self.five_hour_used_percent))

    @property
    def weekly_remaining_percent(self) -> float:
        """Returns 0.0 - 100.0 percent remaining for weekly window."""
        if not self.has_secondary_window:
            return 100.0
        return max(0.0, min(100.0, 100.0 - self.weekly_used_percent))

    # -- V3 reset accessors -------------------------------------------------
    def get_five_hour_reset_seconds(self) -> int:
        if self.five_hour_reset_timestamp:
            now_epoch = int(time.time())
            diff = int(self.five_hour_reset_timestamp) - now_epoch
            return max(0, diff)
        elapsed = max(0, (datetime.now(timezone.utc) - (self.last_success or self.last_updated)).total_seconds())
        return max(0, int(self.five_hour_reset_seconds or 0) - int(elapsed))

    def get_weekly_reset_seconds(self) -> int:
        if not self.has_secondary_window:
            return 0
        if self.weekly_reset_timestamp:
            now_epoch = int(time.time())
            diff = int(self.weekly_reset_timestamp) - now_epoch
            return max(0, diff)
        elapsed = max(0, (datetime.now(timezone.utc) - (self.last_success or self.last_updated)).total_seconds())
        return max(0, int(self.weekly_reset_seconds or 0) - int(elapsed))

    def freshness_text(self) -> str:
        if self.source == 'claude-statusline':
            if not self.last_success:
                return 'Unknown — no Claude status-line observation yet'
            age = max(0, int((datetime.now(timezone.utc) - self.last_success).total_seconds()))
            age_text = 'just now' if age < 60 else format_compact_duration(age) + ' ago'
            return f'Last observed {age_text} (from a Claude session response)'
        if not self.last_success:
            return 'Unavailable — no successful quota refresh'
        age = max(0, int((datetime.now(timezone.utc) - self.last_success).total_seconds()))
        state = 'Stale' if self.is_stale or not self.is_online or age > 600 else 'Online'
        age_text = 'just now' if age < 60 else format_compact_duration(age) + ' ago'
        return f'{state} — last success {age_text}'

    def primary_available(self) -> bool:
        return self.has_primary_window and (self.is_online or self.is_stale)

    def get_remaining_reset_seconds(self) -> int:
        """Backward-compatible alias: primary (5h) reset countdown."""
        # Prefer the new field but fall back to the legacy mirror.
        sec = self.get_five_hour_reset_seconds()
        if sec == 0 and self.next_reset_timestamp:
            try:
                return max(0, int(self.next_reset_timestamp) - int(time.time()))
            except Exception:
                pass
            return max(0, int(self.next_reset_seconds or 0))
        return sec

    def format_five_hour_reset(self) -> str:
        sec = self.get_five_hour_reset_seconds()
        if sec <= 0:
            return "N/A"
        if not is_plausible_primary_reset(sec) and sec > PRIMARY_RESET_MAX_SECONDS:
            return "N/A"
        return format_compact_duration(sec)

    def format_five_hour_hm(self) -> str:
        """Widget 5h countdown (hours+minutes, no seconds). 'N/A' unless valid."""
        if not self.five_hour_reset_valid():
            return "N/A"
        return format_hours_minutes(self.get_five_hour_reset_seconds())

    def format_weekly_dh(self) -> str:
        """Widget weekly countdown (days+hours, no minutes/seconds)."""
        if not self.weekly_reset_valid():
            return "N/A"
        return format_days_hours(self.get_weekly_reset_seconds())

    def five_hour_reset_valid(self) -> bool:
        sec = self.get_five_hour_reset_seconds()
        return sec > 0 and is_plausible_primary_reset(sec)

    def weekly_reset_valid(self) -> bool:
        if not self.has_secondary_window:
            return False
        sec = self.get_weekly_reset_seconds()
        return sec > 0 and is_plausible_weekly_reset(sec)



def _copy_last_known_into(quota: ProfileQuotaData, prev: ProfileQuotaData) -> None:
    """Preserve last-known-good server values so a failed refresh never shows
    fake 100% remaining defaults. Offline token counts are NOT copied here —
    the caller already aggregated fresh local values."""
    quota.plan_type = prev.plan_type
    quota.email = prev.email
    quota.account_id = prev.account_id
    quota.five_hour_used_percent = prev.five_hour_used_percent
    quota.weekly_used_percent = prev.weekly_used_percent
    quota.has_secondary_window = prev.has_secondary_window
    quota.has_primary_window = prev.has_primary_window
    quota.banked_resets = prev.banked_resets
    quota.five_hour_reset_seconds = prev.five_hour_reset_seconds
    quota.five_hour_reset_timestamp = prev.five_hour_reset_timestamp
    quota.weekly_reset_seconds = prev.weekly_reset_seconds
    quota.weekly_reset_timestamp = prev.weekly_reset_timestamp
    quota.next_reset_seconds = prev.next_reset_seconds
    quota.next_reset_timestamp = prev.next_reset_timestamp
    quota.last_success = prev.last_success
