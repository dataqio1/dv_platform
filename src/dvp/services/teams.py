"""TeamService — super-admin (org admin) management of the teams (groups) in an organization.

A team is the isolation unit; the super admin creates and renames teams org-wide. Each team's own
admin then manages its members, connections, and channels. All operations require MANAGE_ORG.
"""

from __future__ import annotations

from sqlalchemy import func, select

from dvp.core.errors import NotFoundError, ValidationError
from dvp.core.tenancy import Permission, Role, TenantContext
from dvp.db.models import Group, Membership
from dvp.db.session import MetadataStore
from dvp.services import audit


class TeamService:
    def __init__(self, store: MetadataStore) -> None:
        self.store = store

    def list(self, ctx: TenantContext) -> list[dict]:
        ctx.require(Permission.MANAGE_ORG)
        with self.store.session(ctx) as s:
            groups = s.scalars(
                select(Group).where(Group.org_id == ctx.org_id).order_by(Group.name)
            ).all()
            counts = {}
            if groups:
                counts = dict(
                    s.execute(
                        select(Membership.group_id, func.count(Membership.user_id))
                        .where(Membership.group_id.in_([g.id for g in groups]))
                        .group_by(Membership.group_id)
                    ).all()
                )
            return [_dict(g, int(counts.get(g.id, 0))) for g in groups]

    def create(self, ctx: TenantContext, name: str) -> dict:
        ctx.require(Permission.MANAGE_ORG)
        name = (name or "").strip()
        if not name:
            raise ValidationError("team name is required")
        if len(name) > 255:
            raise ValidationError("team name is too long", details={"max": 255})
        with self.store.session(ctx) as s:
            g = Group(org_id=ctx.org_id, name=name)
            s.add(g)
            s.flush()
            # The creating super admin joins as this team's admin, so it's usable immediately and
            # shows up in their workspace switcher.
            s.add(Membership(group_id=g.id, user_id=ctx.user_id, role=Role.GROUP_ADMIN.value))
            audit.record(s, ctx, "team.create", entity_type="group", entity_id=g.id,
                         detail={"name": name})
            return _dict(g, 1)

    def rename(self, ctx: TenantContext, group_id: str, name: str) -> dict:
        ctx.require(Permission.MANAGE_ORG)
        name = (name or "").strip()
        if not name:
            raise ValidationError("team name is required")
        with self.store.session(ctx) as s:
            g = s.scalar(select(Group).where(Group.id == group_id, Group.org_id == ctx.org_id))
            if g is None:
                raise NotFoundError("team not found", details={"id": group_id})
            g.name = name
            audit.record(s, ctx, "team.rename", entity_type="group", entity_id=g.id,
                         detail={"name": name})
            return _dict(g, None)


def _dict(g: Group, members: int | None) -> dict:
    out = {
        "id": g.id, "name": g.name, "description": g.description,
        "created_at": g.created_at.isoformat() if g.created_at else None,
    }
    if members is not None:
        out["members"] = members
    return out
