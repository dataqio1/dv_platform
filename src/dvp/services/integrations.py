"""IntegrationService + RouteService — tenant-configured outbound channels and routing.

Each group owns its own integrations (like connections): config in the DB, secrets in the
SecretStore (never returned to the client). Gated on MANAGE_GROUP; every mutation audited.
"""

from __future__ import annotations

from sqlalchemy import select

from dvp.abstractions.secret_store import SecretStore, secret_path
from dvp.core.errors import NotFoundError, ValidationError
from dvp.core.tenancy import Permission, TenantContext
from dvp.db.base import utcnow
from dvp.db.models import Integration, Monitor, NotificationDelivery, NotificationRoute
from dvp.db.session import MetadataStore
from dvp.integrations import specs
from dvp.integrations.providers import build_channel_provider
from dvp.services import audit

_EVENTS = ("incident_opened",)
_UNSET = object()  # sentinel: distinguish "field omitted from PATCH" from "explicitly cleared"


def _clean_dimensions(dimensions) -> list:  # noqa: ANN001
    """Validate + normalize a route's pillar scope. None/[] both mean 'all pillars' → []."""
    if not dimensions:
        return []
    bad = [d for d in dimensions if d not in specs.KNOWN_DIMENSIONS]
    if bad:
        raise ValidationError(
            "unknown dimension", details={"dimensions": bad, "allowed": list(specs.KNOWN_DIMENSIONS)}
        )
    return list(dict.fromkeys(dimensions))  # dedupe, keep order


def _clean_quiet_hours(quiet) -> dict:  # noqa: ANN001
    """Validate a quiet-hours spec. Empty → {} (always on). Both start and end must be HH:MM."""
    if not quiet:
        return {}
    start, end = specs._parse_hhmm(quiet.get("start")), specs._parse_hhmm(quiet.get("end"))
    if start is None or end is None:
        raise ValidationError(
            "quiet_hours needs valid HH:MM start and end", details={"quiet_hours": quiet}
        )
    out: dict = {"start": quiet["start"], "end": quiet["end"]}
    if quiet.get("tz"):
        out["tz"] = quiet["tz"]
    if quiet.get("days"):
        days = [int(d) for d in quiet["days"]]
        if any(d < 0 or d > 6 for d in days):
            raise ValidationError("quiet_hours.days must be 0..6 (Mon=0)", details={"days": days})
        out["days"] = days
    return out


