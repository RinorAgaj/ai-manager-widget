"""AI Manager widget tests — NO network access.

Coverage includes
  - full Title Case display names (internal keys unchanged)
  - order in a four-account fixture
  - no hover/click expansion machinery remains
  - no 1-second data timer in the widget
  - per-cell render: 5h% regular, Weekly% bold, remaining bars, B-indicator
  - drag/save path has no geometry-restoration snap-back

Run:  python tests/test_widget_final.py
Qt widgets run on the offscreen platform; no window is shown.
"""

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.config import PROFILES, profile_display_name


def test_full_display_names():
    assert profile_display_name("CODEX") == "Codex"
    assert profile_display_name("SAMPLE") == "Sample"
    assert profile_display_name("LAB") == "Lab"
    assert profile_display_name("STUDIO") == "Studio"
    # Internal keys unchanged.
    assert set(PROFILES.keys()) == {"CODEX", "SAMPLE", "LAB", "STUDIO"}


def test_grid_order_and_no_short_labels():
    from ui.floating_pill import grid_order
    assert grid_order() == (("CLAUDE", "SAMPLE"), ("STUDIO", "LAB"))
    import ui.floating_pill as pill_mod
    src = open(pill_mod.__file__, encoding="utf-8").read()
    for short in ("CDX", "TRU", "TRW", "TAX"):
        assert f'"{short}"' not in src and f"'{short}'" not in src, short


def test_expansion_machinery_removed():
    import ui.floating_pill as pill_mod
    src = open(pill_mod.__file__, encoding="utf-8").read()
    for token in ("_compact_geometry", "_pinned_expanded", "_hover_expanded",
                  "_hover_timer", "_detail_widget", "_apply_expansion",
                  "_refresh_detail", "_refresh_compact", "micro_bar",
                  "MicroBar", "formatted_countdown"):
        assert token not in src, token


def test_no_widget_data_timer_and_no_network():
    import ui.floating_pill as pill_mod
    src = open(pill_mod.__file__, encoding="utf-8").read()
    assert "requests" not in src
    assert "fetch_profile_quota" not in src
    assert "wham" not in src
    # No 1-second repaint. Local-only timers: 30s countdown refresh +
    # 5s desktop-host health check. Both zero I/O.
    assert "start(1000)" not in src
    assert "start(30000)" in src
    assert "start(5000)" in src


_APP = None  # held globally: discarding the last QApplication reference
# destroys the app and any later QWidget() hits Qt's fail-fast.


def _make_app():
    global _APP
    from PyQt6.QtWidgets import QApplication
    _APP = QApplication.instance()
    if _APP is None:
        _APP = QApplication([])
    return _APP


def _fake_data(used5=0.0, usedw=0.0, secondary=True, banked=0, online=True,
               five_reset=0, week_reset=0):
    from core.quota_tracker import ProfileQuotaData
    q = ProfileQuotaData(profile_key="SAMPLE", display_name="t", color="#fff")
    q.has_primary_window = True
    q.five_hour_used_percent = used5
    q.weekly_used_percent = usedw
    q.has_secondary_window = secondary
    q.banked_resets = banked
    q.is_online = online
    q.five_hour_reset_seconds = five_reset
    q.five_hour_reset_timestamp = None
    q.weekly_reset_seconds = week_reset
    q.weekly_reset_timestamp = None
    q.next_reset_seconds = five_reset
    q.next_reset_timestamp = None
    return q


