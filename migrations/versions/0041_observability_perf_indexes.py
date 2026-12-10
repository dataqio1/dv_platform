"""composite indexes for the observability hot read path (many-table monitor load)

Loading a monitor reads, per table, the latest table-level metrics, the latest run, and volume
history. Those filter Metric by (group_id, table_ref, name) ordered by ts, and MonitorRun by
(group_id, monitor_id, table_ref) ordered by started_at. With only single-column indexes each read
was a group-wide scan, so a 25-table monitor did dozens of scans. Two composite indexes turn them
into range scans.

Defensive + idempotent (golden rule): only creates an index if it isn't already present.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import inspect

revision = "0041_observability_perf_indexes"
down_revision = "0040_org_policy"
branch_labels = None
depends_on = None

_INDEXES = [
    ("metric", "ix_metric_grp_table_name_ts", ["group_id", "table_ref", "name", "ts"]),
    ("monitor_run", "ix_monrun_grp_mon_table_started",
     ["group_id", "monitor_id", "table_ref", "started_at"]),
]


def _existing(insp, table: str) -> set[str]:
    if table not in set(insp.get_table_names()):
        return set()
    return {ix["name"] for ix in insp.get_indexes(table)}


def upgrade() -> None:
    insp = inspect(op.get_bind())
    for table, name, cols in _INDEXES:
        if table in set(insp.get_table_names()) and name not in _existing(insp, table):
            op.create_index(name, table, cols)


def downgrade() -> None:
    insp = inspect(op.get_bind())
    for table, name, _cols in _INDEXES:
        if name in _existing(insp, table):
            op.drop_index(name, table_name=table)
