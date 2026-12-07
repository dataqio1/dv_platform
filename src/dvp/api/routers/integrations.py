"""Outbound integrations admin — tenant notification channels + routing rules.

Channels (email/slack/teams/webhook) and the routes that fire them on events. Per-tenant,
gated on MANAGE_GROUP. Secrets go to the SecretStore and are never returned.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Response, status

from dvp.api.deps import ContainerDep, ContextDep
from dvp.api.schemas import IntegrationCreate, IntegrationUpdate, RouteCreate, RouteUpdate
from dvp.core.api_response import ApiResponse
from dvp.integrations import specs
from dvp.services.integrations import IntegrationService, RouteService

router = APIRouter(prefix="/integrations", tags=["admin"])


def _isvc(container) -> IntegrationService:  # noqa: ANN001
    return IntegrationService(
        container.metadata, container.secrets, container.settings, container.notifier
    )


def _rsvc(container) -> RouteService:  # noqa: ANN001
    return RouteService(container.metadata)


# --- literals first (declared before /{integration_id} patterns) ---
@router.get("/provider-specs")
def provider_specs() -> ApiResponse[dict]:
    """Extensible channel catalog (labels + per-provider fields + which are secret)."""
    return ApiResponse.ok(specs.provider_specs())


@router.get("/routes")
def list_routes(ctx: ContextDep, container: ContainerDep) -> ApiResponse[list[dict]]:
    return ApiResponse.ok(_rsvc(container).list(ctx))


@router.post("/routes", status_code=status.HTTP_201_CREATED)
def create_route(body: RouteCreate, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(
        _rsvc(container).create(
            ctx, event=body.event, min_severity=body.min_severity,
            integration_id=body.integration_id, enabled=body.enabled,
            monitor_id=body.monitor_id, dimensions=body.dimensions, quiet_hours=body.quiet_hours,
        )
    )


@router.patch("/routes/{route_id}")
def update_route(
    route_id: str, body: RouteUpdate, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    # Only forward fields the client actually sent, so a present-but-null clears a filter while an
    # omitted field is left untouched (the service uses a sentinel to tell them apart).
    fs = body.model_fields_set
    kwargs = {k: getattr(body, k) for k in ("min_severity", "enabled", "monitor_id", "dimensions", "quiet_hours") if k in fs}
    return ApiResponse.ok(_rsvc(container).update(ctx, route_id, **kwargs))


@router.delete("/routes/{route_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_route(route_id: str, ctx: ContextDep, container: ContainerDep) -> Response:
    _rsvc(container).delete(ctx, route_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- integrations ---
@router.get("")
def list_integrations(
    ctx: ContextDep, container: ContainerDep,
    category: str | None = Query(default=None, description="channel | job_source"),
) -> ApiResponse[list[dict]]:
    return ApiResponse.ok(_isvc(container).list(ctx, category=category))


@router.get("/{integration_id}/boxes")
def discover_boxes(
    integration_id: str, ctx: ContextDep, container: ContainerDep,
    table_ref: str | None = Query(default=None, description="auto-match a box to this table"),
) -> ApiResponse[dict]:
    """Discover the boxes an Autosys job source exposes (for the freshness box picker)."""
    return ApiResponse.ok(_isvc(container).discover_boxes(ctx, integration_id, table_ref))


@router.get("/{integration_id}/dashboards")
def discover_dashboards(integration_id: str, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Discover the dashboards a Tableau BI source exposes + their extract-refresh status."""
    return ApiResponse.ok(_isvc(container).discover_dashboards(ctx, integration_id))


@router.post("/bi:check-refreshes")
def check_bi_refreshes(ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Poll Tableau now and open/resolve incidents for failed extract refreshes (also runs on the
    scheduler). Returns how many incidents were opened/resolved."""
    return ApiResponse.ok(_isvc(container).check_bi_refreshes(ctx))


@router.get("/{integration_id}/autosys/graph")
def autosys_graph(
    integration_id: str, ctx: ContextDep, container: ContainerDep,
    root: str = Query(description="the box to center the dependency graph on"),
    day: str | None = Query(default=None, description="YYYY-MM-DD (defaults to today, UTC)"),
    depth: int = Query(default=2, ge=1, le=6),
) -> ApiResponse[dict]:
    """Dependency neighborhood (parents + children) of an Autosys box, with each box's status +
    last execution on the chosen day — for the job-graph tree."""
    from datetime import UTC, datetime

    d = day or datetime.now(UTC).date().isoformat()
    return ApiResponse.ok(_isvc(container).autosys_graph(ctx, integration_id, root, d, depth))


@router.get("/{integration_id}/autosys/history")
def autosys_history(
    integration_id: str, ctx: ContextDep, container: ContainerDep,
    root: str = Query(description="center box"),
    since: str | None = Query(default=None), until: str | None = Query(default=None),
    depth: int = Query(default=2, ge=1, le=6),
) -> ApiResponse[dict]:
    """Per-box daily run history across the neighborhood — failures + completion-time drift."""
    return ApiResponse.ok(_isvc(container).autosys_history(ctx, integration_id, root, since, until, depth))


@router.get("/bi/impact")
def impacted_dashboards(
    ctx: ContextDep, container: ContainerDep,
    table_ref: str = Query(description="the table whose downstream dashboards to list"),
) -> ApiResponse[dict]:
    """Dashboards (across all BI sources) that consume a table — its blast radius."""
    return ApiResponse.ok(_isvc(container).impacted_dashboards(ctx, table_ref))


@router.post("", status_code=status.HTTP_201_CREATED)
def create_integration(
    body: IntegrationCreate, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    return ApiResponse.ok(
        _isvc(container).create(ctx, provider=body.provider, name=body.name, values=body.values, enabled=body.enabled)
    )


@router.patch("/{integration_id}")
def update_integration(
    integration_id: str, body: IntegrationUpdate, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    return ApiResponse.ok(
        _isvc(container).update(ctx, integration_id, name=body.name, enabled=body.enabled, values=body.values)
    )


@router.delete("/{integration_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_integration(
    integration_id: str, ctx: ContextDep, container: ContainerDep
) -> Response:
    _isvc(container).delete(ctx, integration_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{integration_id}:test")
def test_integration(
    integration_id: str, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    return ApiResponse.ok(_isvc(container).test(ctx, integration_id))


@router.get("/{integration_id}/deliveries")
def integration_deliveries(
    integration_id: str, ctx: ContextDep, container: ContainerDep,
    limit: int = Query(default=20, ge=1, le=100),
) -> ApiResponse[list[dict]]:
    return ApiResponse.ok(_isvc(container).deliveries(ctx, integration_id, limit))
