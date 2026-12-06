"""OrgPolicyService — enterprise-wide policy set by the org (super) admin.

Distinct from per-team OrgSettingsService: these blobs are keyed by org_id and apply to EVERY team
in the organization. Writes require MANAGE_ORG (the super admin); reads are allowed to any member
of the org (the login flow and UI need to see the auth policy). Secrets are never stored here.
"""

from __future__ import annotations

from sqlalchemy import select

from dvp.core.errors import ValidationError
from dvp.core.tenancy import Permission, TenantContext
from dvp.db.base import utcnow
from dvp.db.models import OrgPolicy
from dvp.db.session import MetadataStore
from dvp.services import audit

# auth = user authentication for the whole org (SSO/MFA/session); identity = org name/branding.
KEYS = ("auth", "identity")


class OrgPolicyService:
    def __init__(self, store: MetadataStore) -> None:
        self.store = store

    def get(self, ctx: TenantContext, key: str) -> dict:
        self._check_key(key)
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            row = self._load(s, ctx, key)
            return {
                "key": key,
                "value": (row.value if row else {}),
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
                "updated_by": row.updated_by if row else None,
            }

    def set(self, ctx: TenantContext, key: str, value: dict) -> dict:
        self._check_key(key)
        ctx.require(Permission.MANAGE_ORG)  # super admin only
        if not isinstance(value, dict):
            raise ValidationError("policy value must be an object", details={"key": key})
        with self.store.session(ctx) as s:
            row = self._load(s, ctx, key)
            if row is None:
                row = OrgPolicy(org_id=ctx.org_id, key=key, value=value, updated_by=ctx.user_id)
                s.add(row)
            else:
                row.value = value
                row.updated_by = ctx.user_id
                row.updated_at = utcnow()
            s.flush()
            audit.record(s, ctx, f"org_policy.{key}.update", entity_type="org_policy", entity_id=row.id)
            return {
                "key": key, "value": row.value,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                "updated_by": row.updated_by,
            }

    @staticmethod
    def _check_key(key: str) -> None:
        if key not in KEYS:
            raise ValidationError("unknown org policy key", details={"key": key, "allowed": KEYS})

    @staticmethod
    def _load(s, ctx: TenantContext, key: str) -> OrgPolicy | None:  # noqa: ANN001
        return s.scalar(select(OrgPolicy).where(OrgPolicy.org_id == ctx.org_id, OrgPolicy.key == key))
