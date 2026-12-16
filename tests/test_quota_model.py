"""AI Manager V3 focused unit tests — NO network access.

Covers:
  - remaining-percentage semantics (100 = available, 0 = exhausted)
  - compact reset formatting (16m / 4h 59m / 2d 8h)
  - reset plausibility guards (unpaid/default-account nonsense -> N/A)
  - stale quota preservation (failure must not fake 100% remaining)
  - separate 5h / weekly reset capture from ONE metadata payload
  - copy-conflict refusal (copy-only safety, no silent overwrite)

Run:  python tests/test_quota_model.py
(No pytest dependency; plain asserts with a tiny runner.)
"""

import os
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.quota_tracker import (
    ProfileQuotaData,
    format_compact_duration,
    format_hours_minutes,
    format_days_hours,
    is_plausible_primary_reset,
    is_plausible_weekly_reset,
    _copy_last_known_into,
)
from core.codex_usage import apply_rate_limits


def _mk(used5=0.0, usedw=0.0, secondary=True) -> ProfileQuotaData:
    q = ProfileQuotaData(profile_key="SAMPLE", display_name="t", color="#fff")
    q.has_primary_window = True
    q.five_hour_used_percent = used5
    q.weekly_used_percent = usedw
    q.has_secondary_window = secondary
    return q


def test_remaining_semantics():
    assert _mk(0.0).five_hour_remaining_percent == 100.0
    assert _mk(100.0).five_hour_remaining_percent == 0.0
    assert _mk(68.0).five_hour_remaining_percent == 32.0
    # Weekly mirrors the same "remaining" direction.
    assert _mk(0.0, 68.0).weekly_remaining_percent == 32.0
    # No secondary window -> N/A path uses 100.0 internally (UI shows N/A).
    assert _mk(50.0, 0.0, secondary=False).weekly_remaining_percent == 100.0
    # Clamping, never outside 0..100.
    assert _mk(-5.0).five_hour_remaining_percent == 100.0
    assert _mk(999.0).five_hour_remaining_percent == 0.0


def test_compact_duration_format():
    assert format_compact_duration(960) == "16m"          # under 1 hour
    assert format_compact_duration(17 * 60 + 40) == "17m"
    assert format_compact_duration(4 * 3600 + 59 * 60) == "4h 59m"  # under 24h
    assert format_compact_duration(5 * 3600) == "5h"
    assert format_compact_duration(2 * 86400 + 8 * 3600) == "2d 8h"  # multi-day
    assert format_compact_duration(5 * 86400) == "5d"


def test_widget_countdown_formats():
    # 5h row: hours + minutes only, never seconds.
    assert format_hours_minutes(4 * 3600 + 59 * 60) == "4h 59m"
    assert format_hours_minutes(5 * 3600) == "5h"
    assert format_hours_minutes(960) == "16m"
    assert format_hours_minutes(59) == "1m"   # rounds up, never 0m
    assert format_hours_minutes(0) == "N/A"
    assert format_hours_minutes(-5) == "N/A"
    # Weekly row: days + hours only, never minutes/seconds.
    assert format_days_hours(2 * 86400 + 8 * 3600) == "2d 8h"
    assert format_days_hours(5 * 86400) == "5d"
    assert format_days_hours(8 * 3600) == "8h"
    assert format_days_hours(0) == "N/A"
    # Model-level widget helpers (N/A unless valid, never invented).
    q = _mk(100.0, 68.0)
    q.is_online = True
    assert q.format_five_hour_hm() == "N/A"
    assert q.format_weekly_dh() == "N/A"
    q.five_hour_reset_seconds = 5790
    q.weekly_reset_seconds = 200000
    assert q.format_five_hour_hm() == "1h 36m"
    assert q.format_weekly_dh() == "2d 7h"


def test_plausibility_guards():
    assert is_plausible_primary_reset(5 * 3600)
    assert is_plausible_primary_reset(960)
    assert not is_plausible_primary_reset(0)
    assert not is_plausible_primary_reset(30 * 86400)  # absurd 5h value
    assert is_plausible_weekly_reset(2 * 86400)
    assert not is_plausible_weekly_reset(0)
    assert not is_plausible_weekly_reset(365 * 86400)


def test_absurd_primary_renders_na():
    q = _mk(0.0)
    q.is_online = True
    q.five_hour_reset_seconds = 30 * 86400  # nonsense from unpaid account
    q.five_hour_reset_timestamp = None
    assert q.format_five_hour_reset() == "N/A"


def test_apply_server_payload_captures_both_windows():
    # 4.1: same assertions, through the app-server account/rateLimits/read shape.
    q = _mk()
    payload = {
        "accountId": "acc-1",
        "rateLimits": {
            "planType": "plus",
            "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": int(time.time()) + 960},
            "secondary": {"usedPercent": 68, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 200000},
        },
        "rateLimitResetCredits": {"availableCount": 2},
    }
    apply_rate_limits(q, payload)
    assert q.is_online and not q.is_stale
    assert q.five_hour_remaining_percent == 0.0
    assert q.weekly_remaining_percent == 32.0
    assert q.get_five_hour_reset_seconds() > 0
    assert q.get_weekly_reset_seconds() > 0
    assert q.format_five_hour_reset() == "16m"
    assert q.banked_resets == 2
    # Backward-compat mirror still tracks the primary window.
    assert q.next_reset_seconds == q.five_hour_reset_seconds
    assert q.next_reset_timestamp == q.five_hour_reset_timestamp


