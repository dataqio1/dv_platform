"""Observability monitor runs in flight show up for the top-bar bell (alongside compares); a stale
marker left by a crashed run is filtered out by age. Exercises the service directly on one store."""

from datetime import UTC, datetime, timedelta

from dvp.db.models import Connection, Monitor, MonitorRun
from dvp.observability.runner import MonitorRunner


def test_active_monitor_runs_lists_inflight_and_filters_stale(container, ctx):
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
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref=None, status="running", started_at=now))                       # in flight
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref=None, status="running", started_at=now - timedelta(hours=1)))  # stale
        s.add(MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=mid,
                         table_ref="DW.G.T", status="succeeded", started_at=now))                  # a real per-table run

    runs = MonitorRunner(container.metadata).active_runs(ctx)
    assert len(runs) == 1, runs                 # only the fresh marker (not stale, not the per-table run)
    assert runs[0]["monitor_id"] == mid
    assert runs[0]["name"] == "My monitor"
