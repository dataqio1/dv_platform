"""Enterprise-wide org policy: only the super admin (ORG_ADMIN) sets org-wide user authentication;
it's org-scoped (shared across teams, isolated across orgs) and readable by members. No mocks.
"""

from __future__ import annotations

import pytest

from dvp.core.errors import PermissionDeniedError
from dvp.core.tenancy import Role, TenantContext
from dvp.services.org_policy import OrgPolicyService

API = "/api/v1"


def _super(ctx) -> TenantContext:
    return TenantContext.build(ctx.org_id, ctx.group_id, ctx.user_id, Role.ORG_ADMIN)


def test_super_admin_sets_org_wide_auth(container, ctx):
    svc = OrgPolicyService(container.metadata)
    out = svc.set(_super(ctx), "auth", {
        "mode": "sso", "require_mfa": True, "session_ttl_minutes": 480,
        "sso": {"provider": "azure", "tenant_id": "t-1", "client_id": "c-1"},
    })
    assert out["value"]["mode"] == "sso"
    # readable by an ordinary member of the org (login flow / UI need it)
    got = svc.get(ctx, "auth")
    assert got["value"]["require_mfa"] is True and got["value"]["sso"]["provider"] == "azure"


def test_group_admin_cannot_set_org_policy(container, ctx):
    # ctx is a group admin (no MANAGE_ORG) — enterprise auth is the super admin's to set.
    with pytest.raises(PermissionDeniedError):
        OrgPolicyService(container.metadata).set(ctx, "auth", {"mode": "password"})


def test_org_policy_isolated_across_orgs(container, ctx, other_group_ctx):
    OrgPolicyService(container.metadata).set(_super(ctx), "auth", {"mode": "ldap"})
    # other_group_ctx is a different organization → cannot see org A's policy
    assert OrgPolicyService(container.metadata).get(other_group_ctx, "auth")["value"] == {}


def test_org_policy_shared_across_teams_in_same_org(container, ctx):
    # A second team in the SAME org sees the same enterprise auth policy (keyed by org, not team).
    from dvp.db.models import Group, Membership, User
    from dvp.services.tenancy import resolve_context

    OrgPolicyService(container.metadata).set(_super(ctx), "auth", {"mode": "sso"})
    with container.metadata.session() as s:
        g = Group(org_id=ctx.org_id, name="Team 2")
        s.add(g)
        s.flush()
        u = User(email="t2@example.com", display_name="T2")
        s.add(u)
        s.flush()
        s.add(Membership(group_id=g.id, user_id=u.id, role=Role.GROUP_ADMIN.value))
        s.flush()
        ids = (g.id, u.id)
    ctx2 = resolve_context(container.metadata, user_id=ids[1], org_id=ctx.org_id, group_id=ids[0])
    assert OrgPolicyService(container.metadata).get(ctx2, "auth")["value"]["mode"] == "sso"


def test_api_blocks_non_super_admin(client):
    # The local API user is a group admin → PUT /org/auth is forbidden; GET is allowed.
    assert client.get(f"{API}/org/auth").status_code == 200
    assert client.put(f"{API}/org/auth", json={"value": {"mode": "sso"}}).status_code == 403