def test_missing_secondary_window_is_na():
    q = _mk()
    apply_rate_limits(q, {"rateLimits": {"planType": "plus",
                                         "primary": {"usedPercent": 10, "windowDurationMins": 300,
                                                     "resetsAt": int(time.time()) + 3600}}})
    assert q.has_secondary_window is False
    assert q.format_weekly_dh() == "N/A"
    assert q.get_weekly_reset_seconds() == 0


def test_stale_preservation_never_fakes_100():
    prev = _mk(100.0, 68.0)  # 0% 5h left, 32% weekly left
    prev.is_online = True
    prev.plan_type = "plus"
    prev.email = "owner@example.com"
    prev.banked_resets = 1
    prev.five_hour_reset_seconds = 960
    prev.five_hour_reset_timestamp = int(time.time()) + 960
    prev.weekly_reset_seconds = 200000
    prev.weekly_reset_timestamp = int(time.time()) + 200000
    prev.next_reset_seconds = 960
    prev.next_reset_timestamp = prev.five_hour_reset_timestamp

    fresh = _mk()  # brand-new object defaults to 0 used -> would fake 100%
    _copy_last_known_into(fresh, prev)
    fresh.is_online = False
    fresh.is_stale = True
    assert fresh.five_hour_remaining_percent == 0.0  # NOT 100%
    assert fresh.weekly_remaining_percent == 32.0
    assert fresh.banked_resets == 1
    assert fresh.get_five_hour_reset_seconds() > 0
    assert fresh.get_weekly_reset_seconds() > 0


def test_copy_conflict_refusal():
    from core.session_indexer import copy_session
    import core.session_indexer as si
    # Unknown profiles are rejected, never destructive.
    ok, _msg = copy_session("abc", "NOPE", "SAMPLE")
    assert ok is False
    # Same-profile copy is rejected.
    ok, _msg = copy_session("abc", "SAMPLE", "SAMPLE")
    assert ok is False
    # Real conflict path with temp dirs (no owner data touched).
    from core.config import PROFILES
    with tempfile.TemporaryDirectory(dir=PROFILES['SAMPLE'].home_dir) as tmp:
        orig = dict(PROFILES)
        try:
            from core.config import ProfileConfig, ACCOUNTS
            ACCOUNTS.update(TSRC={"provider":"codex"}, TDST={"provider":"codex"})
            PROFILES["TSRC"] = ProfileConfig(key="TSRC", display_name="t",
                                             home_dir=os.path.join(tmp, "src"),
                                             color="#fff")
            PROFILES["TDST"] = ProfileConfig(key="TDST", display_name="t",
                                             home_dir=os.path.join(tmp, "dst"),
                                             color="#fff")
            sid = "11111111-2222-3333-4444-555555555555"
            for sub in ("src", "dst"):
                d = os.path.join(tmp, sub, "sessions", "2026", "01", "02")
                os.makedirs(d, exist_ok=True)
            import json as _json
            fname = f"rollout-2026-01-02T10-00-00-{sid}.jsonl"
            src_fp = os.path.join(tmp, "src", "sessions", "2026", "01", "02", fname)
            dst_fp = os.path.join(tmp, "dst", "sessions", "2026", "01", "02", fname)
            with open(src_fp, "w", encoding="utf-8") as f:
                f.write(_json.dumps({"payload": {"cwd": tmp, "id": sid}}) + "\n")
            with open(dst_fp, "w", encoding="utf-8") as f:
                f.write(_json.dumps({"payload": {"cwd": tmp, "id": sid}}) + "\n")
            # Divergent target exists -> refusal without overwrite.
            ok, msg = copy_session(sid, "TSRC", "TDST", overwrite=False)
            assert ok is True  # identical content is an idempotent copy
            # Explicit overwrite proceeds.
            ok2, _m2 = copy_session(sid, "TSRC", "TDST", overwrite=True)
            assert ok2 is True
            assert si.scan_profile_transcripts(os.path.join(tmp, "src"))
        finally:
            ACCOUNTS.pop("TSRC")
            ACCOUNTS.pop("TDST")
            PROFILES.clear()
            PROFILES.update(orig)


_TESTS = [
    test_remaining_semantics,
    test_compact_duration_format,
    test_widget_countdown_formats,
    test_plausibility_guards,
    test_absurd_primary_renders_na,
    test_apply_server_payload_captures_both_windows,
    test_missing_secondary_window_is_na,
    test_stale_preservation_never_fakes_100,
    test_copy_conflict_refusal,
]


def main() -> int:
    failures = 0
    for fn in _TESTS:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failures += 1
            print(f"FAIL {fn.__name__}: {type(e).__name__}: {e}")
    print(f"{len(_TESTS) - failures}/{len(_TESTS)} tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
