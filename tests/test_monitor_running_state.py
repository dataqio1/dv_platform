"""The monitor list reports whether a scan is in flight, so the UI can show 'Processing'.

A high-volume first scan takes minutes. The in-flight 'running' marker (table_ref NULL) is the only
reliable signal — last_run_at gets set as each table lands, so a partially-scanned monitor otherwise
reads as 'Needs attention'. Critically, a long-but-progressing run must NOT be reaped: 'crashed' is
judged by last progress (updated_at), not start time. Real shared store, no mocks.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from dvp.db.models import Connection, Monitor, MonitorRun
from dvp.observability.runner import MonitorRunner
from dvp.observability.service import MonitorService


def _monitor_with_marker(container, ctx, *, started_min: float, updated_min: float):
    """Create a monitor + an in-flight 'running' marker whose start/last-progress are N minutes ago."""
    now = datetime.now(UTC)
    with container.metadata.session(ctx) as s:
        conn = Connection(org_id=ctx.org_id, group_id=ctx.group_id, name="c",
                          source_type="inline", coordinates={}, auth_method="none")
        s.add(conn)
        s.flush()
        mon = Monitor(org_id=ctx.org_id, group_id=ctx.group_id, connection_id=conn.id,
                      name="m", scope={"tables": ["T"]})
        s.add(mon)
        s.flush()
        mk = MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mon.id, table_ref=None,
                        status="running", started_at=now - timedelta(minutes=started_min),
                        ruleset_snapshot={"total": 25, "done": 3, "table": "T"})
        s.add(mk)
        s.flush()
        mk.updated_at = now - timedelta(minutes=updated_min)  # simulate last progress bump
        s.flush()
        return mon.id


def _running_in_list(container, ctx, mid: str) -> bool:
    return any(m["id"] == mid and m.get("running") for m in MonitorService(container.metadata).list(ctx))


def test_fresh_scan_is_running(container, ctx):
    mid = _monitor_with_marker(container, ctx, started_min=1, updated_min=0)
    assert _running_in_list(container, ctx, mid)
    active = MonitorRunner(container.metadata, container.secrets).active_runs(ctx)
    assert any(a["monitor_id"] == mid and a["status"] == "running" for a in active)


def test_long_but_progressing_scan_stays_running(container, ctx):
    # Started 25 min ago (well past the old 10-min reaper) but last progress 1 min ago → still ALIVE.
    mid = _monitor_with_marker(container, ctx, started_min=25, updated_min=1)
    assert _running_in_list(container, ctx, mid), "a long, progressing scan must still read as running"
    active = MonitorRunner(container.metadata, container.secrets).active_runs(ctx)
    assert any(a["monitor_id"] == mid and a["status"] == "running" for a in active)


def test_dead_run_is_not_running(container, ctx):
    # No progress for 40 min → a crashed run, not 'Processing'.
    mid = _monitor_with_marker(container, ctx, started_min=40, updated_min=40)
    assert not _running_in_list(container, ctx, mid)
    # active_runs reaps it to 'failed', never a phantom 'running'.
    active = MonitorRunner(container.metadata, container.secrets).active_runs(ctx)
    assert not any(a["monitor_id"] == mid and a["status"] == "running" for a in active)


def test_completed_monitor_is_not_running(container, ctx):
    # A monitor whose run finished leaves no marker → not running.
    now = datetime.now(UTC)
    with container.metadata.session(ctx) as s:
        conn = Connection(org_id=ctx.org_id, group_id=ctx.group_id, name="c2",
                          source_type="inline", coordinates={}, auth_method="none")
        s.add(conn)
        s.flush()
        mon = Monitor(org_id=ctx.org_id, group_id=ctx.group_id, connection_id=conn.id, name="done", scope={})
        s.add(mon)
        s.flush()
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mon.id,
                         table_ref="DW.S.T", status="succeeded", started_at=now, finished_at=now))
        s.flush()
        mid = mon.id
    assert not _running_in_list(container, ctx, mid)
