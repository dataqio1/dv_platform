"""per-team granular alert routing: scope a route to a monitor / pillars + quiet hours

Revision ID: 0039_route_scope_quiet_hours
Revises: 0038_convention_freshness
Create Date: 2026-12-05

A notification_route could only match by event + min_severity, so a team's only choice was
"all incidents at/above severity X → this channel". Adds optional narrowing columns so each team
can route specific monitors and/or pillars to specific channels, and mute a channel during a daily
quiet window:
* notification_route.monitor_id  — FK to monitor (nullable; null = any monitor in the group)
* notification_route.dimensions  — JSON list of pillars, [] = any dimension
* notification_route.quiet_hours — JSON {start,end,tz,days}, {} = always on

All default to "match everything", so existing routes behave exactly as before.

Defensive + idempotent (golden rule #2): fresh DB builds the whole schema; otherwise each column
is added only if missing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

from dvp.db import models  # noqa: F401
from dvp.db.base import Base

revision = "0039_route_scope_quiet_hours"
down_revision = "0038_convention_freshness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    existing = set(insp.get_table_names())
    if "notification_route" not in existing:  # fresh DB → whole schema
        Base.metadata.create_all(bind)
        return
    cols = {c["name"] for c in insp.get_columns("notification_route")}
    if "monitor_id" not in cols:
        op.add_column("notification_route", sa.Column("monitor_id", sa.String(length=36), nullable=True))
        op.create_index("ix_notification_route_monitor_id", "notification_route", ["monitor_id"])
    if "dimensions" not in cols:
        op.add_column("notification_route", sa.Column("dimensions", sa.JSON(), nullable=True))
    if "quiet_hours" not in cols:
        op.add_column("notification_route", sa.Column("quiet_hours", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_index("ix_notification_route_monitor_id", table_name="notification_route")
    op.drop_column("notification_route", "quiet_hours")
    op.drop_column("notification_route", "dimensions")
    op.drop_column("notification_route", "monitor_id")