def test_cells_render_full_form():
    _make_app()
    from ui.floating_pill import FloatingQuotaPill
    pill = FloatingQuotaPill()
    try:
        assert set(pill._cells.keys()) == {"CLAUDE", "SAMPLE", "LAB", "STUDIO"}
        assert pill.display_mode() == "desktop"
        # Names use full Title Case; provider identity is also written out.
        assert pill._cells["CLAUDE"].name_label.text() == "Claude"
        assert pill._cells["CLAUDE"].provider_label.text() == "CLAUDE"
        assert pill._cells["SAMPLE"].provider_label.text() == "CODEX"
        assert pill._cells["SAMPLE"].name_label.text() == "Sample"
        assert pill._cells["STUDIO"].name_label.text() == "Studio"
        assert pill._cells["LAB"].name_label.text() == "Lab"

        pill.update_single("SAMPLE", _fake_data(used5=100.0, usedw=68.0, banked=1))
        cell = pill._cells["SAMPLE"]
        assert cell.five_label.text() == "5h 0%"
        assert cell.five_bar.value() == 0
        assert cell.week_label.text() == "Weekly 32%"
        assert cell.week_bar.value() == 32
        assert cell.bank_label.isVisibleTo(cell) or cell.bank_label.text() == "B1"
        assert cell.bank_label.text() == "B1"

        # Banked == 0 -> indicator omitted, not B0.
        pill.update_single("SAMPLE", _fake_data(used5=20.0, usedw=10.0, banked=0))
        assert cell.bank_label.text() == ""
        assert cell.five_bar.value() == 80
        assert cell.week_bar.value() == 90

        # No secondary window -> Weekly N/A.
        pill.update_single("STUDIO", _fake_data(used5=5.0, secondary=False))
        cdx = pill._cells["STUDIO"]
        assert cdx.week_label.text() == "Weekly N/A"
        assert cdx.week_cd_label.text() == "N/A"
        assert cdx.five_label.text() == "5h 95%"

        # Countdowns: right-aligned, 5h = hours+minutes, weekly = days+hours.
        pill.update_single("SAMPLE", _fake_data(used5=100.0, usedw=68.0, banked=2,
                                               five_reset=5790, week_reset=200000))
        assert cell.five_cd_label.text() == "1h 36m"
        assert cell.week_cd_label.text() == "2d 7h"
        assert cell.bank_label.text() == "B2"
    finally:
        try:
            pill.close_pill()
        except Exception:
            pass


def test_invalid_hwnd_never_touches_win32():
    # Stale/offscreen handles (e.g. Qt offscreen winId()=1) must be refused
    # BEFORE any SetParent/SetWindowPos call — never hijack another window.
    from ui import windows_desktop_host as desk
    assert desk._is_valid_hwnd(0) is False
    assert desk._is_valid_hwnd(1) is False
    assert desk.attach_widget_to_desktop(1) == (False, "invalid-hwnd")
    assert desk.detach_widget_from_desktop(1) is False
    assert desk.lower_to_bottom(1) is False
    assert desk.set_topmost(1, True) is False
    assert desk.is_attached_to_desktop(1) is False


def test_no_geometry_restore_on_release():
    _make_app()
    from ui.floating_pill import FloatingQuotaPill
    pill = FloatingQuotaPill()
    try:
        # Unlock, simulate press+move+release bookkeeping: release must only
        # persist, never call move/setGeometry (no snap-back path exists).
        moves = []
        orig_move = pill.move
        pill.move = lambda *a: moves.append(a)  # noqa: E731
        try:
            pill.set_locked(False)
            pill._press_global = pill.pos()
            pill._moved_far = True
            from PyQt6.QtCore import QEvent
            from PyQt6.QtGui import QMouseEvent
            from PyQt6.QtCore import Qt, QPointF
            ev = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(0, 0),
                             QPointF(0, 0), Qt.MouseButton.LeftButton,
                             Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            pill.mouseReleaseEvent(ev)
        finally:
            pill.move = orig_move
        assert moves == [], f"release must not move widget, got {moves}"
        assert not hasattr(pill, "_compact_geometry")
    finally:
        try:
            pill.close_pill()
        except Exception:
            pass


_TESTS = [
    test_full_display_names,
    test_grid_order_and_no_short_labels,
    test_expansion_machinery_removed,
    test_no_widget_data_timer_and_no_network,
    test_cells_render_full_form,
    test_invalid_hwnd_never_touches_win32,
    test_no_geometry_restore_on_release,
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