class IntegrationService:
    def __init__(self, store: MetadataStore, secrets: SecretStore, settings=None, notifier=None) -> None:  # noqa: ANN001
        self.store = store
        self.secrets = secrets
        self.settings = settings
        self.notifier = notifier

    # ----------------------------- read -----------------------------
    def list(self, ctx: TenantContext, category: str | None = None) -> list[dict]:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            q = select(Integration).where(Integration.group_id == ctx.group_id)
            if category is not None:
                q = q.where(Integration.category == category)
            rows = s.scalars(q.order_by(Integration.name)).all()
            return [_dict(r) for r in rows]

    def deliveries(self, ctx: TenantContext, integration_id: str, limit: int = 20) -> list[dict]:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            rows = s.scalars(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.group_id == ctx.group_id,
                    NotificationDelivery.integration_id == integration_id,
                )
                .order_by(NotificationDelivery.ts.desc())
                .limit(limit)
            ).all()
            return [_delivery_dict(r) for r in rows]

    # ----------------------------- write -----------------------------
    def create(
        self, ctx: TenantContext, *, provider: str, name: str, values: dict, enabled: bool = True
    ) -> dict:
        ctx.require(Permission.MANAGE_GROUP)
        if not specs.known_provider(provider):
            raise ValidationError("unknown provider", details={"provider": provider})
        if not (name or "").strip():
            raise ValidationError("name is required")
        config, secret = _split(provider, values or {})
        with self.store.session(ctx) as s:
            integ = Integration(
                org_id=ctx.org_id, group_id=ctx.group_id, category=specs.provider_category(provider),
                provider=provider, name=name.strip(), enabled=enabled, config=config,
                status="active" if secret or config else "unconfigured", created_by=ctx.user_id,
            )
            s.add(integ)
            s.flush()
            if secret:
                ref = secret_path(ctx, integ.id)
                self.secrets.put(ctx, ref, secret)
                integ.secret_ref = ref
            audit.record(s, ctx, "integration.create", entity_type="integration", entity_id=integ.id,
                         detail={"provider": provider, "name": integ.name})
            return _dict(integ)

    def update(self, ctx: TenantContext, integration_id: str, *, name=None, enabled=None, values=None) -> dict:  # noqa: ANN001
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            integ = self._load(s, ctx, integration_id)
            if name is not None:
                integ.name = name.strip()
            if enabled is not None:
                integ.enabled = bool(enabled)
            if values:
                config, secret = _split(integ.provider, values)
                integ.config = {**(integ.config or {}), **config}
                if secret:  # only overwrite secret fields that were actually provided
                    ref = integ.secret_ref or secret_path(ctx, integ.id)
                    existing = self.secrets.get(ctx, ref) if integ.secret_ref else {}
                    self.secrets.put(ctx, ref, {**existing, **secret})
                    integ.secret_ref = ref
            audit.record(s, ctx, "integration.update", entity_type="integration", entity_id=integ.id)
            return _dict(integ)

    def delete(self, ctx: TenantContext, integration_id: str) -> None:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            integ = self._load(s, ctx, integration_id)
            for route in s.scalars(
                select(NotificationRoute).where(
                    NotificationRoute.group_id == ctx.group_id,
                    NotificationRoute.integration_id == integration_id,
                )
            ).all():
                s.delete(route)
            for d in s.scalars(
                select(NotificationDelivery).where(
                    NotificationDelivery.group_id == ctx.group_id,
                    NotificationDelivery.integration_id == integration_id,
                )
            ).all():
                s.delete(d)
            if integ.secret_ref:
                try:
                    self.secrets.delete(ctx, integ.secret_ref)
                except Exception:  # noqa: BLE001 - best-effort secret cleanup
                    pass
            audit.record(s, ctx, "integration.delete", entity_type="integration", entity_id=integration_id)
            s.delete(integ)

    def test(self, ctx: TenantContext, integration_id: str) -> dict:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            integ = self._load(s, ctx, integration_id)
            secret = self.secrets.get(ctx, integ.secret_ref) if integ.secret_ref else None
            local = bool(self.settings.is_local) if self.settings else True
            try:
                if integ.category in ("job_source", "bi_source"):
                    # Inbound source: "test" = reach it and report what we discovered.
                    ok, detail = _test_source(integ.provider, integ.config, secret)
                elif integ.category == "copilot":
                    ok, detail = _test_copilot(integ.provider, integ.config, secret)
                else:
                    provider = build_channel_provider(
                        integ.provider, integ.config, secret, local=local, notifier=self.notifier
                    )
                    res = provider.send(
                        "DV Platform test notification",
                        f"This is a test from the '{integ.name}' {integ.provider} integration.",
                    )
                    ok, detail = res.ok, res.detail
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"provider error: {exc}"
            s.add(NotificationDelivery(
                org_id=ctx.org_id, group_id=ctx.group_id, integration_id=integ.id, event="test",
                entity_type="test", entity_id=None, status="sent" if ok else "failed",
                detail={"detail": detail}, ts=utcnow(),
            ))
            integ.last_delivery_at = utcnow()
            integ.status = "active" if ok else "error"
            integ.last_error = None if ok else detail
            audit.record(s, ctx, "integration.test", entity_type="integration", entity_id=integ.id,
                         detail={"ok": ok, "detail": detail})
            return {"ok": ok, "detail": detail}

    def discover_boxes(self, ctx: TenantContext, integration_id: str, table_ref: str | None = None) -> dict:
        """Boxes a job source exposes (name, latest status, dependencies), with an optional
        auto-match suggestion for `table_ref` so the monitor editor can pre-fill the box. READ so
        editors building monitors can use it, not just admins."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            integ = s.scalar(
                select(Integration).where(
                    Integration.id == integration_id, Integration.group_id == ctx.group_id
                )
            )
            if integ is None or integ.category != "job_source":
                raise NotFoundError("job source not found", details={"id": integration_id})
            secret = self.secrets.get(ctx, integ.secret_ref) if (integ.secret_ref and self.secrets) else None
        from dvp.jobs import autosys

        boxes = autosys.list_boxes(integ.config or {}, secret)
        names = [b.name for b in boxes]
        return {
            "boxes": [b.as_dict() for b in boxes],
            "suggested": autosys.suggest_box(names, table_ref) if table_ref else None,
        }

    def discover_dashboards(self, ctx: TenantContext, integration_id: str) -> dict:
        """Dashboards a Tableau BI source exposes (name, workbook, latest extract-refresh status),
        with the failed ones flagged. READ so anyone building observability can see them."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            integ = s.scalar(
                select(Integration).where(
                    Integration.id == integration_id, Integration.group_id == ctx.group_id
                )
            )
            if integ is None or integ.category != "bi_source":
                raise NotFoundError("BI source not found", details={"id": integration_id})
            secret = self.secrets.get(ctx, integ.secret_ref) if (integ.secret_ref and self.secrets) else None
        from dvp.bi import tableau

        dashboards = tableau.list_dashboards(integ.config or {}, secret)
        return {
            "dashboards": [d.as_dict() for d in dashboards],
            "failed": [d.name for d in tableau.stale_or_failed(dashboards)],
        }

    def impacted_dashboards(self, ctx: TenantContext, table_ref: str) -> dict:
        """Across every BI source, the dashboards that consume `table_ref` — the blast radius of a
        data problem on that table (each tagged with its source + latest refresh status)."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            sources = s.scalars(
                select(Integration).where(
                    Integration.group_id == ctx.group_id, Integration.category == "bi_source"
                )
            ).all()
            resolved = [(i, self.secrets.get(ctx, i.secret_ref) if (i.secret_ref and self.secrets) else None)
                        for i in sources]
        from dvp.bi import tableau

        out = []
        for integ, secret in resolved:
            try:
                matched = tableau.dashboards_for_table(
                    tableau.list_dashboards(integ.config or {}, secret), table_ref
                )
            except Exception:  # noqa: BLE001 - one unreachable source shouldn't break the view
                continue
            for d in matched:
                out.append({"source": integ.name, **d.as_dict()})
        return {
            "table_ref": table_ref,
            "dashboards": out,
            "failed": [d["name"] for d in out if d.get("status") == "failure"],
        }

    def check_bi_refreshes(self, ctx: TenantContext) -> dict:
        """Poll every Tableau BI source and open an incident for each dashboard whose latest extract
        refresh FAILED (deduped per dashboard); resolve it when the dashboard refreshes again. Run
        by the scheduler so a failed extract pages the team (via the normal incident → alert routing)
        without needing a monitor run. Best-effort — one unreachable source doesn't stop the rest."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            sources = [
                (i.id, i.name, dict(i.config or {}), i.secret_ref)
                for i in s.scalars(
                    select(Integration).where(
                        Integration.group_id == ctx.group_id,
                        Integration.category == "bi_source",
                        Integration.enabled,
                    )
                ).all()
            ]
        from dvp.bi import tableau
        from dvp.observability.incidents import IncidentService

        inc = IncidentService(self.store)
        opened = resolved = 0
        for iid, name, config, secret_ref in sources:
            secret = self.secrets.get(ctx, secret_ref) if (secret_ref and self.secrets) else None
            try:
                dashboards = tableau.list_dashboards(config, secret)
            except Exception:  # noqa: BLE001
                continue
            for d in dashboards:
                key = f"tableau:{iid}:{d.name}"
                if d.status == tableau.FAILURE:
                    inc.open_or_update(
                        ctx, monitor_id=None, dedup_key=key, kind="bi_refresh", dimension="bi",
                        severity="critical",
                        summary=f"Tableau dashboard '{d.name}' extract refresh failed",
                        evidence={"source": name, "workbook": d.workbook,
                                  "last_refresh_at": d.last_refresh_at},
                    )
                    opened += 1
                elif d.status == tableau.SUCCESS:
                    resolved += inc.resolve_by_key(ctx, key)
        return {"opened": opened, "resolved": resolved}

    def _source_cfg(self, ctx: TenantContext, integration_id: str, category: str) -> tuple[dict, dict | None]:
        with self.store.session(ctx) as s:
            integ = s.scalar(
                select(Integration).where(
                    Integration.id == integration_id, Integration.group_id == ctx.group_id,
                    Integration.category == category,
                )
            )
            if integ is None:
                raise NotFoundError(f"{category} not found", details={"id": integration_id})
            secret = self.secrets.get(ctx, integ.secret_ref) if (integ.secret_ref and self.secrets) else None
        return (integ.config or {}, secret)

    def autosys_graph(self, ctx: TenantContext, integration_id: str, root: str, day: str,
                      depth: int = 2) -> dict:
        """The dependency neighborhood around `root` (ancestors + descendants) with each box's status
        + last execution ON `day` (YYYY-MM-DD) — for the job-graph tree."""
        ctx.require(Permission.READ)
        config, secret = self._source_cfg(ctx, integration_id, "job_source")
        from dvp.jobs import autosys

        boxes = autosys.list_boxes(config, secret)
        runs = autosys.job_runs(config, secret)
        graph = autosys.box_graph(boxes, root, depth=depth)
        nodes = []
        for n in graph["nodes"]:
            nodes.append({**n, "day": autosys.day_status(runs, n["name"], day)})
        return {"root": root, "day": day, "depth": depth, "truncated": graph["truncated"],
                "nodes": nodes, "edges": graph["edges"]}

    def autosys_history(self, ctx: TenantContext, integration_id: str, root: str,
                        since: str | None = None, until: str | None = None, depth: int = 2) -> dict:
        """Per-box daily run history (status + completion time) across the neighborhood of `root` —
        for the failure heatmap and completion-time-drift chart."""
        ctx.require(Permission.READ)
        config, secret = self._source_cfg(ctx, integration_id, "job_source")
        from dvp.jobs import autosys

        boxes = autosys.list_boxes(config, secret)
        runs = autosys.job_runs(config, secret)
        names = [n["name"] for n in autosys.box_graph(boxes, root, depth=depth)["nodes"]]
        hist = autosys.box_history(runs, names, since, until)
        return {"root": root, "since": since, "until": until,
                "boxes": [{"name": n, "series": hist.get(n, [])} for n in names]}

    def _load(self, s, ctx: TenantContext, integration_id: str) -> Integration:  # noqa: ANN001
        integ = s.scalar(
            select(Integration).where(
                Integration.id == integration_id, Integration.group_id == ctx.group_id
            )
        )
        if integ is None:
            raise NotFoundError("integration not found", details={"id": integration_id})
        return integ


