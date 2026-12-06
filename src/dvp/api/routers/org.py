"""Super-admin (org admin) surface: enterprise-wide policy that applies to every team in the org.

Today: user authentication (SSO/MFA/session) and org identity. Writes require MANAGE_ORG; reads are
open to any org member (the login flow and UI need the auth policy). Per-team settings (connections,
channels) live elsewhere and are owned by each team's admin — not here.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, status
from fastapi.responses import PlainTextResponse

from pydantic import BaseModel

from dvp.api.deps import ContainerDep, ContextDep
from dvp.core.api_response import ApiResponse
from dvp.services import audit
from dvp.services.org_policy import OrgPolicyService
from dvp.services.teams import TeamService

router = APIRouter(prefix="/org", tags=["admin"])


class PolicyBody(BaseModel):
    value: dict


class TeamBody(BaseModel):
    name: str


def _svc(container) -> OrgPolicyService:  # noqa: ANN001
    return OrgPolicyService(container.metadata)


def _teams(container) -> TeamService:  # noqa: ANN001
    return TeamService(container.metadata)


@router.get("/auth")
def get_auth(ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Org-wide user authentication policy (SSO / MFA / session) — set by the super admin."""
    return ApiResponse.ok(_svc(container).get(ctx, "auth"))


@router.put("/auth")
def set_auth(body: PolicyBody, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(_svc(container).set(ctx, "auth", body.value))


@router.get("/identity")
def get_identity(ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Org identity / branding that applies across all teams."""
    return ApiResponse.ok(_svc(container).get(ctx, "identity"))


@router.put("/identity")
def set_identity(body: PolicyBody, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(_svc(container).set(ctx, "identity", body.value))


# ----------------------------- teams (super-admin org management) -----------------------------
@router.get("/teams")
def list_teams(ctx: ContextDep, container: ContainerDep) -> ApiResponse[list[dict]]:
    """Every team (group) in the organization, with member counts (super admin only)."""
    return ApiResponse.ok(_teams(container).list(ctx))


@router.post("/teams", status_code=status.HTTP_201_CREATED)
def create_team(body: TeamBody, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(_teams(container).create(ctx, body.name))


@router.patch("/teams/{group_id}")
def rename_team(group_id: str, body: TeamBody, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(_teams(container).rename(ctx, group_id, body.name))


# ----------------------------- org-wide audit (super admin) -----------------------------
@router.get("/audit")
def org_audit(
    ctx: ContextDep, container: ContainerDep,
    entity_type: str | None = None, action: str | None = None, user_id: str | None = None,
    group_id: str | None = Query(default=None, description="narrow to one team"),
    since: str | None = None, until: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> ApiResponse[list[dict]]:
    """Audit trail across every team in the organization (super admin); each entry tagged by team."""
    return ApiResponse.ok(audit.list_entries_org(
        container.metadata, ctx, entity_type=entity_type, action=action, user_id=user_id,
        group_id=group_id, since=since, until=until, limit=limit,
    ))


@router.get("/audit/export", response_class=PlainTextResponse)
def org_audit_export(
    ctx: ContextDep, container: ContainerDep,
    entity_type: str | None = None, action: str | None = None, user_id: str | None = None,
    group_id: str | None = None, since: str | None = None, until: str | None = None,
    limit: int = Query(default=10000, ge=1, le=50000),
) -> PlainTextResponse:
    csv_text = audit.export_csv_org(
        container.metadata, ctx, entity_type=entity_type, action=action, user_id=user_id,
        group_id=group_id, since=since, until=until, limit=limit,
    )
    return PlainTextResponse(csv_text, media_type="text/csv")
