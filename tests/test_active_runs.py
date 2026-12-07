"""Observability monitor runs for the top-bar bell: in-flight markers show with live progress; a
marker left "running" past the reap window (a crashed run) is reaped to "failed" and surfaced
briefly rather than lingering as a phantom. Exercises the service directly on one store."""

from datetime import UTC, datetime, timedelta

from dvp.db.models import Connection, Monitor, MonitorRun
from dvp.observability.runner import MonitorRunner


def test_active_runs_progress_and_reaper(container, ctx):
    now = datetime.now(UTC)
    with container.metadata.session(ctx) as s:
        conn = Connection(org_id=ctx.org_id, group_id=ctx.group_id, name="c",
                          source_type="local", auth_method="none", coordinates={})
        s.add(conn)
        s.flush()
        mon = Monitor(org_id=ctx.org_id, group_id=ctx.group_id, connection_id=conn.id,
                      name="My monitor", scope={})
        s.add(mon)
        s.flush()
        mid = mon.id
        # in flight, with progress
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref=None, status="running", started_at=now,
                         ruleset_snapshot={"total": 10, "done": 3, "table": "ORDERS"}))
        # stale "running" (crashed) → should be reaped to failed
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref=None, status="running", started_at=now - timedelta(hours=1)))
        # a real per-table run — never a bell marker (table_ref set)
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref="DW.G.T", status="succeeded", started_at=now))

    runs = MonitorRunner(container.metadata).active_runs(ctx)
    running = [r for r in runs if r["status"] == "running"]
    failed = [r for r in runs if r["status"] == "failed"]

    assert len(running) == 1 and running[0]["monitor_id"] == mid
    assert running[0]["name"] == "My monitor"
    assert running[0]["progress"] == {"total": 10, "done": 3, "table": "ORDERS"}  # live progress
    assert len(failed) == 1  # the crashed run was reaped and surfaced as failed


def test_reaped_marker_is_persisted_failed(container, ctx):
    # The reaper actually updates the row (so it won't be reaped again / shown forever as running).
    now = datetime.now(UTC)
    with container.metadata.session(ctx) as s:
        conn = Connection(org_id=ctx.org_id, group_id=ctx.group_id, name="c2",
                          source_type="local", auth_method="none", coordinates={})
        s.add(conn); s.flush()
        mon = Monitor(org_id=ctx.org_id, group_id=ctx.group_id, connection_id=conn.id, name="m", scope={})
        s.add(mon); s.flush()
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mon.id,
                         table_ref=None, status="running", started_at=now - timedelta(hours=2)))
        mon_id = mon.id

    MonitorRunner(container.metadata).active_runs(ctx)  # triggers the reaper
    with container.metadata.session(ctx) as s:
        from sqlalchemy import select
        statuses = s.scalars(select(MonitorRun.status).where(MonitorRun.monitor_id == mon_id)).all()
    assert "failed" in statuses and "running" not in statuses
