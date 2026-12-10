"""Audit at two levels: a team sees only its own trail; the super admin (ORG_ADMIN) sees every
team in the org, each entry tagged by team. A group admin cannot read the org-wide trail. No mocks.
"""

from __future__ import annotations

import pytest

from dvp.core.errors import PermissionDeniedError
from dvp.core.tenancy import Role, TenantContext
from dvp.services import audit
from dvp.services.teams import TeamService

API = "/api/v1"


def _super(ctx) -> TenantContext:
    return TenantContext.build(ctx.org_id, ctx.group_id, ctx.user_id, Role.ORG_ADMIN)


def test_org_audit_spans_all_teams(container, ctx):
    # Creating a second team writes an audit row in the org; the super admin's org audit sees it.
    admin = _super(ctx)
    team = TeamService(container.metadata).create(admin, "Finance-DW")
    entries = audit.list_entries_org(container.metadata, admin, limit=50)
    created = [e for e in entries if e["action"] == "team.create"]
    assert created, entries
    assert created[0]["entity_id"] == team["id"]
    assert created[0]["team"] is not None  # each org entry is tagged by its team


def test_tenant_audit_stays_scoped_to_the_team(container, ctx, other_group_ctx):
    # An action in org A's team must not appear in a DIFFERENT org's team trail.
    TeamService(container.metadata).create(_super(ctx), "Risk")
    other = audit.list_entries(container.metadata, other_group_ctx, limit=50)
    assert all(e["action"] != "team.create" for e in other)


def test_group_admin_cannot_read_org_audit(container, ctx):
    with pytest.raises(PermissionDeniedError):
        audit.list_entries_org(container.metadata, ctx, limit=10)  # ctx is only a group admin


def test_api_blocks_non_super_admin_org_audit(client):
    # group-level audit is allowed; org-wide audit is forbidden for a non-super-admin.
    assert client.get(f"{API}/audit").status_code == 200
    assert client.get(f"{API}/org/audit").status_code == 403