class RouteService:
    def __init__(self, store: MetadataStore) -> None:
        self.store = store

    def list(self, ctx: TenantContext) -> list[dict]:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            rows = s.scalars(
                select(NotificationRoute).where(NotificationRoute.group_id == ctx.group_id)
            ).all()
            return [_route_dict(r) for r in rows]

    def create(
        self, ctx: TenantContext, *, event: str, min_severity: str, integration_id: str,
        enabled: bool = True, monitor_id: str | None = None, dimensions=None, quiet_hours=None,  # noqa: ANN001
    ) -> dict:
        ctx.require(Permission.MANAGE_GROUP)
        if event not in _EVENTS:
            raise ValidationError("unknown event", details={"event": event, "allowed": list(_EVENTS)})
        if min_severity not in specs.SEVERITY_ORDER:
            raise ValidationError("unknown severity", details={"min_severity": min_severity})
        dims = _clean_dimensions(dimensions)
        quiet = _clean_quiet_hours(quiet_hours)
        with self.store.session(ctx) as s:
            integ = s.scalar(
                select(Integration).where(
                    Integration.id == integration_id, Integration.group_id == ctx.group_id
                )
            )
            if integ is None:
                raise ValidationError("integration not found", details={"integration_id": integration_id})
            if monitor_id is not None:
                self._check_monitor(s, ctx, monitor_id)
            r = NotificationRoute(
                org_id=ctx.org_id, group_id=ctx.group_id, event=event, min_severity=min_severity,
                integration_id=integration_id, enabled=enabled, created_by=ctx.user_id,
                monitor_id=monitor_id, dimensions=dims, quiet_hours=quiet,
            )
            s.add(r)
            s.flush()
            audit.record(s, ctx, "route.create", entity_type="notification_route", entity_id=r.id,
                         detail={"event": event, "integration_id": integration_id,
                                 "monitor_id": monitor_id, "dimensions": dims})
            return _route_dict(r)

    def update(
        self, ctx: TenantContext, route_id: str, *, min_severity=None, enabled=None,  # noqa: ANN001
        monitor_id=_UNSET, dimensions=_UNSET, quiet_hours=_UNSET,
    ) -> dict:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            r = s.scalar(
                select(NotificationRoute).where(
                    NotificationRoute.id == route_id, NotificationRoute.group_id == ctx.group_id
                )
            )
            if r is None:
                raise NotFoundError("route not found", details={"id": route_id})
            if min_severity is not None:
                if min_severity not in specs.SEVERITY_ORDER:
                    raise ValidationError("unknown severity", details={"min_severity": min_severity})
                r.min_severity = min_severity
            if enabled is not None:
                r.enabled = bool(enabled)
            if monitor_id is not _UNSET:
                if monitor_id is not None:
                    self._check_monitor(s, ctx, monitor_id)
                r.monitor_id = monitor_id
            if dimensions is not _UNSET:
                r.dimensions = _clean_dimensions(dimensions)
            if quiet_hours is not _UNSET:
                r.quiet_hours = _clean_quiet_hours(quiet_hours)
            audit.record(s, ctx, "route.update", entity_type="notification_route", entity_id=r.id)
            return _route_dict(r)

    @staticmethod
    def _check_monitor(s, ctx: TenantContext, monitor_id: str) -> None:  # noqa: ANN001
        m = s.scalar(
            select(Monitor).where(Monitor.id == monitor_id, Monitor.group_id == ctx.group_id)
        )
        if m is None:
            raise ValidationError("monitor not found", details={"monitor_id": monitor_id})

    def delete(self, ctx: TenantContext, route_id: str) -> None:
        ctx.require(Permission.MANAGE_GROUP)
        with self.store.session(ctx) as s:
            r = s.scalar(
                select(NotificationRoute).where(
                    NotificationRoute.id == route_id, NotificationRoute.group_id == ctx.group_id
                )
            )
            if r is None:
                raise NotFoundError("route not found", details={"id": route_id})
            audit.record(s, ctx, "route.delete", entity_type="notification_route", entity_id=route_id)
            s.delete(r)


