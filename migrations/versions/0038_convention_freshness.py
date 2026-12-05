"""control-table freshness columns on an ETL-tool convention

Revision ID: 0038_convention_freshness
Revises: 0037_finder_search
Create Date: 2026-12-04

Some ETL tools keep the load time in a separate control/audit table, not on the table itself. The
convention (ETL tool) now declares that table's begin/end timestamp COLUMN names; the SQL to read
it is supplied per monitor (monitor.alert_policy.freshness). Adds:
* metadata_convention.freshness — {begin_column, end_column} (nullable).

Defensive + idempotent (golden rule #2): fresh DB builds the whole schema; otherwise the column is
added only if missing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

from dvp.db import models  # noqa: F401
from dvp.db.base import Base

revision = "0038_convention_freshness"
down_revision = "0037_finder_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    existing = set(insp.get_table_names())
    if "metadata_convention" not in existing:  # fresh DB → whole schema
        Base.metadata.create_all(bind)
        return
    cols = {c["name"] for c in insp.get_columns("metadata_convention")}
    if "freshness" not in cols:
        op.add_column("metadata_convention", sa.Column("freshness", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("metadata_convention", "freshness")
