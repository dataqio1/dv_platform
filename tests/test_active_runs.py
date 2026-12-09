"""Observability monitor runs for the top-bar bell: in-flight markers show with live progress; a
marker with no PROGRESS for a long while (a crashed run) is reaped to "failed" and surfaced briefly
rather than lingering as a phantom. 'Crashed' is judged by last progress (updated_at), not start
time — a high-volume scan runs for a long time while still bumping its marker, and must stay
"running". Exercises the service directly on one store."""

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
        # in flight, with recent progress
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref=None, status="running", started_at=now,
                         ruleset_snapshot={"total": 10, "done": 3, "table": "ORDERS"}))
        # long-but-progressing: started an hour ago but progressed moments ago → STILL running
        alive = MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                           table_ref=None, status="running", started_at=now - timedelta(hours=1),
                           ruleset_snapshot={"total": 500, "done": 120, "table": "BIG"})
        s.add(alive)
        s.flush()
        alive.updated_at = now - timedelta(minutes=1)
        # stale "running" (crashed): no progress for 40 min → reaped to failed
        dead = MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                          table_ref=None, status="running", started_at=now - timedelta(hours=1))
        s.add(dead)
        s.flush()
        dead.updated_at = now - timedelta(minutes=40)
        # a real per-table run — never a bell marker (table_ref set)
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref="DW.G.T", status="succeeded", started_at=now))

    runs = MonitorRunner(container.metadata).active_runs(ctx)
    running = [r for r in runs if r["status"] == "running"]
    failed = [r for r in runs if r["status"] == "failed"]

    assert len(running) == 2  # the fresh one AND the long-but-progressing one
    assert {r["progress"]["table"] for r in running} == {"ORDERS", "BIG"}
    assert len(failed) == 1  # only the no-progress (crashed) run was reaped


def test_reaped_marker_is_persisted_failed(container, ctx):
    # The reaper actually updates the row (so it won't be reaped again / shown forever as running).
    # Crashed = no progress for a long while → stale updated_at.
    now = datetime.now(UTC)
    with container.metadata.session(ctx) as s:
        conn = Connection(org_id=ctx.org_id, group_id=ctx.group_id, name="c2",
                          source_type="local", auth_method="none", coordinates={})
        s.add(conn); s.flush()
        mon = Monitor(org_id=ctx.org_id, group_id=ctx.group_id, connection_id=conn.id, name="m", scope={})
        s.add(mon); s.flush()
        dead = MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mon.id,
                          table_ref=None, status="running", started_at=now - timedelta(hours=2))
        s.add(dead); s.flush()
        dead.updated_at = now - timedelta(hours=2)
        mon_id = mon.id

    MonitorRunner(container.metadata).active_runs(ctx)  # triggers the reaper
    with container.metadata.session(ctx) as s:
        from sqlalchemy import select
        statuses = s.scalars(select(MonitorRun.status).where(MonitorRun.monitor_id == mon_id)).all()
    assert "failed" in statuses and "running" not in statuses
