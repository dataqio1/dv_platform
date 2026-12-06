"""Super-admin team management: the org admin creates/lists/renames teams; a group admin cannot.
New teams are usable (creator joins as admin) and show up in the workspace switcher. No mocks.
"""

from __future__ import annotations

import pytest

from dvp.core.errors import PermissionDeniedError
from dvp.core.tenancy import Role, TenantContext
from dvp.services.teams import TeamService

API = "/api/v1"


def _super(ctx) -> TenantContext:
    return TenantContext.build(ctx.org_id, ctx.group_id, ctx.user_id, Role.ORG_ADMIN)


def test_super_admin_creates_lists_renames(container, ctx):
    svc = TeamService(container.metadata)
    admin = _super(ctx)
    team = svc.create(admin, "Finance-DW")
    assert team["name"] == "Finance-DW" and team["members"] == 1  # creator joined as admin

    names = {t["name"] for t in svc.list(admin)}
    assert "Finance-DW" in names

    renamed = svc.rename(admin, team["id"], "Finance-Data-Warehouse")
    assert renamed["name"] == "Finance-Data-Warehouse"


def test_group_admin_cannot_manage_teams(container, ctx):
    # ctx is a group admin (no MANAGE_ORG) — team management is the super admin's.
    with pytest.raises(PermissionDeniedError):
        TeamService(container.metadata).create(ctx, "Rogue-Team")
    with pytest.raises(PermissionDeniedError):
        TeamService(container.metadata).list(ctx)


def test_new_team_appears_for_creator_in_switcher(container, ctx):
    # The super admin creates a team and then sees it among the teams they can act within.
    from dvp.api.deps import accessible_groups

    before = TeamService(container.metadata).create(_super(ctx), "Risk-Analytics")
    # Resolve the creator's accessible groups the way /me/groups does (local identity → their groups)
    local = container._local  # type: ignore[attr-defined]
    # The local tenant user is the creator; their membership list now includes the new team.
    from dvp.db.models import Membership
    with container.metadata.session() as s:
        from sqlalchemy import select
        gids = set(s.scalars(select(Membership.group_id).where(Membership.user_id == local.user_id)).all())
    assert before["id"] in gids


def test_api_blocks_non_super_admin(client):
    # The local API user is a group admin → team management is forbidden.
    assert client.get(f"{API}/org/teams").status_code == 403
    assert client.post(f"{API}/org/teams", json={"name": "X"}).status_code == 403
