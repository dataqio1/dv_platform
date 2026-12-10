"""MonitorRunner — pushdown profiling + rule evaluation for a monitor.

`evaluate_rule` runs one rule's SQL and records its result/metric. `run_monitor`
checks every table in scope (MAX of the watermark, a metadata or COUNT(*) volume,
schema from the catalog) and evaluates every active rule. A full column profile is
`observe_table`, started on its own. This is the engine the scheduler drives.

Works against any connector that implements `execute()` — Snowflake in prod, the
in-memory `local` SQLite connector in dev/tests (no mocks).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import and_, func, or_, select

from dvp.connectors.base import TableRef
from dvp.core.errors import NotFoundError
from dvp.core.logging import get_logger
from dvp.core.tenancy import Permission, TenantContext
from dvp.db.models import Connection, DQRule, Integration, MetadataConvention, Monitor, MonitorRun
from dvp.db.session import MetadataStore
from dvp.observability.evaluator import evaluate
from dvp.observability.freshness_sql import has_batch_token
from dvp.observability.observability_service import ProfilerService, RuleEvaluationService
from dvp.observability.service import RuleService, _rule_dict

_log = get_logger("dvp.observability.runner")

_ACTIVE_STATES = {"enabled", "active"}


def _freshness_source(monitor: Monitor) -> str:
    """How this monitor measures freshness: watermark | file_arrival | auto."""
    from dvp.observability import alertpolicy

    return alertpolicy.freshness_source(getattr(monitor, "alert_policy", None))


class MonitorRunner:
    def __init__(self, store: MetadataStore, secrets=None) -> None:  # noqa: ANN001
        self.store = store
        self.secrets = secrets

    # ----- public -----
    def evaluate_rule(
        self,
        ctx: TenantContext,
        monitor_id: str,
        rule_id: str,
        table_ref: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        ctx.require(Permission.WRITE)
        with self.store.session(ctx) as s:
            rule = RuleService._load_rule(s, ctx, monitor_id, rule_id)
            rule_d = _rule_dict(rule)
            monitor = s.get(Monitor, monitor_id)
            conn_info = self._conn_info(s, monitor)
            conn_info["secret"] = self._secret(ctx, conn_info)
            fqn = table_ref or rule_d.get("table_ref") or self._first_table(conn_info, monitor)
        ev = self._eval(conn_info, fqn, rule_d, now)
        rec = RuleEvaluationService(self.store).record_result(
            ctx,
            monitor_id,
            rule_id,
            {
                "table_ref": fqn,
                "metric_value": ev.metric_value,
                "passed": ev.passed,
                "observed": ev.observed,
                "ts": (now or datetime.now(UTC)).isoformat(),
            },
        )
        return rec

    def run_monitor(
        self,
        ctx: TenantContext,
        monitor_id: str,
        now: datetime | None = None,
        *,
        mode: str = "check",
    ) -> dict:
        ctx.require(Permission.WRITE)
        now = now or datetime.now(UTC)
        with self.store.session(ctx) as s:
            monitor = s.get(Monitor, monitor_id)
            if monitor is None or monitor.group_id != ctx.group_id:
                raise NotFoundError("monitor not found", details={"id": monitor_id})
            # Full column profile (scores Quality) on the first run and at most once a day thereafter;
            # otherwise a cheap check. So a new monitor shows real health immediately (no "Learning")
            # and Quality keeps refreshing daily, without extra config.
            if mode != "full":
                last_full = s.scalar(
                    select(func.max(MonitorRun.started_at)).where(
                        MonitorRun.monitor_id == monitor_id,
                        MonitorRun.group_id == ctx.group_id,
                        MonitorRun.query_shape == "full_profile",
                    )
                )
                if last_full is not None and last_full.tzinfo is None:
                    last_full = last_full.replace(tzinfo=UTC)
                if last_full is None or (now - last_full) >= timedelta(hours=20):
                    mode = "full"
            conn_info = self._conn_info(s, monitor)
            conn_info["secret"] = self._secret(ctx, conn_info)
            tables = monitor.scope.get("tables") or self._list_tables(conn_info)
            rules = s.scalars(
                select(DQRule).where(
                    DQRule.monitor_id == monitor_id,
                    DQRule.group_id == ctx.group_id,
                    DQRule.is_deleted == False,  # noqa: E712
                )
            ).all()
            rule_dicts = [_rule_dict(r) for r in rules]
            database = (
                monitor.scope.get("database") or conn_info["coordinates"].get("database") or ""
            )
            schema = monitor.scope.get("schema") or conn_info["coordinates"].get("schema") or ""
            wm = monitor.watermark_column
            lookback_days, connection_id = monitor.lookback_days, monitor.connection_id
            fsource = _freshness_source(monitor)
            # Freshness config: the ETL-tool (convention) YAML is the source of truth for
            # batch_control (full columns + sql); a monitor-level sql is the older per-monitor
            # custom_sql override. The convention's batch_control wins so a stray monitor-level
            # sql can't shadow it (and send an unsubstituted <batch_ids> to the warehouse).
            monitor_fresh = (monitor.alert_policy or {}).get("freshness") or {}
            conv_fresh: dict = {}
            for cid in (monitor.metadata_convention_ids or []):
                conv = s.get(MetadataConvention, cid)
                if conv and (conv.freshness or {}).get("sql"):
                    conv_fresh = conv.freshness
                    break
            if conv_fresh.get("source") in ("batch_control", "autosys"):
                freshness_cfg = conv_fresh
            elif monitor_fresh.get("source") == "autosys" or monitor_fresh.get("sql"):
                freshness_cfg = monitor_fresh
            else:
                freshness_cfg = conv_fresh
            # Autosys freshness can reference a per-team job source (configured once in Integrations):
            # pull its base_url/boxes/runs + decrypted token so monitors don't repeat URL/token.
            if freshness_cfg.get("source") == "autosys" and freshness_cfg.get("job_source_id"):
                integ = s.get(Integration, freshness_cfg["job_source_id"])
                if integ is not None and integ.group_id == ctx.group_id:
                    sec = (
                        self.secrets.get(ctx, integ.secret_ref)
                        if (integ.secret_ref and self.secrets)
                        else None
                    )
                    # Keep only the monitor's non-null keys so its default None base_url/runs don't
                    # clobber the job source's config.
                    mon_keys = {k: v for k, v in freshness_cfg.items() if v is not None}
                    freshness_cfg = {**(integ.config or {}), **mon_keys}
                    token = (sec or {}).get("api_token") or (sec or {}).get("token")
                    if token:
                        freshness_cfg["token"] = token

        # In-flight marker so the top-bar bell can show observability runs (not just compares).
        # A short-lived row (table_ref=None, status="running") — created now, removed when done.
        marker_id = None
        try:
            marker = MonitorRun(org_id=ctx.org_id, group_id=ctx.group_id, monitor_id=monitor_id,
                                table_ref=None, status="running", started_at=now,
                                ruleset_snapshot={"total": len(tables), "done": 0, "table": None})
            with self.store.session(ctx) as s:
                s.add(marker)
                s.flush()
                marker_id = marker.id
        except Exception:  # noqa: BLE001
            marker_id = None

        summary = {
            "monitor_id": monitor_id,
            "tables": [],
            "rules_evaluated": 0,
            "query_shape": "full_profile" if mode == "full" else "check",
        }
        prof = ProfilerService(self.store, self.secrets)
        backfill_conn = self._connector(conn_info)  # reused for the SCD2 volume history backfill
        for name in tables:
            fqn = ".".join([p for p in (database, schema, name) if p])
            # No explicit watermark? For an SCD2 table the effective_from column IS the load
            # timestamp, so use it automatically → freshness works with zero setup instead of
            # sitting at "Not configured yet".
            wm_table = wm or self._auto_freshness_column(ctx, fqn)
            observation = self._profile(conn_info, database, schema, name, wm_table, mode, fsource)
            # Control-table freshness (the load time lives in a separate table, not this one).
            # Fully YAML-driven: batch_control keys the lookup by batch id and derives last-load +
            # cadence; custom_sql keys by table name. Overrides the on-table watermark/auto result.
            src = (freshness_cfg or {}).get("source")
            fsql = (freshness_cfg or {}).get("sql") or ""
            # Any SQL with a <batch_ids> token IS a batch-control query (it needs the table's batch
            # ids injected), regardless of the `source` label or where the sql was authored — so it
            # never reaches the warehouse unsubstituted.
            batch_col = None
            if src == "batch_control" or has_batch_token(fsql):
                batch_col = freshness_cfg.get("batch_id_column") or self._table_batch_id_column(ctx, fqn)
                self._apply_batch_freshness(backfill_conn, freshness_cfg, database, schema, name, observation, batch_col)
            elif src == "custom_sql":
                self._apply_custom_freshness(backfill_conn, freshness_cfg, database, schema, name, observation)
            elif src == "autosys":
                self._apply_autosys_freshness(freshness_cfg, name, observation)
            prof.record_snapshot(ctx, monitor_id, fqn, observation)
            # First-run SCD2 volume backfill (seed daily history so baseline rules skip Learning).
            # Idempotent + best-effort — a no-op on non-SCD2 tables and after the first seed.
            bref = TableRef(database=database, schema=schema, table=name)
            try:
                prof.backfill_scd2_volume(
                    ctx, monitor_id, fqn, backfill_conn, bref, lookback_days, connection_id,
                )
            except Exception:  # noqa: BLE001
                _log.warning("scd2_volume_backfill_failed", exc_info=True)
            try:
                prof.backfill_scd2_quality(ctx, monitor_id, fqn, backfill_conn, bref, lookback_days)
            except Exception:  # noqa: BLE001
                _log.warning("scd2_quality_backfill_failed", exc_info=True)
            # Batch-control tables: seed per-load-day quality from each day's loaded rows (keyed by
            # batch id) so Quality/Distribution has history like volume/freshness — not one point.
            if batch_col and observation.get("freshness_loads"):
                try:
                    batch_days = {
                        rec["batch_id"]: date.fromisoformat(str(rec["end"])[:10])
                        for rec in observation["freshness_loads"]
                        if rec.get("batch_id") is not None and rec.get("end")
                    }
                    if batch_days:
                        prof.backfill_batch_quality(ctx, monitor_id, fqn, backfill_conn, bref, batch_col, batch_days)
                except Exception:  # noqa: BLE001
                    _log.warning("batch_quality_backfill_failed", exc_info=True)
            rcount = 0
            for rd in rule_dicts:
                # Evaluate suggested rules too, so the panel shows real Pass/Fail instead of
                # "No data" — but record_result only ALERTS for accepted (enabled/active) rules.
                # Only an explicitly disabled rule is skipped entirely.
                if rd["state"] == "disabled":
                    continue
                if rd.get("table_ref") not in (None, fqn):
                    continue
                ev = self._eval(conn_info, fqn, rd, now)
                RuleEvaluationService(self.store).record_result(
                    ctx,
                    monitor_id,
                    rd["id"],
                    {
                        "table_ref": fqn,
                        "metric_value": ev.metric_value,
                        "passed": ev.passed,
                        "observed": ev.observed,
                        "ts": now.isoformat(),
                    },
                )
                rcount += 1
            summary["tables"].append(
                {
                    "table_ref": fqn,
                    "rules_evaluated": rcount,
                    "query_shape": observation.get("query_shape"),
                    "queries": observation.get("queries") or [],
                }
            )
            summary["rules_evaluated"] += rcount
            # Advance the in-flight marker so the bell can show "profiling N/total · <table>".
            if marker_id:
                self._set_marker_progress(ctx, marker_id, done=len(summary["tables"]), total=len(tables), table=name)
        # Done → clear the in-flight marker (a crash leaves it "running"; active_runs reaps it).
        if marker_id:
            try:
                with self.store.session(ctx) as s:
                    m = s.get(MonitorRun, marker_id)
                    if m is not None:
                        s.delete(m)
            except Exception:  # noqa: BLE001
                _log.warning("monitor_run_marker_cleanup_failed", exc_info=True)
        return summary

    def _set_marker_progress(self, ctx, marker_id: str, *, done: int, total: int, table: str | None) -> None:  # noqa: ANN001
        try:
            with self.store.session(ctx) as s:
                m = s.get(MonitorRun, marker_id)
                if m is not None:
                    m.ruleset_snapshot = {"total": total, "done": done, "table": table}
        except Exception:  # noqa: BLE001 - progress is best-effort, never break the run
            pass

    def active_runs(self, ctx: TenantContext) -> list[dict]:
        """Observability monitor runs for the top-bar bell: the short-lived markers written by
        run_monitor, with live progress (done/total/table). A marker still "running" past the reap
        cutoff is a crashed/killed run — it's marked failed (reaper) so it shows as failed, not a
        phantom in-flight run. Recently-failed runs stay briefly so the bell can flash them."""
        ctx.require(Permission.READ)
        now = datetime.now(UTC)
        # "Crashed" is judged by LAST PROGRESS (updated_at), not start time — a high-volume scan can
        # legitimately run far longer than 10 min, and it keeps bumping its marker as each table
        # lands. Only a marker with no progress for a long while is a dead run. (Using started_at
        # here is what wrongly reaped long-but-alive runs, flipping Processing back to Needs
        # attention mid-scan.)
        stale_cutoff = now - timedelta(minutes=30)  # no progress in 30 min → treat as crashed
        fail_cutoff = now - timedelta(minutes=3)    # show a failure for a few minutes, then age out
        with self.store.session(ctx) as s:
            stale = s.scalars(
                select(MonitorRun).where(
                    MonitorRun.group_id == ctx.group_id, MonitorRun.status == "running",
                    MonitorRun.table_ref.is_(None), MonitorRun.updated_at < stale_cutoff,
                )
            ).all()
            for m in stale:
                m.status = "failed"
                m.error = m.error or "run did not complete"
                m.finished_at = now
            s.flush()
            rows = s.execute(
                select(MonitorRun.id, MonitorRun.monitor_id, MonitorRun.started_at,
                       MonitorRun.status, MonitorRun.error, MonitorRun.ruleset_snapshot, Monitor.name)
                .join(Monitor, Monitor.id == MonitorRun.monitor_id)
                .where(
                    MonitorRun.group_id == ctx.group_id,
                    MonitorRun.table_ref.is_(None),
                    or_(
                        MonitorRun.status == "running",  # any still-running (reaped ones are now "failed")
                        and_(MonitorRun.status == "failed", MonitorRun.finished_at >= fail_cutoff),
                    ),
                )
                .order_by(MonitorRun.started_at.asc())
            ).all()
        out = []
        for r in rows:
            snap = r.ruleset_snapshot if isinstance(r.ruleset_snapshot, dict) else {}
            out.append({
                "id": r.id, "monitor_id": r.monitor_id, "name": r.name or "monitor",
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "status": r.status,
                "progress": {"done": snap.get("done"), "total": snap.get("total"), "table": snap.get("table")},
                "error": r.error,
            })
        return out

    # ----- internals -----
    # ----- sample-based rule generation + dry-run (no persistence) -----
    def _sample_rows(self, info: dict, fqn: str, wm: str | None, limit: int):  # noqa: ANN001
        """Pull up to `limit` rows for profiling/dry-run. With a watermark, take the most recent
        rows (the latest batch); otherwise the first N. Works for table / SQL / file sources."""
        connector = self._connector(info)
        database, schema, name = self._split(fqn, info)
        tref = TableRef(database=database, schema=schema, table=name)
        cols = list(connector.get_schema(tref))
        table_sql = connector.sql_ref(tref) if hasattr(connector, "sql_ref") else tref.fqn()
        # Order by the watermark only when THIS table actually has it — a monitor that spans a
        # source table (with a load column) and a curate table (without one) must not fail on the
        # latter; it just samples the first N rows instead.
        wm_here = wm if (wm and any(c.name.lower() == wm.lower() for c in cols)) else None
        order = f' ORDER BY "{wm_here.replace(chr(34), chr(34) * 2)}" DESC' if wm_here else ""
        base = f"SELECT * FROM {table_sql}{order}"
        sample = getattr(connector, "sample_sql", None)
        sql = sample(base, int(limit)) if callable(sample) else f"{base} LIMIT {int(limit)}"
        res = connector.execute(sql)
        rows = [dict(zip(res.columns, r, strict=False)) for r in res.rows]
        return cols, rows, tref

    def suggest_from_sample(self, ctx: TenantContext, monitor_id: str, *,
                            level: int = 2, sample_size: int = 10000) -> dict:
        """Profile a sample (latest watermark batch, else ~sample_size rows) and return SUGGESTED
        rules at the requested detail level (1/2/3). Nothing is saved — the caller reviews first."""
        ctx.require(Permission.WRITE)
        from dvp.observability.autogen import generate_rules
        from dvp.observability.sample_profile import build_profile

        sample_size = max(1, min(int(sample_size), 100000))
        with self.store.session(ctx) as s:
            monitor = s.get(Monitor, monitor_id)
            if monitor is None or monitor.group_id != ctx.group_id:
                raise NotFoundError("monitor not found", details={"id": monitor_id})
            info = self._conn_info(s, monitor)
            info["secret"] = self._secret(ctx, info)
            fqn = self._first_table(info, monitor)
            wm = monitor.watermark_column
        cols, rows, tref = self._sample_rows(info, fqn, wm, sample_size)
        profile = build_profile(tref.table, cols, rows, load_ts_column=wm)
        specs = generate_rules(profile, int(level))
        return {"level": int(level), "sample_size": sample_size, "sampled": len(rows),
                "watermark_used": bool(wm), "table_ref": fqn, "rules": specs}

    def dry_run_rules(self, ctx: TenantContext, monitor_id: str, rules: list[dict], *,
                      sample_size: int = 10000) -> dict:
        """Evaluate rule specs against the same sample WITHOUT persisting — pass/fail + examples."""
        ctx.require(Permission.READ)
        from dvp.observability.sample_profile import evaluate_rule_on_rows

        sample_size = max(1, min(int(sample_size), 100000))
        with self.store.session(ctx) as s:
            monitor = s.get(Monitor, monitor_id)
            if monitor is None or monitor.group_id != ctx.group_id:
                raise NotFoundError("monitor not found", details={"id": monitor_id})
            info = self._conn_info(s, monitor)
            info["secret"] = self._secret(ctx, info)
            fqn = self._first_table(info, monitor)
            wm = monitor.watermark_column
        _cols, rows, _tref = self._sample_rows(info, fqn, wm, sample_size)
        return {"sampled": len(rows), "watermark_used": bool(wm), "table_ref": fqn,
                "results": [evaluate_rule_on_rows(r, rows) for r in rules]}

    def generate_pack(self, ctx: TenantContext, monitor_id: str, *, tables: list[str] | None = None,
                      sample_size: int = 1000, level: int = 2) -> dict:
        """For each selected table in the monitor, profile a SAMPLE of the last batch (never a full
        scan) and build a suggested rule pack: column DQ rules (from the profile) + the SCD2
        load-aware rules when the table's resolved metadata is SCD2. Each spec is dry-run against the
        same sample so the user sees pass/fail before accepting. Nothing is persisted here — the
        endpoint creates them as state='suggested', origin='system'. `tables` (names, not FQNs)
        selects a subset; None = every table in scope."""
        ctx.require(Permission.WRITE)
        from dvp.observability.autogen import generate_rules
        from dvp.observability.sample_profile import build_profile, evaluate_rule_on_rows
        from dvp.services.table_metadata import build_scd2_rule_pack

        sample_size = max(1, min(int(sample_size), 100000))
        with self.store.session(ctx) as s:
            monitor = s.get(Monitor, monitor_id)
            if monitor is None or monitor.group_id != ctx.group_id:
                raise NotFoundError("monitor not found", details={"id": monitor_id})
            info = self._conn_info(s, monitor)
            info["secret"] = self._secret(ctx, info)
            scope = monitor.scope or {}
            wm = monitor.watermark_column
        scope_tables = scope.get("tables") or self._list_tables(info)
        chosen = [t for t in scope_tables if tables is None or t in set(tables)]
        database = scope.get("database") or info["coordinates"].get("database") or ""
        schema = scope.get("schema") or info["coordinates"].get("schema") or ""

        from dvp.services.table_metadata import TableMetadataService
        tms = TableMetadataService(self.store)
        out_tables: list[dict] = []
        for t in chosen:
            fqn = ".".join([p for p in (database, schema, t) if p])
            try:
                cols, rows, tref = self._sample_rows(info, fqn, wm, sample_size)
            except Exception as exc:  # noqa: BLE001 - surface per-table, don't abort the batch
                out_tables.append({"table_ref": fqn, "error": str(exc), "rules": []})
                continue
            profile = build_profile(tref.table, cols, rows, load_ts_column=wm)
            specs = list(generate_rules(profile, int(level)))
            meta = tms.resolve(ctx, fqn, None)
            if meta.get("load_pattern") == "scd2":
                specs += build_scd2_rule_pack(fqn, meta)["dq_rules"]
            enriched = []
            for sp in specs:
                sp = {**sp, "table_ref": fqn}
                dr = evaluate_rule_on_rows(sp, rows)
                enriched.append({**sp, "dry_run": {"applicable": dr["applicable"],
                                                    "passed": dr["passed"], "measured": dr["measured"]}})
            out_tables.append({"table_ref": fqn, "sampled": len(rows), "rules": enriched})
        return {"sample_size": sample_size, "level": int(level), "watermark_used": bool(wm),
                "tables_selected": len(chosen), "tables": out_tables}

    def _conn_info(self, s, monitor) -> dict:  # noqa: ANN001
        conn = s.get(Connection, monitor.connection_id)
        if conn is None:
            raise NotFoundError("connection not found", details={"id": monitor.connection_id})
        return {
            "source_type": conn.source_type,
            "coordinates": dict(conn.coordinates),
            "auth_method": conn.auth_method,
            "secret_ref": conn.secret_ref,
        }

    def _secret(self, ctx: TenantContext, info: dict) -> dict | None:
        ref = info.get("secret_ref")
        return self.secrets.get(ctx, ref) if (ref and self.secrets) else None

    def _connector(self, info: dict):  # noqa: ANN001
        from dvp.connectors.registry import build_connector

        return build_connector(
            info["source_type"], info["coordinates"], info["auth_method"], info.get("secret")
        )

    def _eval(self, info: dict, fqn: str, rule: dict, now: datetime | None):  # noqa: ANN001
        connector = self._connector(info)
        database, schema, name = self._split(fqn, info)
        tref = TableRef(database=database, schema=schema, table=name)
        # dialect is resolved from the connector itself — no source_type branching here.
        return evaluate(connector, tref, rule, now=now)

    def _auto_freshness_column(self, ctx: TenantContext, table_ref: str) -> str | None:
        """When no watermark is configured, derive one from the table's load pattern: an SCD2
        table's effective_from (or changed_at) column is its load timestamp, so MAX(it) is the
        freshness signal. Best-effort — None on any lookup failure (freshness just stays blank)."""
        try:
            from dvp.services.table_metadata import TableMetadataService

            meta = TableMetadataService(self.store).resolve(ctx, table_ref, None)
        except Exception:  # noqa: BLE001
            return None
        if meta.get("load_pattern") == "scd2":
            return meta.get("effective_from_column") or meta.get("changed_at_column")
        return None

    def _table_batch_id_column(self, ctx: TenantContext, table_ref: str) -> str | None:
        """The table's batch-id column (role `batch_id`, e.g. INGEST_BATCH_ID), from its metadata."""
        try:
            from dvp.services.table_metadata import TableMetadataService

            meta = TableMetadataService(self.store).resolve(ctx, table_ref, None)
        except Exception:  # noqa: BLE001
            return None
        return meta.get("batch_id_column")

    def _apply_batch_freshness(
        self, connector, cfg: dict, database: str, schema: str, name: str, observation: dict,
        batch_id_col: str | None,
    ) -> None:  # noqa: ANN001
        """Batch-control freshness: read the table's batch ids, look their load times up in the
        control table via the YAML SQL, and set last-load + cadence from the completed batches. All
        tool specifics (SQL, columns, success value, sentinels) come from `cfg` (the YAML)."""
        from dvp.observability import freshness_sql as fs

        sql = (cfg.get("sql") or "").strip()
        if not sql or not batch_id_col:
            if not batch_id_col:
                observation["freshness_gap"] = f"{name} has no batch-id column for batch-control freshness"
            return
        tref = TableRef(database=database, schema=schema, table=name)
        table_sql = connector.sql_ref(tref) if hasattr(connector, "sql_ref") else tref.fqn()
        col = batch_id_col.replace('"', '""')
        conds: list[str] = []
        if cfg.get("min_batch_id") is not None:  # drop sentinels below the floor (e.g. -2, -1, 0)
            conds.append(f'"{col}" >= {int(cfg["min_batch_id"])}')
        if cfg.get("ignore_batch_ids"):
            conds.append(f'"{col}" NOT IN ({", ".join(fs._sql_literal(x) for x in cfg["ignore_batch_ids"])})')
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        try:
            res = connector.execute(f'SELECT DISTINCT "{col}" FROM {table_sql}{where}')
        except Exception as exc:  # noqa: BLE001
            observation["freshness_gap"] = f"Could not read batch ids from {name}: {exc}"
            return
        batch_ids = [r[0] for r in (getattr(res, "rows", None) or []) if r and r[0] is not None]
        if not batch_ids:
            observation["freshness_gap"] = f"No batch ids in {name}"
            return
        batch_ids = sorted(batch_ids)[-2000:]  # cap the IN(…) list; newest ids win
        try:
            ctl = connector.execute(fs.render_batch_ids(sql, batch_ids))
        except Exception as exc:  # noqa: BLE001
            observation["freshness_gap"] = f"Freshness query failed: {exc}"
            return
        loads = fs.completed_loads(
            getattr(ctl, "rows", None) or [], getattr(ctl, "columns", None) or [],
            batch_column=cfg.get("batch_id_column") or batch_id_col,
            begin_column=cfg.get("begin_column"), end_column=cfg.get("end_column"),
            status_column=cfg.get("status_column"), success_value=cfg.get("success_value"),
        )
        if not loads:
            observation["freshness_gap"] = f"No completed batch found for {name}"
            return
        last = loads[-1]["end"]
        observation["freshness_source"] = "batch_control"
        observation.pop("freshness_gap", None)
        observation["last_load_ts"] = last if isinstance(last, str) else (
            last.isoformat() if hasattr(last, "isoformat") else str(last)
        )
        cadence = fs.infer_cadence_seconds([d["end_ts"] for d in loads])
        if cadence:
            observation["freshness_cadence_seconds"] = cadence
        # The real completed-load records → freshness history + troubleshooting tooltip (batch id,
        # begin/end, duration), so the chart isn't a single point and a late load is diagnosable.
        recs = []
        for d in loads:
            begin_ts = fs.parse_dt(d.get("begin"))
            recs.append({
                "batch_id": d.get("batch_id"),
                "begin": begin_ts.isoformat() if begin_ts else (str(d["begin"]) if d.get("begin") is not None else None),
                "end": d["end_ts"].isoformat(),
                "duration_seconds": (d["end_ts"] - begin_ts).total_seconds() if begin_ts else None,
            })
        observation["freshness_loads"] = recs
        observation["queries"] = list(observation.get("queries") or []) + ["batch_freshness"]

    def _apply_custom_freshness(
        self, connector, cfg: dict, database: str, schema: str, name: str, observation: dict
    ) -> None:  # noqa: ANN001
        """Run the monitor's freshness SQL against a control table and set the observation's last
        load time from the returned end column. Best-effort — a query/parse failure records a
        freshness_gap (surfaced to the user) rather than failing the whole run (golden rule #3)."""
        from dvp.observability.freshness_sql import pick_freshness_value, render_freshness_sql

        if (cfg or {}).get("source") != "custom_sql":
            return
        sql = (cfg.get("sql") or "").strip()
        if not sql:
            return
        rendered = render_freshness_sql(sql, object_name=name, schema=schema, database=database)
        if has_batch_token(rendered):
            # A batch-id query in the wrong slot — don't send an unsubstituted token to the warehouse.
            observation["freshness_gap"] = (
                "Freshness SQL uses a <batch_ids> token — set the ETL tool's freshness source to "
                "batch_control (it keys the lookup by batch id), not a table-name query."
            )
            return
        try:
            res = connector.execute(rendered)
        except Exception as exc:  # noqa: BLE001
            observation["freshness_gap"] = f"Freshness query failed: {exc}"
            return
        rows = getattr(res, "rows", None) or []
        if not rows:
            observation["freshness_gap"] = f"Freshness query returned no row for {name}"
            return
        last, begin = pick_freshness_value(
            getattr(res, "columns", None) or [], rows[0],
            begin_column=cfg.get("begin_column"), end_column=cfg.get("end_column"),
        )
        if last is None:
            observation["freshness_gap"] = f"Freshness query returned no timestamp for {name}"
            return
        observation["freshness_source"] = "custom_sql"
        observation.pop("freshness_gap", None)
        observation["last_load_ts"] = last if isinstance(last, str) else (
            last.isoformat() if hasattr(last, "isoformat") else str(last)
        )
        if begin is not None:
            observation["freshness_begin_ts"] = (
                begin if isinstance(begin, str) else begin.isoformat() if hasattr(begin, "isoformat") else str(begin)
            )
        observation["queries"] = list(observation.get("queries") or []) + ["custom_freshness"]

    def _apply_autosys_freshness(self, cfg: dict, name: str, observation: dict) -> None:
        """Freshness from the Autosys job that loads this table: last load = the job's most recent
        *successful* run. A failed latest run leaves last-load at the prior success (so staleness
        detection fires naturally) and attaches upstream-job evidence so the incident explains
        itself ("upstream job LOAD_X FAILED"). Best-effort — a fetch error records a freshness_gap
        rather than failing the run (golden rule #3)."""
        from dvp.observability import freshness_sql as fs
        from dvp.jobs import autosys

        if (cfg or {}).get("source") != "autosys":
            return
        # Watch the box and/or its named tasks (child jobs); fall back to a single job / the table.
        patterns = []
        if cfg.get("box"):
            patterns.append(str(cfg["box"]))
        patterns += [str(t) for t in (cfg.get("tasks") or []) if str(t).strip()]
        if not patterns:
            patterns = [str(cfg.get("job") or cfg.get("job_pattern") or name)]
        label = ", ".join(patterns)
        try:
            runs = autosys.match_any(autosys.job_runs(cfg), patterns)
        except Exception as exc:  # noqa: BLE001
            observation["freshness_gap"] = f"Autosys status unavailable: {exc}"
            return
        if not runs:
            observation["freshness_gap"] = f"No Autosys runs for {label}"
            return
        observation["freshness_source"] = "autosys"
        latest = autosys.latest_run(runs)
        succ = autosys.latest_success(runs)
        # Surface a FAILED watched job even if another watched job succeeded more recently: the
        # most-recent run of any single box/task that failed is the thing to show.
        focus = latest
        for p in patterns:
            lr = autosys.latest_run(autosys.match_job(runs, p))
            if lr is not None and lr.status == autosys.FAILURE:
                focus = lr
                break
        if focus is not None:
            observation["upstream_job"] = {
                "job": focus.job_name, "status": focus.status,
                "raw_status": focus.raw_status, "end": focus.end,
            }
        # Dependency root cause: walk the box dependency DAG to the nearest upstream box that
        # actually FAILED — the real thing to fix when a table is stale (its box may just be waiting
        # on a failed upstream). Computed here; surfaced by the card only when freshness is unhealthy.
        try:
            boxes = autosys.list_boxes(cfg)
        except Exception:  # noqa: BLE001
            boxes = []
        rc = autosys.root_cause(boxes, patterns) if boxes else None
        if rc is not None:
            observation["root_cause"] = {"box": rc.name, "status": rc.status, "end": rc.last_end}
        # History for the chart/tooltip: every completed run (job, status, begin/end, duration).
        recs = []
        success_ends = []
        for r in runs:
            end_dt = fs.parse_dt(r.end)
            begin_dt = fs.parse_dt(r.start)
            if end_dt is None:
                continue
            recs.append({
                "job": r.job_name, "status": r.status,
                "begin": begin_dt.isoformat() if begin_dt else None,
                "end": end_dt.isoformat(),
                "duration_seconds": (end_dt - begin_dt).total_seconds() if begin_dt else None,
            })
            if r.status == autosys.SUCCESS:
                success_ends.append(end_dt)
        if recs:
            observation["freshness_loads"] = recs
        if succ is None:
            observation["freshness_gap"] = (
                f"Upstream job {label} has no successful run"
                + (f" (latest: {latest.status})" if latest else "")
            )
            return
        observation.pop("freshness_gap", None)
        observation["last_load_ts"] = succ.end
        if succ.start:
            observation["freshness_begin_ts"] = succ.start
        cadence = fs.infer_cadence_seconds(success_ends)
        if cadence:
            observation["freshness_cadence_seconds"] = cadence
        observation["queries"] = list(observation.get("queries") or []) + ["autosys_freshness"]

    def _profile(
        self,
        info: dict,
        database: str,
        schema: str,
        name: str,
        wm: str | None,
        mode: str,
        freshness_source: str = "auto",
    ) -> dict:
        from dvp.observability.observe import observe_check, observe_table

        connector = self._connector(info)
        tref = TableRef(database=database, schema=schema, table=name)
        if mode == "full":
            return observe_table(connector, tref, wm, freshness_source)
        return observe_check(connector, tref, wm, freshness_source)

    def _split(self, fqn: str, info: dict) -> tuple[str, str, str]:
        parts = fqn.split(".")
        if len(parts) == 3:
            return parts[0], parts[1], parts[2]
        coords = info["coordinates"]
        return coords.get("database", ""), coords.get("schema", ""), parts[-1]

    def _first_table(self, info: dict, monitor) -> str:  # noqa: ANN001
        tables = (monitor.scope or {}).get("tables") or self._list_tables(info)
        if not tables:
            raise NotFoundError("no table to evaluate against")
        database = (
            (monitor.scope or {}).get("database") or info["coordinates"].get("database") or ""
        )
        schema = (monitor.scope or {}).get("schema") or info["coordinates"].get("schema") or ""
        return ".".join([p for p in (database, schema, tables[0]) if p])

    def _list_tables(self, info: dict) -> list[str]:
        connector = self._connector(info)
        return connector.list_tables() if hasattr(connector, "list_tables") else []
