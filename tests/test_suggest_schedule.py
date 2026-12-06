"""Schedule a monitor from its historical load times: a cron that polls right after the data lands
(and keeps polling until it does), plus the deadline freshness policy that escalates if it never
arrives. Pure function — derived from the observed last-load epochs."""

from datetime import UTC, datetime, timedelta

from dvp.core.cron import is_due
from dvp.observability.alertpolicy import suggest_schedule


def _daily_loads(hh, mm, days=10):
    """`days` daily loads completing ~hh:mm UTC (small jitter)."""
    out = []
    base = datetime(2026, 11, 1, hh, mm, tzinfo=UTC)
    for i in range(days):
        out.append((base + timedelta(days=i, minutes=(i % 5) - 2)).timestamp())
    return out


def test_daily_load_yields_polling_window_and_deadline():
    s = suggest_schedule(_daily_loads(5, 11), poll_minutes=15)
    assert s is not None
    # deadline-mode freshness policy derived from the time-of-day distribution
    assert s["freshness"]["mode"] == "deadline"
    # cron polls every 15 min during the ~5 AM window
    assert s["cron"].startswith("*/15 5"), s["cron"]
    # it actually fires inside the window (e.g. 05:15) and not at an unrelated time (e.g. 14:00)
    assert is_due(s["cron"], datetime(2026, 12, 5, 5, 15, tzinfo=UTC))
    assert not is_due(s["cron"], datetime(2026, 12, 5, 14, 0, tzinfo=UTC))


def test_six_hourly_load_checks_every_six_hours():
    base = datetime(2026, 11, 1, 0, 10, tzinfo=UTC)
    loads = [(base + timedelta(hours=6 * i)).timestamp() for i in range(12)]
    s = suggest_schedule(loads, buffer_minutes=20)
    assert s is not None and s["cron"].endswith("*/6 * * *"), s["cron"]


def test_not_enough_history_returns_none():
    assert suggest_schedule([datetime(2026, 11, 1, 5, tzinfo=UTC).timestamp()]) is None
