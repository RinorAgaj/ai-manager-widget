"""Allowance rendering and stale readings in both views."""
from datetime import datetime, timezone, timedelta
from core import quota_tracker as quota
from ui.quota_widget import QuotaCardWidget
from ui.floating_pill import _ProfileCell


def test_first_failure_renders_unknown_in_both_views(qapp):
    result = quota.ProfileQuotaData('SAMPLE', 'Fixture', '#fff')
    cell, card = _ProfileCell('SAMPLE'), QuotaCardWidget('SAMPLE')
    cell.render(result)
    card.update_data(result)
    assert cell.five_label.text() == '5h N/A'
    assert cell.week_label.text() == 'Weekly N/A'
    assert card.five_h_val.text() == 'N/A' and card.weekly_val.text() == 'N/A'
    cell.close()
    card.close()


def test_relative_reset_countdown_ages():
    result = quota.ProfileQuotaData('SAMPLE', 'Fixture', '#fff')
    result.last_success = datetime.now(timezone.utc) - timedelta(seconds=100)
    result.five_hour_reset_seconds = 1000
    result.has_secondary_window = True
    result.weekly_reset_seconds = 2000
    assert 898 <= result.get_five_hour_reset_seconds() <= 900
    assert 1898 <= result.get_weekly_reset_seconds() <= 1900