def _test_source(provider: str, config: dict, secret: dict | None) -> tuple[bool, str]:
    """Connectivity check for an inbound signal source (Autosys job source, Tableau BI source)."""
    if provider == "autosys":
        from dvp.jobs import autosys

        return autosys.test_connection(config or {}, secret)
    if provider == "tableau":
        from dvp.bi import tableau

        return tableau.test_connection(config or {}, secret)
    return False, f"unknown source provider: {provider}"


def _test_copilot(provider: str, config: dict, secret: dict | None) -> tuple[bool, str]:
    """Connectivity check for a copilot LLM: a tiny completion confirms the key + model work."""
    from dvp.copilot.providers import build_provider

    try:
        res = build_provider(provider, config or {}, secret).complete(
            [{"role": "user", "content": "Reply with the single word: ok"}], []
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return (bool(res.content), f"model responded: {(res.content or '').strip()[:60]}")


def _split(provider: str, values: dict) -> tuple[dict, dict]:
    """Partition raw form values into non-secret config and secret material."""
    secret_keys = specs.secret_field_keys(provider)
    config, secret = {}, {}
    for k, v in (values or {}).items():
        if v is None or v == "":
            continue
        (secret if k in secret_keys else config)[k] = v
    return config, secret


def _dict(r: Integration) -> dict:
    return {
        "id": r.id,
        "category": r.category,
        "provider": r.provider,
        "name": r.name,
        "enabled": r.enabled,
        "config": r.config or {},
        "has_secret": bool(r.secret_ref),
        "status": r.status,
        "last_delivery_at": r.last_delivery_at.isoformat() if r.last_delivery_at else None,
        "last_error": r.last_error,
    }


def _route_dict(r: NotificationRoute) -> dict:
    return {
        "id": r.id,
        "event": r.event,
        "min_severity": r.min_severity,
        "integration_id": r.integration_id,
        "enabled": r.enabled,
        "monitor_id": r.monitor_id,
        "dimensions": r.dimensions or [],
        "quiet_hours": r.quiet_hours or {},
    }


def _delivery_dict(r: NotificationDelivery) -> dict:
    return {
        "id": r.id,
        "integration_id": r.integration_id,
        "event": r.event,
        "entity_type": r.entity_type,
        "entity_id": r.entity_id,
        "status": r.status,
        "detail": r.detail or {},
        "ts": r.ts.isoformat() if r.ts else None,
    }
