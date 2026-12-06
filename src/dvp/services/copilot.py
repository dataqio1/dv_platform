"""CopilotService — runs the in-app chat for a tenant: pick the team's configured LLM (an
Integration of category 'copilot'), fall back to the built-in local assistant when none is set,
and run the agentic tool loop under the caller's tenant context."""

from __future__ import annotations

from sqlalchemy import select

from dvp.abstractions.factory import Container
from dvp.copilot.agent import run_chat
from dvp.copilot.providers import build_provider
from dvp.core.tenancy import Permission, TenantContext
from dvp.db.models import Integration
from dvp.mcp.server import McpToolRouter


class CopilotService:
    def __init__(self, container: Container) -> None:
        self.container = container

    def _active(self, ctx: TenantContext) -> Integration | None:
        with self.container.metadata.session(ctx) as s:
            return s.scalar(
                select(Integration)
                .where(
                    Integration.group_id == ctx.group_id,
                    Integration.category == "copilot",
                    Integration.enabled,
                )
                .order_by(Integration.created_at.asc())
            )

    def status(self, ctx: TenantContext) -> dict:
        ctx.require(Permission.READ)
        integ = self._active(ctx)
        return {
            "configured": integ is not None,
            "provider": integ.provider if integ else "local",
            "name": integ.name if integ else "Built-in assistant",
        }

    def chat(self, ctx: TenantContext, messages: list[dict]) -> dict:
        """Answer a conversation. `messages` = [{role, content}]. Returns {answer, steps,
        provider, configured}. Never raises on a provider error — it's reported in `answer`."""
        ctx.require(Permission.READ)
        integ = self._active(ctx)
        if integ is not None:
            provider_name = integ.provider
            config = integ.config or {}
            secret = (
                self.container.secrets.get(ctx, integ.secret_ref)
                if (integ.secret_ref and self.container.secrets)
                else None
            )
        else:
            provider_name, config, secret = "local", {}, None

        provider = build_provider(provider_name, config, secret)
        router = McpToolRouter(self.container, ctx)
        try:
            result = run_chat(router, provider, messages)
        except Exception as exc:  # noqa: BLE001 - surface LLM/transport errors as a chat message
            result = {
                "answer": f"The copilot ({provider_name}) could not complete the request: {exc}",
                "steps": [],
            }
        result["provider"] = provider_name
        result["configured"] = integ is not None
        return result
