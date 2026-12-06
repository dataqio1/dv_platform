"""enterprise-wide org policy (super-admin): org-level auth/identity, separate from per-team settings

Revision ID: 0040_org_policy
Revises: 0039_route_scope_quiet_hours
Create Date: 2026-12-06

Per-team settings live in org_setting (keyed by group_id). Enterprise-wide policy set by the ORG
(super) admin — user authentication (SSO/MFA/session) and org identity — applies to every team, so
it is stored once per organization. Adds:
* org_policy (org_id, key) unique — JSON value, updated_by.

Defensive + idempotent (golden rule #2): fresh DB builds the whole schema; otherwise the table is
created only if missing.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import inspect

from dvp.db import models  # noqa: F401
from dvp.db.base import Base

revision = "0040_org_policy"
down_revision = "0039_route_scope_quiet_hours"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "org_policy" in set(insp.get_table_names()):
        return
    if "org_setting" not in set(insp.get_table_names()):  # fresh DB → whole schema
        Base.metadata.create_all(bind)
        return
    models.OrgPolicy.__table__.create(bind)


def downgrade() -> None:
    op.drop_table("org_policy")
