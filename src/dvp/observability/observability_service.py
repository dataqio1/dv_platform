"""Table observability services.

ProfilerService (write path) captures a point-in-time snapshot of a table into the
`monitor_run` + `metric` tables using the pillar metric-name convention. It can take an
explicit observation (`record_snapshot`) — the path the real pushdown profiler will
also use — or compute one from the connection (`profile`).

TableObservabilityService (read path) assembles the per-table four-pillar cards, the
per-pillar history time series, and the column-level drill-down the UI renders.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select

from dvp.core.errors import NotFoundError, ValidationError
from dvp.core.tenancy import Permission, TenantContext
from dvp.db.base import utcnow
from dvp.db.models import (
    Connection,
    DQRule,
    MetadataConvention,
    Metric,
    Monitor,
    MonitorRun,
    RuleResult,
    TableMetadata,
)
from dvp.db.session import MetadataStore
from dvp.core.logging import get_logger
from dvp.observability import alertpolicy
from dvp.observability import pillars as P
from dvp.observability.lineage import LineageService
from dvp.observability.service import RuleService, _rule_dict
from dvp.services import audit

_log = get_logger("dvp.observability")

RULE_METRIC_PREFIX = "rule."


def _merge_policy(base: dict, override: dict | None) -> dict:
    """Overlay a per-table alert-policy override onto the monitor default. Pillar sub-dicts
    are merged field-by-field so a table can tweak just one threshold (e.g. freshness error
    hours) while inheriting everything else from the monitor."""
    if not override:
        return base
    out = dict(base)
    for k, v in override.items():
        out[k] = {**out[k], **v} if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _effective_policy(s, group_id: str, monitor, table_ref: str) -> dict:  # noqa: ANN001
    """The alert policy that applies to ONE table = monitor default + the table's override
    (stored in TableMetadata.config['alert_policy'])."""
    base = dict(getattr(monitor, "alert_policy", None) or {})
    tm = s.scalar(
        select(TableMetadata).where(
            TableMetadata.group_id == group_id, TableMetadata.table_ref == table_ref
        )
    )
    override = (tm.config or {}).get("alert_policy") if tm and isinstance(tm.config, dict) else None
    return _merge_policy(base, override if isinstance(override, dict) else None)


def _parse_ts(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            from dateutil import parser as _p

            dt = _p.parse(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _pct_deviation(series: list) -> float | None:
    """|%| the latest volume deviates from the median of its prior history, or None.

    Used to classify a volume anomaly's severity against the monitor's configured
    warn/severe percent thresholds (a plainer signal than the z-score for users)."""
    import statistics

    if len(series) < 2:
        return None
    latest = float(series[-1][1])
    prior = [float(v) for _ts, v in series[:-1] if v is not None]
    if not prior:
        return None
    median = statistics.median(prior)
    if median == 0:
        return None
    return abs(latest - median) / abs(median) * 100.0


def _weekday_volume_points(chron: list) -> list[dict]:  # noqa: ANN001
    """Volume history scored against the same weekday, so the chart band matches the incident."""
    from dvp.observability.anomaly import detect_weekday_volume

    points: list[dict] = []
    series: list[tuple] = []
    for mid, ts, v, _tags in chron:
        series.append((ts, v))
        pt = {"id": mid, "ts": ts.isoformat(), "value": v}
        if v is not None:
            res = detect_weekday_volume(series)
            pt.update(
                {
                    "baseline": res.median,
                    "lo": res.lo,
                    "hi": res.hi,
                    "anomaly": res.anomaly,
                    "direction": res.direction,
                    "score": round(res.score, 2),
                }
            )
        points.append(pt)
    return points


def _history_points_with_band(chron: list, values: list[float]) -> list[dict]:  # noqa: ANN001
    """Enrich each chronological point with the rolling baseline band + an anomaly flag, so
    the UI can overlay the expected band and mark unusual spikes/drops against the baseline."""
    from dvp.observability.anomaly import detect_anomaly

    points: list[dict] = []
    for i, (mid, ts, v, _tags) in enumerate(chron):
        pt = {"id": mid, "ts": ts.isoformat(), "value": v}
        if v is not None:
            # evaluate this point against the baseline learned from everything before it
            res = detect_anomaly(values[: i + 1], direction="both")
            pt.update(
                {
                    "baseline": res.median,
                    "lo": res.lo,
                    "hi": res.hi,
                    "anomaly": res.anomaly,
                    "direction": res.direction,
                    "score": round(res.score, 2),
                }
            )
        points.append(pt)
    return points


def _no_distinct_columns(connector, ref, cols, table_sql, sample=1000, max_len=2000) -> set:  # noqa: ANN001
    """Column names to SKIP COUNT(DISTINCT) on during a quality backfill: large/binary/
    semi-structured data where a distinct count is meaningless, expensive, and often
    un-computable (DISTINCT on a CLOB/VARIANT errors on several engines). Two signals:
      1. declared type — BLOB/CLOB/NCLOB/VARIANT/OBJECT/ARRAY/… via `is_binary_type`.
      2. sampled data — Snowflake VARCHARs are declared at the max width (16 MB) regardless of
         what they actually hold, so the type can't tell us. We sample up to `sample` rows of the
         columns the type didn't already flag and skip any whose longest value exceeds `max_len`
         chars (a document/blob, matching the profiler's hard cap in column_profile).
    Null-rate is still computed for every column (IS NULL is cheap and valid on any type)."""
    from dvp.services.column_profile import is_binary_type

    skip = {c.name for c in cols if is_binary_type(c.data_type)}
    ambiguous = [c.name for c in cols if c.name not in skip]
    if not ambiguous:
        return skip
    cols_sql = ", ".join(f'"{n}"' for n in ambiguous)
    base = f"SELECT {cols_sql} FROM {table_sql}"
    sample_sql = (
        connector.sample_sql(base, sample) if hasattr(connector, "sample_sql")
        else f"{base} LIMIT {int(sample)}"
    )
    try:
        res = connector.execute(sample_sql)
    except Exception:  # noqa: BLE001 — best-effort: if we can't sample, fall back to type signal only
        _log.warning("quality_backfill_sample_failed", exc_info=True)
        return skip
    # Columns come back in the order we SELECTed (ambiguous), so index positionally — avoids
    # dialect identifier-casing surprises (Snowflake upppercases unquoted names in result metadata).
    longest = [0] * len(ambiguous)
    for row in res.rows:
        for i in range(len(ambiguous)):
            v = row[i]
            if v is None:
                continue
            ln = len(v) if isinstance(v, (str, bytes, bytearray)) else len(str(v))
            if ln > longest[i]:
                longest[i] = ln
    skip |= {n for i, n in enumerate(ambiguous) if longest[i] > max_len}
    return skip


def _quality_col_aggs(cols, skip_distinct) -> tuple[list, list]:  # noqa: ANN001
    """Per-column SELECT fragments + a parse spec for a day-grouped quality query. Every column
    contributes a null-count; columns NOT in `skip_distinct` also contribute a COUNT(DISTINCT).
    Returns (fragments, specs) where specs is [(name, null_idx, distinct_idx|None)]; the grouped
    query's base columns (day, row-count) occupy result indexes 0 and 1."""
    frags: list[str] = []
    specs: list[tuple] = []
    idx = 2
    for c in cols:
        frags.append(f'SUM(CASE WHEN "{c.name}" IS NULL THEN 1 ELSE 0 END)')
        null_idx = idx
        idx += 1
        distinct_idx = None
        if c.name not in skip_distinct:
            frags.append(f'COUNT(DISTINCT "{c.name}")')
            distinct_idx = idx
            idx += 1
        specs.append((c.name, null_idx, distinct_idx))
    return frags, specs


# The table-level metric names the pillar cards read. Bounding metric reads to this set (instead of
# every row for a table) keeps the hot path from dragging in per-column null-rate/distinct history.
_TABLE_LEVEL_METRICS = (
    P.M_VOLUME_ROWS, P.M_SCHEMA_COLS, P.M_SCHEMA_DRIFT,
    P.M_FRESHNESS_LAG, P.M_FRESHNESS_LAST_LOAD, P.M_QUALITY_SCORE,
)
_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_TYPE_GAP_NOTE = "Types were not recorded, so a type change would be missed"


def _volume_gap_sentence(vol_rows: list) -> str | None:
    """Server-side mirror of the UI's volumeGapSentence: how many more same-weekday scans are
    needed before the weekday-aware volume baseline can alert. `vol_rows` is newest-first
    (id, ts, value, tags)."""
    tss = sorted(ts for _id, ts, v, _t in vol_rows if v is not None)
    if not tss:
        return None
    latest_day = tss[-1].weekday()  # 0=Mon .. 6=Sun — same ordering as _WEEKDAYS
    prior = sum(1 for ts in tss[:-1] if ts.weekday() == latest_day)
    missing = 3 - prior
    if missing <= 0:
        return None
    noun = "scan" if missing == 1 else "scans"
    return f"need {missing} more {_WEEKDAYS[latest_day]} {noun} before volume can alert"


class ProfilerService:
    def __init__(self, store: MetadataStore, secrets=None) -> None:  # noqa: ANN001
        self.store = store
        self.secrets = secrets

    def record_snapshot(
        self, ctx: TenantContext, monitor_id: str, table_ref: str, observation: dict
    ) -> dict:
        """Persist one profiling snapshot. `observation` may carry: row_count,
        last_load_ts, columns (list of {name,...,null_rate,distinct_ratio}),
        quality_score, rows_analyzed, ts."""
        ctx.require(Permission.WRITE)
        now = _parse_ts(observation["ts"]) if observation.get("ts") else utcnow()
        with self.store.session(ctx) as s:
            monitor = self._load_monitor(s, ctx, monitor_id)
            # Per-table override merged over the monitor default (a table may set its own
            # freshness SLA, volume thresholds, etc.).
            policy = _effective_policy(s, ctx.group_id, monitor, table_ref)
            columns = observation.get("columns")
            col_names = [c["name"] for c in columns] if columns else None
            prior_cols = self._prior_columns(s, ctx, monitor_id, table_ref)
            schema_changes = (
                P.diff_columns(prior_cols, columns) if prior_cols is not None and columns else None
            )

            typed = (
                [
                    {"name": c["name"], "data_type": c.get("data_type") or c.get("type")}
                    for c in columns
                ]
                if columns
                else None
            )
            snap: dict = {"columns": typed} if typed is not None else {}
            if schema_changes is not None:
                snap["schema_changes"] = schema_changes
            if observation.get("freshness_gap"):
                snap["freshness_gap"] = str(observation["freshness_gap"])
            if observation.get("freshness_source"):
                snap["freshness_source"] = str(observation["freshness_source"])
            if observation.get("freshness_cadence_seconds"):
                snap["freshness_cadence_seconds"] = float(observation["freshness_cadence_seconds"])
            if observation.get("freshness_loads"):
                snap["freshness_loads"] = observation["freshness_loads"]
            if observation.get("upstream_job"):
                snap["upstream_job"] = observation["upstream_job"]
            if observation.get("root_cause"):
                snap["root_cause"] = observation["root_cause"]
            if observation.get("quality_gap"):
                snap["quality_gap"] = str(observation["quality_gap"])
            if observation.get("query_shape"):
                snap["query_shape"] = observation["query_shape"]
            if observation.get("queries"):
                snap["queries"] = list(observation["queries"])
            shape = observation.get("query_shape")
            if shape == "check":
                rows_analyzed = 0
            elif observation.get("rows_analyzed") is not None:
                rows_analyzed = int(observation["rows_analyzed"])
            else:
                rows_analyzed = int(observation.get("row_count") or 0)
            run = MonitorRun(
                org_id=ctx.org_id,
                group_id=ctx.group_id,
                monitor_id=monitor_id,
                table_ref=table_ref,
                status="succeeded",
                ruleset_snapshot=snap,
                rows_analyzed=rows_analyzed,
                query_shape=shape,
                started_at=now,
                finished_at=now,
            )
            s.add(run)
            s.flush()

            written: list[str] = []

            # ---- Freshness ----
            if observation.get("last_load_ts") is not None:
                last_load = _parse_ts(observation["last_load_ts"])
                lag = max(0.0, (now - last_load).total_seconds())
                self._metric(s, ctx, now, table_ref, monitor_id, P.M_FRESHNESS_LAG, lag)
                self._metric(
                    s,
                    ctx,
                    now,
                    table_ref,
                    monitor_id,
                    P.M_FRESHNESS_LAST_LOAD,
                    last_load.timestamp(),
                )
                written.append(P.Pillar.FRESHNESS.value)
                # Batch-control: seed freshness HISTORY from the real completed-load times (each
                # point = the gap since the prior load → staleness between deliveries), so the chart
                # spans the window instead of a single point. Deduped by ts → safe to re-run.
                loads = observation.get("freshness_loads") or []
                if len(loads) >= 2:
                    prior = s.execute(
                        select(Metric.ts, Metric.tags).where(
                            Metric.group_id == ctx.group_id,
                            Metric.table_ref == table_ref,
                            Metric.name == P.M_FRESHNESS_LAG,
                        )
                    ).all()
                    existing = {
                        t.replace(microsecond=0).isoformat()
                        for t, tg in prior
                        if t is not None and (tg or {}).get("monitor_id") == monitor_id
                    }
                    prev = _parse_ts(loads[0]["end"])
                    for rec in loads[1:]:
                        cur = _parse_ts(rec["end"])
                        if cur is None or prev is None:
                            prev = cur
                            continue
                        if cur.replace(microsecond=0).isoformat() not in existing:
                            self._bf_metric(s, ctx, cur, table_ref, monitor_id, P.M_FRESHNESS_LAG,
                                            max(0.0, (cur - prev).total_seconds()))
                            self._bf_metric(s, ctx, cur, table_ref, monitor_id,
                                            P.M_FRESHNESS_LAST_LOAD, cur.timestamp())
                        prev = cur

            # ---- Volume ----
            if observation.get("row_count") is not None:
                self._metric(
                    s,
                    ctx,
                    now,
                    table_ref,
                    monitor_id,
                    P.M_VOLUME_ROWS,
                    float(observation["row_count"]),
                )
                written.append(P.Pillar.VOLUME.value)

            # ---- Schema (+ drift vs previous snapshot) ----
            if col_names is not None:
                self._metric(
                    s, ctx, now, table_ref, monitor_id, P.M_SCHEMA_COLS, float(len(col_names))
                )
                drift = P.change_count(schema_changes)
                self._metric(s, ctx, now, table_ref, monitor_id, P.M_SCHEMA_DRIFT, float(drift))
                written.append(P.Pillar.SCHEMA.value)

            # ---- Quality (table score + per-column stats) ----
            if observation.get("quality_score") is not None:
                self._metric(
                    s,
                    ctx,
                    now,
                    table_ref,
                    monitor_id,
                    P.M_QUALITY_SCORE,
                    float(observation["quality_score"]),
                )
                written.append(P.Pillar.QUALITY.value)
            for c in columns or []:
                if c.get("null_rate") is not None:
                    self._metric(
                        s,
                        ctx,
                        now,
                        table_ref,
                        monitor_id,
                        P.M_COL_NULL_RATE,
                        float(c["null_rate"]),
                        column=c["name"],
                    )
                if c.get("distinct_ratio") is not None:
                    self._metric(
                        s,
                        ctx,
                        now,
                        table_ref,
                        monitor_id,
                        P.M_COL_DISTINCT,
                        float(c["distinct_ratio"]),
                        column=c["name"],
                        approx=bool(c.get("distinct_approx")),
                    )

            audit.record(
                s,
                ctx,
                "table.snapshot",
                entity_type="monitor_run",
                entity_id=run.id,
                detail={"table": table_ref, "pillars": written},
            )
            result = {
                "run_id": run.id,
                "monitor_id": monitor_id,
                "table_ref": table_ref,
                "ts": now.isoformat(),
                "pillars_recorded": written,
                "watermark_column": monitor.watermark_column,
                "schema_changes": schema_changes,
                "query_shape": shape,
                "queries": list(observation.get("queries") or []),
            }
        # After the write commits: detect anomalies on the series + raise/resolve incidents.
        result["incidents"] = self._snapshot_incidents(
            ctx, monitor_id, table_ref, observation, schema_changes, policy
        )
        return result

    def _snapshot_incidents(  # noqa: ANN001
        self, ctx, monitor_id, table_ref, observation, schema_changes=None, policy=None
    ) -> list[dict]:
        """Volume anomaly + quality-floor incidents, with dedup + auto-resolve."""
        from dvp.observability.anomaly import detect_weekday_volume
        from dvp.observability.incidents import IncidentService

        inc = IncidentService(self.store)
        raised: list[dict] = []

        # Freshness pages only when a load time was actually measured and it is late.
        if observation.get("last_load_ts") is not None and not observation.get("freshness_gap"):
            last_load = _parse_ts(observation["last_load_ts"])
            observed_at = _parse_ts(observation["ts"]) if observation.get("ts") else utcnow()
            lag = max(0.0, (observed_at - last_load).total_seconds())
            key = f"freshness:{monitor_id}:{table_ref}"
            warn = alertpolicy.warn_after_seconds(policy)
            severity = alertpolicy.freshness_severity(lag, policy)
            file_based = observation.get("freshness_source") == "file_arrival"
            noun = "file arrived" if file_based else "Last load"
            short = table_ref.split(".")[-1]
            # An upstream Autosys box/task that FAILED pages even before the table is stale (the load
            # that would refresh it just failed) — and names the actual box so the incident explains
            # itself and routes the root cause to the team's channels.
            up = observation.get("upstream_job") or {}
            rc = observation.get("root_cause") or {}
            upstream_failed = up.get("status") == "failure" or bool(rc.get("box"))
            eff_severity = severity or ("warning" if upstream_failed else None)
            if eff_severity is not None:
                hours = lag / 3600
                if rc.get("box"):
                    summary = f"{short}: upstream box {rc['box']} {rc.get('status') or 'failed'}"
                elif up.get("status") == "failure":
                    summary = f"{short}: load job {up.get('job') or 'job'} failed"
                else:
                    summary = f"{noun} on {short} was {hours:.0f}h ago"
                evidence = {
                    "metric": P.M_FRESHNESS_LAG,
                    "value": round(lag),
                    "threshold": round(warn),
                    "last_load_at": last_load.isoformat(),
                    "source": observation.get("freshness_source") or ("file_arrival" if file_based else "watermark"),
                }
                if up:
                    evidence["upstream_job"] = up
                if rc:
                    evidence["root_cause"] = rc
                raised.append(
                    inc.open_or_update(
                        ctx, monitor_id=monitor_id, table_ref=table_ref, dedup_key=key,
                        kind="freshness", dimension="freshness", severity=eff_severity,
                        summary=summary, evidence=evidence,
                    )
                )
            else:
                inc.resolve_by_key(ctx, key)

        # Volume anomaly (both spikes and drops matter for data volume).
        if observation.get("row_count") is not None:
            with self.store.session(ctx) as s:
                rows = s.execute(
                    select(Metric.ts, Metric.value, Metric.tags)
                    .where(
                        Metric.group_id == ctx.group_id,
                        Metric.table_ref == table_ref,
                        Metric.name == P.M_VOLUME_ROWS,
                        Metric.excluded.is_(False),
                    )
                    .order_by(Metric.ts.asc())
                ).all()
            series = [
                (ts, v)
                for ts, v, tags in rows
                if (tags or {}).get("monitor_id") == monitor_id
                and (tags or {}).get("column") is None
                and v is not None
            ]
            res = detect_weekday_volume(series)
            # Thin history must not open an incident and must not clear one from another weekday.
            if res.reason == "not enough history to alert":
                res = None
            key = f"anomaly:volume:{monitor_id}:{table_ref}:{series[-1][0].weekday()}" if series else ""
            if res is not None and res.anomaly:
                pct = _pct_deviation(series)
                sev = alertpolicy.volume_severity(pct, abs(res.score), policy)
                raised.append(
                    inc.open_or_update(
                        ctx,
                        monitor_id=monitor_id,
                        table_ref=table_ref,
                        dedup_key=key,
                        kind="anomaly",
                        dimension="volume",
                        severity=sev,
                        summary=f"Volume {res.direction} on {table_ref.split('.')[-1]}: {res.reason}",
                        evidence={"metric": P.M_VOLUME_ROWS, **res.as_dict()},
                    )
                )
            elif res is not None:
                inc.resolve_by_key(ctx, key)

        # Quality floor (table-level score).
        q = observation.get("quality_score")
        if q is not None:
            key = f"quality:{monitor_id}:{table_ref}"
            severity = alertpolicy.quality_severity(q, policy)
            if severity is not None:
                raised.append(
                    inc.open_or_update(
                        ctx,
                        monitor_id=monitor_id,
                        table_ref=table_ref,
                        dedup_key=key,
                        kind="quality",
                        dimension="quality",
                        severity=severity,
                        summary=f"Quality score {q:.0f}/100 on {table_ref.split('.')[-1]}",
                        evidence={
                            "metric": P.M_QUALITY_SCORE,
                            "value": q,
                            "threshold": alertpolicy.quality_floor(policy),
                        },
                    )
                )
            else:
                inc.resolve_by_key(ctx, key)

        # Schema drift names the columns. The first snapshot has nothing to compare.
        key = f"schema:{monitor_id}:{table_ref}"
        table_name = (table_ref or "").split(".")[-1] or table_ref
        if schema_changes is not None and P.change_count(schema_changes):
            summary = P.describe_schema_changes(schema_changes, table_name)
            raised.append(
                inc.open_or_update(
                    ctx,
                    monitor_id=monitor_id,
                    table_ref=table_ref,
                    dedup_key=key,
                    kind="schema_drift",
                    dimension="schema",
                    severity="warning",
                    summary=summary,
                    evidence={
                        "changes": schema_changes,
                        "also_used_by": self._also_used_by(ctx, monitor_id, table_ref),
                    },
                )
            )
        elif schema_changes is not None:
            inc.resolve_by_key(ctx, key)
        return raised

    def _also_used_by(self, ctx, monitor_id: str, table_ref: str) -> list[str]:  # noqa: ANN001
        """Other monitors and test cases that reference this table. One hop."""
        from dvp.db.models import CompareJob

        short = (table_ref or "").split(".")[-1]
        found: list[str] = []
        with self.store.session(ctx) as s:
            monitors = s.scalars(
                select(Monitor).where(
                    Monitor.group_id == ctx.group_id, Monitor.status != "deleted"
                )
            ).all()
            seen_monitors: set[str] = set()
            for monitor in monitors:
                if monitor.id == monitor_id or monitor.id in seen_monitors:
                    continue
                tables = list((monitor.scope or {}).get("tables") or [])
                if short in tables or table_ref in tables:
                    seen_monitors.add(monitor.id)
                    found.append(f"monitor {monitor.name}")
            rules = s.scalars(
                select(DQRule).where(
                    DQRule.group_id == ctx.group_id,
                    DQRule.is_deleted == False,  # noqa: E712
                    DQRule.monitor_id != monitor_id,
                )
            ).all()
            for rule in rules:
                ref = rule.table_ref or ""
                if rule.monitor_id in seen_monitors:
                    continue
                if ref == table_ref or ref.split(".")[-1] == short:
                    owner = next((m for m in monitors if m.id == rule.monitor_id), None)
                    label = f"monitor {owner.name}" if owner else f"rule {rule.name}"
                    if label not in found:
                        found.append(label)
                    seen_monitors.add(rule.monitor_id)
            jobs = s.scalars(
                select(CompareJob).where(CompareJob.group_id == ctx.group_id)
            ).all()
            for job in jobs:
                for side in (job.source or {}, job.target or {}):
                    table = str(side.get("table") or "")
                    if table == short or table == table_ref or table.endswith("." + short):
                        found.append(f"test case {job.name or job.kind}")
                        break
        return found

    def profile(self, ctx: TenantContext, monitor_id: str, table_ref: str) -> dict:
        """Compute an observation from the live connection and record it.

        Uses the connector's row count + schema; freshness comes from the monitor's
        watermark column where the connector can report its max value.
        """
        ctx.require(Permission.WRITE)
        from dvp.connectors.base import TableRef
        from dvp.connectors.registry import build_connector

        with self.store.session(ctx) as s:
            monitor = self._load_monitor(s, ctx, monitor_id)
            conn = s.get(Connection, monitor.connection_id)
            if conn is None:
                raise NotFoundError("connection not found", details={"id": monitor.connection_id})
            source_type, coordinates = conn.source_type, dict(conn.coordinates)
            auth_method, secret_ref = conn.auth_method, conn.secret_ref
            database = monitor.scope.get("database") or coordinates.get("database") or ""
            schema_name = monitor.scope.get("schema") or coordinates.get("schema") or ""
            wm_col, wm_type = monitor.watermark_column, monitor.watermark_type
            lookback_days, connection_id = monitor.lookback_days, monitor.connection_id
            fsource = alertpolicy.freshness_source(_effective_policy(s, ctx.group_id, monitor, table_ref))

        secret = self.secrets.get(ctx, secret_ref) if (secret_ref and self.secrets) else None
        connector = build_connector(source_type, coordinates, auth_method, secret)
        ref = TableRef(database=database, schema=schema_name, table=table_ref.split(".")[-1])

        from dvp.observability.observe import observe_table

        observation = observe_table(connector, ref, wm_col, fsource)
        result = self.record_snapshot(ctx, monitor_id, table_ref, observation)
        result["watermark_type"] = wm_type
        # First-run SCD2 volume backfill: seed ~lookback_days of daily history so the baseline DQ
        # rules have a baseline immediately (skip the Learning phase). Best-effort — never fail a run.
        try:
            self.backfill_scd2_volume(ctx, monitor_id, table_ref, connector, ref,
                                      lookback_days, connection_id)
        except Exception:  # noqa: BLE001
            _log.warning("scd2_volume_backfill_failed", exc_info=True)
        try:
            self.backfill_scd2_quality(ctx, monitor_id, table_ref, connector, ref, lookback_days)
        except Exception:  # noqa: BLE001
            _log.warning("scd2_quality_backfill_failed", exc_info=True)
        return result

    def backfill_scd2_volume(self, ctx, monitor_id, table_ref, connector, ref,  # noqa: ANN001
                             lookback_days, connection_id) -> dict:
        """Seed ~lookback_days of daily VOLUME history for an SCD2 table so its baseline DQ rules
        have a baseline immediately (no Learning wait). Writes two dated series as metric
        observations: `rows/day` (versions that became effective each day) and `active rows` (rows
        effective as-of each day). The as-of-day count uses active(D)=count(eff_from<=D)-count(
        eff_to<=D) — exact for end_date mode (the 9999-sentinel design). Best-effort + idempotent:
        skips if already seeded; a flag-mode table gets only `rows/day` (historical active state
        can't be reconstructed) and a warning."""
        from datetime import date as _date
        from decimal import Decimal

        from dvp.db.models import MetricObservation
        from dvp.observability.metrics import MetricService
        from dvp.services.table_metadata import (
            TableMetadataService, scd2_active_predicate, scd2_date_lit, scd2_day_expr,
            scd2_today_expr,
        )

        meta = TableMetadataService(self.store).resolve(ctx, table_ref)
        if meta.get("load_pattern") != "scd2":
            return {"backfilled": 0, "reason": "not scd2"}
        eff_from = meta.get("effective_from_column")
        if not eff_from:
            return {"backfilled": 0, "reason": "no effective_from_column"}
        eff_to = meta.get("effective_to_column")
        cfg = (meta.get("config") or {}).get("scd2", {}) or {}
        mode = cfg.get("active_mode") or (
            "flag" if meta.get("current_flag_column") else ("end_date" if eff_to else None)
        )
        end_date_mode = mode == "end_date" and bool(eff_to)

        dialect = getattr(connector, "dialect", "sqlite")
        table_sql = connector.sql_ref(ref) if hasattr(connector, "sql_ref") else ref.fqn()
        day_from = scd2_day_expr(dialect, eff_from)
        lookback = int(lookback_days or 30)
        today = utcnow().date()
        window_start = today - timedelta(days=lookback - 1)  # exactly `lookback` days ending today
        ws = scd2_date_lit(dialect, window_start.isoformat())  # dialect-safe date literal (Oracle!)

        msvc = MetricService(self.store, self.secrets)
        short = table_ref.split(".")[-1]
        existing = {md["name"]: md for md in msvc.list(ctx, monitor_id=monitor_id)}
        dev_cfg = {"aggregate": "avg", "window": {"observations": 30}, "direction": "both",
                   "tolerance_pct": 25}

        def ensure_metric(name: str, query: str, description: str) -> dict:
            md = existing.get(name)
            if md:
                return md
            md = msvc.create(ctx, name=name, source_type="sql", connection_id=connection_id,
                             source_config={"query": query, "value_column": "v"},
                             monitor_id=monitor_id, description=description)
            msvc.add_rule(ctx, md["id"], name=f"{name} deviation", type="deviation",
                          config=dev_cfg, severity="warn", origin="system")
            return md

        today_sql = scd2_today_expr(dialect)
        new_metric = ensure_metric(
            f"{short} rows/day",
            f"SELECT COUNT(*) AS v FROM {table_sql} WHERE {day_from} = {today_sql}",
            f"New SCD2 versions that became effective each day for {table_ref}.",
        )
        active_metric = None
        if end_date_mode:
            pred = scd2_active_predicate(meta)
            if pred:
                active_metric = ensure_metric(
                    f"{short} active rows",
                    f"SELECT COUNT(*) AS v FROM {table_sql} WHERE {pred}",
                    f"Rows effective (active) as-of now for {table_ref}.",
                )

        # Idempotency gate: skip if this metric was already backfilled (don't double-seed; a live
        # "today" point from the metric engine must NOT block us — hence the backfill-specific run_id).
        with self.store.session(ctx) as s:
            seeded = s.scalar(
                select(func.count(MetricObservation.id)).where(
                    MetricObservation.metric_def_id == new_metric["id"],
                    MetricObservation.group_id == ctx.group_id,
                    MetricObservation.run_id.like("scd2-backfill:%"),
                )
            )
        if seeded:
            return {"backfilled": 0, "reason": "already seeded"}

        def rows(sql: str):
            try:
                return connector.execute(sql).rows
            except Exception:  # noqa: BLE001 — a query failure skips the series, never the run
                _log.warning("scd2_backfill_query_failed", exc_info=True)
                return None

        def to_day(v) -> str | None:  # noqa: ANN001
            if v is None:
                return None
            if isinstance(v, datetime):
                return v.date().isoformat()
            if isinstance(v, _date):
                return v.isoformat()
            return str(v)[:10]  # e.g. "2026-01-15 00:00:00" -> "2026-01-15"

        starts_rows = rows(f'SELECT {day_from} AS d, COUNT(*) AS v FROM {table_sql} '
                           f'WHERE "{eff_from}" >= {ws} GROUP BY {day_from}')
        if starts_rows is None:
            # The warehouse query failed (already logged). Don't seed all-zeros and mark the backfill
            # done — bail so the next run retries once the cause (e.g. a dialect quirk) is resolved.
            return {"backfilled": 0, "reason": "backfill query failed"}
        starts: dict[str, int] = {}
        for r in starts_rows:
            d = to_day(r[0])
            if d:
                starts[d] = int(r[1] or 0)

        # Rows that already existed BEFORE the window — the volume pillar's starting total. Always
        # needed (the volume series is written for every mode), so it's computed outside the
        # end_date-only active-count reconstruction below.
        bs = rows(f'SELECT COUNT(*) AS v FROM {table_sql} WHERE "{eff_from}" < {ws}')
        baseline_starts = int((bs[0][0] if bs else 0) or 0)

        ends: dict[str, int] = {}
        baseline_ends = 0
        if active_metric is not None:
            day_to = scd2_day_expr(dialect, eff_to)
            tomorrow = scd2_date_lit(dialect, (today + timedelta(days=1)).isoformat())
            for r in rows(f'SELECT {day_to} AS d, COUNT(*) AS v FROM {table_sql} '
                          f'WHERE "{eff_to}" >= {ws} AND "{eff_to}" < {tomorrow} '
                          f'GROUP BY {day_to}') or []:
                d = to_day(r[0])
                if d:
                    ends[d] = int(r[1] or 0)
            be = rows(f'SELECT COUNT(*) AS v FROM {table_sql} WHERE "{eff_to}" < {ws}')
            baseline_ends = int((be[0][0] if be else 0) or 0)

        cum_s, cum_e = baseline_starts, baseline_ends
        written = 0
        with self.store.session(ctx) as s:
            for i in range(lookback):
                day = window_start + timedelta(days=i)
                ds = day.isoformat()
                cum_s += starts.get(ds, 0)
                captured = datetime(day.year, day.month, day.day, tzinfo=UTC)
                s.add(MetricObservation(
                    org_id=ctx.org_id, group_id=ctx.group_id, metric_def_id=new_metric["id"],
                    value=Decimal(starts.get(ds, 0)), captured_at=captured, business_date=day,
                    run_id=f"scd2-backfill:{ds}", status="pass",
                    source_ref={"backfill": True}, detail={},
                ))
                written += 1
                if active_metric is not None:
                    cum_e += ends.get(ds, 0)
                    s.add(MetricObservation(
                        org_id=ctx.org_id, group_id=ctx.group_id, metric_def_id=active_metric["id"],
                        value=Decimal(max(cum_s - cum_e, 0)), captured_at=captured, business_date=day,
                        run_id=f"scd2-backfill:{ds}", status="pass",
                        source_ref={"backfill": True}, detail={},
                    ))
                    written += 1
                # Also seed the VOLUME *pillar* chart (one Metric row/day) so the pillar history shows
                # ~lookback days, not just today. Volume = total rows as-of the day (cum_s — all
                # versions, matching the live COUNT(*)). The live run records TODAY's point, so backfill
                # only the PAST days here to avoid a duplicate. Freshness is deliberately NOT backfilled
                # — it needs a real load-time/watermark; a reconstructed lag is misleading for SCD2.
                if day < today:
                    self._metric(s, ctx, captured, table_ref, monitor_id, P.M_VOLUME_ROWS, float(cum_s))
                    written += 1
        return {
            "backfilled": written, "end_date_mode": end_date_mode,
            "metrics": [new_metric["name"]] + ([active_metric["name"]] if active_metric else []),
        }

    def backfill_scd2_quality(self, ctx, monitor_id, table_ref, connector, ref,  # noqa: ANN001
                              lookback_days) -> dict:
        """Seed ~lookback_days of QUALITY (score + per-column null-rate / distinct) and DQ-rule history
        for an SCD2 table, from each day's daily-load rows (effective_from = that day). Efficient: ONE
        grouped query for quality across all columns, and ONE grouped query per per-row DQ rule — not a
        query per day. Best-effort + idempotent (skips once seeded, bails on query failure). Rule types
        that don't fold into a per-day GROUP BY (unique, scd2_*, custom_sql, freshness) are NOT
        backfilled — they accrue from daily runs — and are reported in `skipped_rules`."""
        from datetime import date as _date

        from dvp.services.table_metadata import TableMetadataService, scd2_date_lit, scd2_day_expr

        meta = TableMetadataService(self.store).resolve(ctx, table_ref)
        if meta.get("load_pattern") != "scd2":
            return {"backfilled": 0, "reason": "not scd2"}
        eff_from = meta.get("effective_from_column")
        if not eff_from:
            return {"backfilled": 0, "reason": "no effective_from_column"}

        dialect = getattr(connector, "dialect", "sqlite")
        table_sql = connector.sql_ref(ref) if hasattr(connector, "sql_ref") else ref.fqn()
        day_from = scd2_day_expr(dialect, eff_from)
        lookback = int(lookback_days or 30)
        window_start = utcnow().date() - timedelta(days=lookback - 1)
        ws = scd2_date_lit(dialect, window_start.isoformat())

        # Idempotency gate: a backfilled quality point carries a `backfill` tag (live runs don't).
        with self.store.session(ctx) as s:
            seen = s.execute(
                select(Metric.tags).where(
                    Metric.group_id == ctx.group_id,
                    Metric.table_ref == table_ref,
                    Metric.name == P.M_QUALITY_SCORE,
                )
            ).all()
        if any((t or {}).get("monitor_id") == monitor_id and (t or {}).get("backfill") for (t,) in seen):
            return {"backfilled": 0, "reason": "already seeded"}

        def q_rows(sql: str):
            try:
                return connector.execute(sql).rows
            except Exception:  # noqa: BLE001 — a failed query skips that part, never the run
                _log.warning("scd2_quality_backfill_query_failed", exc_info=True)
                return None

        def to_day(v):  # noqa: ANN001
            if v is None:
                return None
            if isinstance(v, datetime):
                return v.date()
            if isinstance(v, _date):
                return v
            try:
                return _date.fromisoformat(str(v)[:10])
            except ValueError:
                return None

        def captured(d):  # noqa: ANN001
            return datetime(d.year, d.month, d.day, tzinfo=UTC)

        cols = connector.get_schema(ref)
        written = 0

        # ---- QUALITY + DISTRIBUTION: ONE grouped query (count + null + distinct per column/day) ----
        if cols:
            # Large/binary/semi-structured columns (BLOB/CLOB/VARIANT, or oversized Snowflake text
            # found by sampling) are excluded from COUNT(DISTINCT) — distinct is meaningless there and
            # errors on several engines. Null-rate is still computed for them.
            skip_distinct = _no_distinct_columns(connector, ref, cols, table_sql)
            frags, specs = _quality_col_aggs(cols, skip_distinct)
            sel = [f"{day_from} AS d", "COUNT(*) AS n", *frags]
            rows = q_rows(f'SELECT {", ".join(sel)} FROM {table_sql} '
                          f'WHERE "{eff_from}" >= {ws} GROUP BY {day_from}')
            if rows is None:
                return {"backfilled": 0, "reason": "quality query failed"}
            with self.store.session(ctx) as s:
                for r in rows:
                    d = to_day(r[0])
                    n = int(r[1] or 0)
                    if d is None or n == 0:
                        continue
                    ts = captured(d)
                    null_rates = []
                    for name, null_idx, distinct_idx in specs:
                        nr = int(r[null_idx] or 0) / n
                        null_rates.append(nr)
                        self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_COL_NULL_RATE, round(nr, 6), column=name)
                        written += 1
                        if distinct_idx is not None:
                            self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_COL_DISTINCT,
                                            round(int(r[distinct_idx] or 0) / n, 6), column=name)
                            written += 1
                    self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_QUALITY_SCORE,
                                    round(100 * (1 - sum(null_rates) / len(null_rates)), 2))
                    written += 1

        # DQ-rule pass/fail is deliberately NOT backfilled. A rule's threshold/bounds are a
        # point-in-time choice (e.g. a range learned from current data); applying it to reconstructed
        # historical rows fabricates anachronistic "failures" that make a brand-new monitor look
        # broken. Only the metric FACTS above (volume / null-rate / distinct / quality score) carry
        # history — rules accrue real pass/fail from live runs going forward.
        return {"backfilled": written, "skipped_rules": []}

    def backfill_batch_quality(self, ctx, monitor_id, table_ref, connector, ref,  # noqa: ANN001
                               batch_id_column, batch_days) -> dict:
        """Seed per-load-day QUALITY (score + per-column null-rate / distinct) for a batch-control
        table, by scoring each day's loaded rows — grouped by the batch's load day (from
        `batch_days`: {batch_id: date}). ONE grouped query, idempotent, best-effort. Parallels
        backfill_scd2_quality but keyed by batch id instead of effective_from."""
        from datetime import date as _date

        from dvp.observability.freshness_sql import _sql_literal
        from dvp.services.table_metadata import scd2_date_lit

        if not batch_id_column or not batch_days:
            return {"backfilled": 0, "reason": "no batch-day map"}

        # Idempotency gate (same as SCD2 quality): a backfilled quality point carries a `backfill` tag.
        with self.store.session(ctx) as s:
            seen = s.execute(
                select(Metric.tags).where(
                    Metric.group_id == ctx.group_id,
                    Metric.table_ref == table_ref,
                    Metric.name == P.M_QUALITY_SCORE,
                )
            ).all()
        if any((t or {}).get("monitor_id") == monitor_id and (t or {}).get("backfill") for (t,) in seen):
            return {"backfilled": 0, "reason": "already seeded"}

        cols = connector.get_schema(ref)
        if not cols:
            return {"backfilled": 0, "reason": "no columns"}
        dialect = getattr(connector, "dialect", "sqlite")
        table_sql = connector.sql_ref(ref) if hasattr(connector, "sql_ref") else ref.fqn()
        col = batch_id_column.replace('"', '""')
        ids = ", ".join(_sql_literal(b) for b in batch_days)
        # map each batch id → its load day, so the per-day GROUP BY is exact (distinct too).
        whens = " ".join(f"WHEN {_sql_literal(b)} THEN {scd2_date_lit(dialect, d.isoformat())}"
                         for b, d in batch_days.items())
        day_expr = f'CASE "{col}" {whens} END'
        # Skip COUNT(DISTINCT) on large/binary/semi-structured columns (same rationale as SCD2).
        skip_distinct = _no_distinct_columns(connector, ref, cols, table_sql)
        frags, specs = _quality_col_aggs(cols, skip_distinct)
        sel = [f"{day_expr} AS d", "COUNT(*) AS n", *frags]
        try:
            rows = connector.execute(
                f'SELECT {", ".join(sel)} FROM {table_sql} WHERE "{col}" IN ({ids}) GROUP BY {day_expr}'
            ).rows
        except Exception:  # noqa: BLE001 — a failed query skips the backfill, never the run
            _log.warning("batch_quality_backfill_query_failed", exc_info=True)
            return {"backfilled": 0, "reason": "query failed"}

        def to_day(v):  # noqa: ANN001
            if isinstance(v, datetime):
                return v.date()
            if isinstance(v, _date):
                return v
            try:
                return _date.fromisoformat(str(v)[:10])
            except (ValueError, TypeError):
                return None

        written = 0
        with self.store.session(ctx) as s:
            for r in rows or []:
                d = to_day(r[0])
                n = int(r[1] or 0)
                if d is None or n == 0:
                    continue
                ts = datetime(d.year, d.month, d.day, tzinfo=UTC)
                null_rates = []
                for name, null_idx, distinct_idx in specs:
                    nr = int(r[null_idx] or 0) / n
                    null_rates.append(nr)
                    self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_COL_NULL_RATE, round(nr, 6), column=name)
                    written += 1
                    if distinct_idx is not None:
                        self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_COL_DISTINCT,
                                        round(min(1.0, int(r[distinct_idx] or 0) / n), 6), column=name)
                        written += 1
                self._bf_metric(s, ctx, ts, table_ref, monitor_id, P.M_QUALITY_SCORE,
                                round(100 * (1 - sum(null_rates) / len(null_rates)), 2))
                written += 1
        return {"backfilled": written}

    # ----- helpers -----
    @staticmethod
    def _load_monitor(s, ctx, monitor_id):  # noqa: ANN001
        m = s.get(Monitor, monitor_id)
        if m is None or m.group_id != ctx.group_id:
            raise NotFoundError("monitor not found", details={"id": monitor_id})
        return m

    @staticmethod
    def _prior_columns(s, ctx, monitor_id, table_ref):  # noqa: ANN001
        run = s.scalars(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor_id,
                MonitorRun.group_id == ctx.group_id,
                MonitorRun.table_ref == table_ref,
            )
            .order_by(MonitorRun.started_at.desc())
        ).first()
        if run and isinstance(run.ruleset_snapshot, dict):
            return run.ruleset_snapshot.get("columns")
        return None

    @staticmethod
    def _bf_metric(s, ctx, ts, table_ref, monitor_id, name, value, column=None):  # noqa: ANN001
        """Write a Metric row tagged `backfill` (so the backfill can gate on it and not double-seed).
        Otherwise identical to `_metric` — the column-history/pillar reads match on monitor_id/column
        and ignore the extra tag."""
        tags = {"monitor_id": monitor_id, "backfill": True}
        if column is not None:
            tags["column"] = column
        s.add(Metric(org_id=ctx.org_id, group_id=ctx.group_id, ts=ts, table_ref=table_ref,
                     name=name, value=value, tags=tags))

    @staticmethod
    def _metric(s, ctx, ts, table_ref, monitor_id, name, value, column=None, approx=False):  # noqa: ANN001
        tags = {"monitor_id": monitor_id}
        if column is not None:
            tags["column"] = column
        if approx:
            tags["approx"] = True  # the value came from an approximate (HLL) computation
        s.add(
            Metric(
                org_id=ctx.org_id,
                group_id=ctx.group_id,
                ts=ts,
                table_ref=table_ref,
                name=name,
                value=value,
                tags=tags,
            )
        )


class TableObservabilityService:
    def __init__(self, store: MetadataStore) -> None:
        self.store = store

    def list_tables(self, ctx: TenantContext, monitor_id: str) -> list[dict]:
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            mon = ProfilerService._load_monitor(s, ctx, monitor_id)
            load_type = getattr(mon, "load_type", "incremental")
            # One grouped pass: distinct tables + total scans + last scan time.
            stats_rows = s.execute(
                select(
                    MonitorRun.table_ref,
                    func.count(MonitorRun.id),
                    func.max(MonitorRun.started_at),
                )
                .where(
                    MonitorRun.monitor_id == monitor_id,
                    MonitorRun.group_id == ctx.group_id,
                    MonitorRun.table_ref.is_not(None),
                )
                .group_by(MonitorRun.table_ref)
            ).all()
            table_refs = [r[0] for r in stats_rows]
            if not table_refs:
                return []
            # Bulk-load everything the cards + notes need in a handful of grouped queries, instead
            # of ~5 queries per table (the old per-table _assemble/_resolve_pattern loop → N+1).
            latest_by = self._latest_metrics_bulk(s, ctx, monitor_id, table_refs)
            vol_by = self._volume_rows_bulk(s, ctx, monitor_id, table_refs)
            gaps_by = self._latest_gaps_bulk(s, ctx, monitor_id, table_refs)
            pat_by = self._resolve_patterns_bulk(s, ctx, table_refs, load_type)
            watermark_col = getattr(mon, "watermark_column", None)
            base_policy = dict(getattr(mon, "alert_policy", None) or {})
            out = []
            for table_ref, scan_count, last_scan in stats_rows:
                latest = latest_by.get(table_ref, {})
                vol_rows = vol_by.get(table_ref, [])
                gaps = gaps_by.get(table_ref, {})
                # Effective policy from the batch-loaded TableMetadata config — no per-table query.
                cfg = pat_by.get(table_ref, {}).get("config") or {}
                override = cfg.get("alert_policy") if isinstance(cfg, dict) else None
                policy = _merge_policy(base_policy, override if isinstance(override, dict) else None)
                cards, overall, score, _last = self._cards(
                    s, ctx, monitor_id, table_ref, latest, vol_rows, gaps, policy=policy
                )
                notes = self._notes(cards, vol_rows, gaps, watermark_col)
                pillars = {c["pillar"]: c["status"] for c in cards}
                if notes.pop("schema_unknown", False):
                    pillars["schema"] = "unknown"
                out.append(
                    {
                        "table_ref": table_ref,
                        "health": overall,
                        "score": score,
                        "pillars": pillars,
                        "scan_count": int(scan_count or 0),
                        "last_scanned": last_scan.isoformat() if last_scan else None,
                        "load_type": load_type,
                        "load_pattern": pat_by.get(table_ref, {}).get("load_pattern"),
                        **notes,
                    }
                )
            return out

    def _resolve_pattern(self, ctx: TenantContext, table_ref: str, load_type: str | None) -> dict:
        """Per-table load pattern (injected/auto/user record) overriding the monitor default."""
        from dvp.services.table_metadata import TableMetadataService

        return TableMetadataService(self.store).resolve(ctx, table_ref, load_type)

    def get_table_pillars(self, ctx: TenantContext, monitor_id: str, table_ref: str) -> dict:
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            monitor = ProfilerService._load_monitor(s, ctx, monitor_id)
            cards, overall, score, last = self._assemble(s, ctx, monitor_id, table_ref)
            gaps = self._latest_gaps(s, ctx, monitor_id, table_ref)
            meta = self._resolve_pattern(ctx, table_ref, getattr(monitor, "load_type", None))
            # Resolve where freshness actually comes from (mirrors runner._auto_freshness_column +
            # the observe fallbacks) so the UI can show "via <column> (auto · SCD2)" and offer a
            # change. explicit watermark > SCD2 effective_from > warehouse LAST_ALTERED > nothing.
            scd2_col = meta.get("effective_from_column") or meta.get("changed_at_column")
            # Same resolution as the runner: the convention's batch_control wins over a monitor-level
            # sql, and any <batch_ids> sql is batch_control.
            monitor_fresh = (getattr(monitor, "alert_policy", None) or {}).get("freshness") or {}
            conv_fresh: dict = {}
            for cid in (getattr(monitor, "metadata_convention_ids", None) or []):
                conv = s.get(MetadataConvention, cid)
                if conv and (conv.freshness or {}).get("sql"):
                    conv_fresh = conv.freshness
                    break
            if conv_fresh.get("source") in ("batch_control", "autosys"):
                fresh_cfg = conv_fresh
            elif monitor_fresh.get("source") == "autosys" or monitor_fresh.get("sql"):
                fresh_cfg = monitor_fresh
            else:
                fresh_cfg = conv_fresh
            from dvp.observability.freshness_sql import has_batch_token

            fsql = (fresh_cfg.get("sql") or "")
            if fresh_cfg.get("source") == "autosys":
                f_kind = "autosys"
                # Label with the box (+ task count) that loads this table.
                _box = fresh_cfg.get("box") or fresh_cfg.get("job")
                _tasks = fresh_cfg.get("tasks") or []
                f_col = (f"{_box} (+{len(_tasks)} task{'s' if len(_tasks) != 1 else ''})" if _tasks else _box)
            elif fresh_cfg.get("source") == "batch_control" or has_batch_token(fsql):
                f_kind = "batch_control"
                f_col = fresh_cfg.get("end_column")
            elif fresh_cfg.get("source") == "custom_sql" and fsql.strip():
                f_kind = "custom_sql"
                f_col = fresh_cfg.get("end_column") or fresh_cfg.get("begin_column")
            elif monitor.watermark_column:
                f_kind, f_col = "explicit", monitor.watermark_column
            elif meta.get("load_pattern") == "scd2" and scd2_col:
                f_kind, f_col = "auto_scd2", scd2_col
            elif gaps.get("freshness_source") == "last_altered":
                f_kind, f_col = "warehouse", None
            elif gaps.get("freshness_source") == "file_arrival":
                f_kind, f_col = "file_arrival", None
            else:
                f_kind, f_col = "none", None

            suggested = None
            if f_kind == "none":  # only offer a watermark when nothing drives freshness
                run = s.scalars(
                    select(MonitorRun)
                    .where(
                        MonitorRun.monitor_id == monitor_id,
                        MonitorRun.group_id == ctx.group_id,
                        MonitorRun.table_ref == table_ref,
                    )
                    .order_by(MonitorRun.started_at.desc())
                ).first()
                stored = (run.ruleset_snapshot or {}).get("columns", []) if run else []
                suggested = P.suggest_watermark(stored if isinstance(stored, list) else [])
                if suggested:
                    for card in cards:
                        if card["pillar"] == "freshness" and card["headline"] == "Not configured yet":
                            card["headline"] = f"{suggested['column']} looks like the load time"
                            card["detail"] = "Confirm it and the next check reads that column"
            # Surface a failed/running upstream load job on the freshness card, so a stale table
            # explains itself ("upstream job LOAD_X failed") instead of looking like a mystery.
            uj = gaps.get("upstream_job")
            rc = gaps.get("root_cause")
            fresh_card = next((c for c in cards if c["pillar"] == "freshness"), None)
            uj_bad = bool(uj and uj.get("status") and uj["status"] != "success")
            fresh_unhealthy = bool(fresh_card and fresh_card.get("status") != "healthy")
            notes = []
            if uj_bad:
                notes.append(f"Upstream job {uj.get('job') or 'job'} {uj['status']}")
            # Root cause points past the watched box to what actually failed — only worth showing
            # when there's a freshness problem (don't nag on a healthy table about an old failure).
            show_rc = bool(rc and rc.get("box") and (uj_bad or fresh_unhealthy))
            if show_rc:
                notes.append(f"root cause: upstream box {rc['box']} {rc.get('status') or 'failed'}")
            if fresh_card and notes:
                note = " · ".join(notes)
                fresh_card["detail"] = f"{fresh_card['detail']} · {note}" if fresh_card.get("detail") else note
                if uj:
                    fresh_card["upstream_job"] = uj
                if show_rc:
                    fresh_card["root_cause"] = rc
            return {
                "monitor_id": monitor_id,
                "table_ref": table_ref,
                "health": overall,
                "score": score,
                "last_profiled_at": last,
                "watermark_column": monitor.watermark_column,
                "suggested_watermark": suggested,
                "freshness_source_kind": f_kind,
                "freshness_column": f_col,
                "load_type": getattr(monitor, "load_type", "incremental"),
                "load_pattern": meta["load_pattern"],
                "load_pattern_source": meta.get("source"),
                "pattern_meta": meta,
                "pillars": cards,
                "query_shape": gaps.get("query_shape"),
                "queries": gaps.get("queries") or [],
                "lineage": LineageService(self.store).around(ctx, table_ref),
            }

    def set_point_excluded(self, ctx: TenantContext, point_id: str, excluded: bool) -> dict:
        """Exclude (or restore) a single observation point. Excluding removes it from the chart
        and from every baseline — the user's choice when a value is wrong (double load, missed
        load). History is kept, so it can be restored."""
        ctx.require(Permission.WRITE)
        with self.store.session(ctx) as s:
            m = s.get(Metric, point_id)
            if m is None or m.group_id != ctx.group_id:
                raise NotFoundError("data point not found", details={"id": point_id})
            m.excluded = bool(excluded)
            audit.record(
                s, ctx, "metric_point.exclude" if excluded else "metric_point.restore",
                entity_type="metric", entity_id=point_id,
                detail={"table_ref": m.table_ref, "metric": m.name, "ts": m.ts.isoformat() if m.ts else None},
            )
            return {"id": m.id, "excluded": m.excluded}

    def suggest_freshness(self, ctx: TenantContext, monitor_id: str, table_ref: str) -> dict:
        """Infer a freshness policy from this table's observed load times (the last_load metric
        history) — so the UI can auto-populate the deadline/cadence instead of guessing."""
        from dvp.observability import alertpolicy

        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            rows = self._metric_rows(s, ctx, monitor_id, table_ref, P.M_FRESHNESS_LAST_LOAD, limit=500)
        load_epochs = [float(v) for (_mid, _ts, v, _tags) in rows if v is not None]
        distinct = len({round(e) for e in load_epochs})
        suggestion = alertpolicy.infer_freshness(load_epochs)
        # A run schedule (cron) + deadline policy derived from the load times: check right after the
        # data lands and keep polling until it does — the "schedule from historical load time".
        schedule = alertpolicy.suggest_schedule(load_epochs)
        return {
            "suggestion": suggestion,
            "schedule": schedule,
            "loads_observed": distinct,
            "enough_history": suggestion is not None,
            "message": (
                None if suggestion is not None
                else f"Need at least 3 observed loads to infer a schedule (have {distinct}). "
                "Let the monitor run a few cycles, then try again."
            ),
        }

    def get_pillar_history(
        self,
        ctx: TenantContext,
        monitor_id: str,
        table_ref: str,
        pillar: str,
        limit: int = 1000,
        since_days: int | None = None,
    ) -> dict:
        ctx.require(Permission.READ)
        try:
            pil = P.Pillar(pillar)
        except ValueError as exc:
            raise ValidationError(
                "unknown pillar", details={"pillar": pillar, "allowed": [p.value for p in P.Pillar]}
            ) from exc
        metric_name = P.PILLAR_PRIMARY_METRIC[pil]
        with self.store.session(ctx) as s:
            mon = ProfilerService._load_monitor(s, ctx, monitor_id)
            # since_days: None/0 = all history; N = trailing N-day window. The UI defaults the
            # window to the monitor's configured lookback (monitor.lookback_days, default 30).
            if since_days == 0:
                since_days = None
            rows = self._metric_rows(
                s, ctx, monitor_id, table_ref, metric_name, limit, since_days=since_days
            )
            # chronological (oldest → newest) for charting
            chron = list(reversed(rows))
            values = [float(v) for _id, _ts, v, _t in chron if v is not None]
            if pil == P.Pillar.VOLUME:
                points = _weekday_volume_points(chron)
            else:
                points = _history_points_with_band(chron, values)
            anomalies = sum(1 for p in points if p.get("anomaly"))
            latest = points[-1] if points else {}
            # Volume has a companion "daily load" series (the SCD2 rows/day metric) — the chart shows
            # both total and daily. Looked up server-side so the frontend needn't know the metric name.
            daily = (
                self._daily_load_points(s, ctx, monitor_id, table_ref, since_days, limit)
                if pil == P.Pillar.VOLUME
                else None
            )
            # Freshness: the actual completed-load records → the frontend charts the load TIME-OF-DAY
            # ("loaded at 05:15"), and the tooltip shows batch id / begin / end / duration so a late
            # load is diagnosable. Prefer the batch-control records (rich); fall back to the plain
            # last-load metric for other sources (watermark/scd2 — no per-load detail).
            load_times = None
            if pil == P.Pillar.FRESHNESS:
                # Use the most recent run that actually carries batch-control records — a later
                # plain check/profile (no freshness_loads) must not drop the rich tooltip data.
                recent = s.scalars(
                    select(MonitorRun)
                    .where(
                        MonitorRun.monitor_id == monitor_id,
                        MonitorRun.group_id == ctx.group_id,
                        MonitorRun.table_ref == table_ref,
                    )
                    .order_by(MonitorRun.started_at.desc())
                    .limit(15)
                ).all()
                recs = next(
                    ((r.ruleset_snapshot or {}).get("freshness_loads") for r in recent
                     if (r.ruleset_snapshot or {}).get("freshness_loads")),
                    None,
                )
                if recs:
                    cutoff = utcnow() - timedelta(days=since_days) if since_days else None
                    load_times = []
                    for r in recs:
                        end_dt = _parse_ts(r["end"])
                        if cutoff is not None and end_dt < cutoff:
                            continue
                        load_times.append({
                            "ts": r["end"], "value": end_dt.timestamp(),
                            "batch_id": r.get("batch_id"), "begin": r.get("begin"),
                            "end": r.get("end"), "duration_seconds": r.get("duration_seconds"),
                        })
                else:
                    load_times = [
                        {"ts": ts.isoformat(), "value": float(v)}
                        for _id, ts, v, _t in reversed(
                            self._metric_rows(
                                s, ctx, monitor_id, table_ref, P.M_FRESHNESS_LAST_LOAD, limit, since_days=since_days
                            )
                        )
                        if v is not None
                    ]
            return {
                "monitor_id": monitor_id,
                "table_ref": table_ref,
                "pillar": pil.value,
                "metric": metric_name,
                "load_type": getattr(mon, "load_type", "incremental"),
                "points": points,
                "daily": daily,
                "load_times": load_times,
                "anomaly_count": anomalies,
                # the currently-expected band (for the "baseline" overlay + headline)
                "baseline": {
                    "median": latest.get("baseline"),
                    "lo": latest.get("lo"),
                    "hi": latest.get("hi"),
                },
            }

    def _daily_load_points(self, s, ctx, monitor_id, table_ref, since_days, limit):  # noqa: ANN001
        """The SCD2 `rows/day` metric observations as chart points — the daily-load companion to the
        total-volume pillar. The metric is created by the backfill with a known name, so this is a
        reliable server-side lookup (not a fragile client guess). Returns None when it doesn't exist."""
        from dvp.db.models import MetricDefinition, MetricObservation

        name = f"{table_ref.split('.')[-1]} rows/day"
        md = s.scalar(
            select(MetricDefinition).where(
                MetricDefinition.group_id == ctx.group_id,
                MetricDefinition.monitor_id == monitor_id,
                MetricDefinition.name == name,
            )
        )
        if md is None:
            return None
        q = select(MetricObservation).where(
            MetricObservation.metric_def_id == md.id,
            MetricObservation.group_id == ctx.group_id,
            MetricObservation.excluded == False,  # noqa: E712
        )
        if since_days:
            q = q.where(MetricObservation.captured_at >= utcnow() - timedelta(days=int(since_days)))
        obs = s.scalars(q.order_by(MetricObservation.captured_at.asc()).limit(limit)).all()
        return [
            {"id": o.id,
             "ts": (o.captured_at or o.business_date).isoformat(),
             "value": float(o.value)}
            for o in obs
            if o.value is not None and (o.captured_at or o.business_date)
        ]

    def get_table_columns(self, ctx: TenantContext, monitor_id: str, table_ref: str) -> list[dict]:
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            ProfilerService._load_monitor(s, ctx, monitor_id)
            # Latest schema snapshot's column list, if present.
            run = s.scalars(
                select(MonitorRun)
                .where(
                    MonitorRun.monitor_id == monitor_id,
                    MonitorRun.group_id == ctx.group_id,
                    MonitorRun.table_ref == table_ref,
                )
                .order_by(MonitorRun.started_at.desc())
            ).first()
            stored = (run.ruleset_snapshot or {}).get("columns", []) if run else []
            # Latest per-column metrics.
            latest = self._latest_column_metrics(s, ctx, monitor_id, table_ref)
            cols = []
            seen: set[str] = set()

            def _series(metric, col_name):  # noqa: ANN001,ANN202
                rows = self._metric_rows(s, ctx, monitor_id, table_ref, metric, 400, column=col_name)
                return [float(v) for _id, _ts, v, _t in rows if v is not None]

            def _median(xs):  # noqa: ANN001,ANN202
                sv = sorted(xs)
                n = len(sv)
                return sv[n // 2] if n % 2 else (sv[n // 2 - 1] + sv[n // 2]) / 2

            def _attention(col_name):  # noqa: ANN001,ANN202
                """Per-column 'needs a look' marker (so the UI doesn't make the user click every
                column). Returns (flag, kind, reason); the UI colors by kind. Kinds, in priority:
                  null_spike        — a null-rate spike well above the column's own baseline
                  cardinality_drift — distinct-ratio moved materially (a new/changed value mix)."""
                nvals = _series(P.M_COL_NULL_RATE, col_name)
                if len(nvals) >= 5:
                    med, mx = _median(nvals), max(nvals)
                    if mx >= 0.10 and mx >= med + 0.10:  # ≥10pp null-rate spike above baseline
                        return True, "null_spike", f"null-rate spiked to {mx * 100:.0f}% (baseline {med * 100:.0f}%)"
                dvals = _series(P.M_COL_DISTINCT, col_name)
                if len(dvals) >= 5:
                    dmed = _median(dvals)
                    if dmed > 0:
                        ext = max(dvals, key=lambda v: abs(v - dmed))
                        rel = abs(ext - dmed) / dmed
                        if rel >= 0.15 and abs(ext - dmed) > 1e-9:  # ≥15% distinct-ratio move
                            return True, "cardinality_drift", (
                                f"cardinality drift: distinct-ratio moved {rel * 100:.0f}% from baseline"
                            )
                return False, None, None

            for item in stored:
                name = item["name"] if isinstance(item, dict) else item
                seen.add(name)
                data_type = item.get("data_type") if isinstance(item, dict) else None
                stats = latest.get(name, {})
                attn, kind, reason = _attention(name)
                cols.append(
                    {
                        "column": name,
                        "data_type": data_type,
                        "null_rate": stats.get(P.M_COL_NULL_RATE),
                        "distinct_ratio": stats.get(P.M_COL_DISTINCT),
                        "distinct_approx": bool(stats.get("__distinct_approx")),
                        "attention": attn,
                        "attention_kind": kind,
                        "attention_reason": reason,
                    }
                )
            # Include any column that has metrics but isn't in the latest schema list.
            for name in latest:
                if name not in seen:
                    attn, kind, reason = _attention(name)
                    cols.append(
                        {
                            "column": name,
                            "null_rate": latest[name].get(P.M_COL_NULL_RATE),
                            "distinct_ratio": latest[name].get(P.M_COL_DISTINCT),
                            "distinct_approx": bool(latest[name].get("__distinct_approx")),
                            "attention": attn,
                            "attention_kind": kind,
                            "attention_reason": reason,
                        }
                    )
            return cols

    def get_column_history(
        self, ctx: TenantContext, monitor_id: str, table_ref: str, column: str, limit: int = 100
    ) -> dict:
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            ProfilerService._load_monitor(s, ctx, monitor_id)
            series: dict[str, list[dict]] = {}
            for metric_name in (P.M_COL_NULL_RATE, P.M_COL_DISTINCT):
                rows = self._metric_rows(
                    s, ctx, monitor_id, table_ref, metric_name, limit, column=column
                )
                series[metric_name] = [
                    {"ts": ts.isoformat(), "value": v} for _id, ts, v, _t in reversed(rows)
                ]
            return {
                "monitor_id": monitor_id,
                "table_ref": table_ref,
                "column": column,
                "metrics": series,
            }

    def get_rules_history(
        self, ctx: TenantContext, monitor_id: str, table_ref: str, since_days: int | None = None
    ) -> dict:
        """Per-day DQ-rule health for the table: of the rule checks that ran each day, how many
        passed. Feeds the 'DQ rules — passing %' trend (distinct from the null-rate chart). Uses the
        latest result per (rule, day) so re-evaluating a rule the same day doesn't skew the ratio."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            ProfilerService._load_monitor(s, ctx, monitor_id)
            rule_ids = [
                r.id for r in s.scalars(
                    select(DQRule).where(
                        DQRule.monitor_id == monitor_id,
                        DQRule.group_id == ctx.group_id,
                        DQRule.is_deleted == False,  # noqa: E712
                        or_(DQRule.table_ref == table_ref, DQRule.table_ref.is_(None)),
                    )
                ).all()
            ]
            if not rule_ids:
                return {"points": [], "rule_count": 0}
            q = select(RuleResult.created_at, RuleResult.passed, RuleResult.dq_rule_id).where(
                RuleResult.dq_rule_id.in_(rule_ids)
            )
            if since_days:
                q = q.where(RuleResult.created_at >= utcnow() - timedelta(days=int(since_days)))
            rows = s.execute(q.order_by(RuleResult.created_at.asc())).all()
        # latest result per (day, rule) → then aggregate pass/total per day
        per_day: dict[str, dict] = {}
        for created_at, passed, rule_id in rows:
            day = created_at.date().isoformat()
            per_day.setdefault(day, {})[rule_id] = bool(passed)  # ascending → last wins
        points = []
        for day in sorted(per_day):
            res = per_day[day]
            total = len(res)
            passed = sum(1 for ok in res.values() if ok)
            points.append({
                "ts": f"{day}T00:00:00+00:00",
                "value": round(100 * passed / total, 1) if total else None,
                "passed": passed, "failed": total - passed, "total": total,
            })
        return {"points": points, "rule_count": len(rule_ids)}

    # ----- internal -----
    def _assemble(self, s, ctx, monitor_id, table_ref):  # noqa: ANN001
        """Single-table pillar assembly: fetch the three inputs then build the cards. The
        many-table list path fetches those inputs in bulk and calls `_cards` directly."""
        latest = self._latest_metrics(s, ctx, monitor_id, table_ref)
        vol_rows = self._metric_rows(s, ctx, monitor_id, table_ref, P.M_VOLUME_ROWS, limit=400)
        gaps = self._latest_gaps(s, ctx, monitor_id, table_ref)
        return self._cards(s, ctx, monitor_id, table_ref, latest, vol_rows, gaps)

    def _cards(self, s, ctx, monitor_id, table_ref, latest, vol_rows, gaps, policy=None):  # noqa: ANN001
        """Build the pillar cards from already-fetched inputs (no DB reads except cheap cached
        Monitor/policy lookups). Shared by the single-table and bulk paths. `policy` is the
        table's effective alert policy; the bulk path pre-resolves it (from the batch-loaded
        TableMetadata) so no per-table policy query runs — pass None to resolve lazily."""
        _policy_cache = {"val": policy}

        def _policy():
            if _policy_cache["val"] is None:
                mon = s.get(Monitor, monitor_id)
                _policy_cache["val"] = _effective_policy(s, ctx.group_id, mon, table_ref) if mon else {}
            return _policy_cache["val"]

        prior_volume = vol_rows[1][2] if len(vol_rows) > 1 else None
        from dvp.observability.anomaly import detect_weekday_volume

        weekday = detect_weekday_volume(
            [(ts, v) for _id, ts, v, _tags in reversed(vol_rows) if v is not None]
        ).as_dict()

        lag = latest.get(P.M_FRESHNESS_LAG)
        last_load = latest.get(P.M_FRESHNESS_LAST_LOAD)
        quality = latest.get(P.M_QUALITY_SCORE)
        # The latest scan is the truth. An older lag must not hide a watermark we could not read.
        if gaps.get("freshness_gap"):
            lag, last_load = None, None
        if gaps.get("quality_gap"):
            quality = None
        fresh_reason = gaps.get("freshness_gap")
        if not fresh_reason and lag is None and last_load is None:
            monitor = s.get(Monitor, monitor_id)
            watermark = (
                monitor.watermark_column
                if monitor is not None and monitor.group_id == ctx.group_id
                else None
            )
            if watermark:
                # The watermark is set. "Not configured yet" sends the owner back to setup.
                fresh_reason = f"No scan has read {watermark}"
        quality_reason = gaps.get("quality_gap")
        scanned = (
            latest.get(P.M_VOLUME_ROWS) is not None or latest.get(P.M_SCHEMA_COLS) is not None
        )
        if not quality_reason and quality is None and scanned:
            # A row count is not a quality score. "Not configured yet" sends them to setup.
            if gaps.get("query_shape") == "check":
                quality_reason = "The last check did not score columns"
            else:
                quality_reason = "No scan has scored quality"
        schema_card = P.schema_card(
            latest.get(P.M_SCHEMA_COLS),
            latest.get(P.M_SCHEMA_DRIFT),
            {},
            changes=gaps.get("schema_changes"),
            columns=gaps.get("columns"),
        )
        # Apply the monitor's per-kind schema severity policy (added/removed/type_changed).
        changes = gaps.get("schema_changes")
        if changes and schema_card.get("status") in ("warning", "critical"):
            from dvp.observability import alertpolicy

            sev = alertpolicy.schema_severity(_policy(), changes)
            if sev is None:  # every changed kind is set to "ignore"
                schema_card["status"] = P.Health.HEALTHY.value
                schema_card["detail"] = "schema changes ignored by policy"
            else:
                schema_card["status"] = P.Health.CRITICAL.value if sev == "critical" else P.Health.WARNING.value
        # Cadence-driven thresholds: when the load frequency was detected from history (e.g. every
        # ~6h), scale warn/critical to it so a 6-hourly table isn't flagged stale at 24h and a daily
        # one isn't missed. Generic heuristic (1.5× warn / 3× crit), not tool-specific.
        cadence_s = gaps.get("freshness_cadence_seconds")
        fresh_config: dict = {}
        if cadence_s and lag is not None:
            cad_h = cadence_s / 3600
            fresh_config = {"warn_hours": max(1.0, cad_h * 1.5), "crit_hours": max(2.0, cad_h * 3)}
        freshness_card = P.freshness_card(lag, last_load, fresh_config, reason=fresh_reason)
        if cadence_s and freshness_card.get("configured"):
            from dvp.observability.freshness_sql import cadence_label

            lbl = cadence_label(cadence_s)
            if lbl:
                detail = freshness_card.get("detail")
                freshness_card["detail"] = f"{detail} · loads {lbl}" if detail else f"loads {lbl}"
        # Deadline-mode freshness: judge against the wall-clock deadline, not raw staleness.
        if last_load is not None:
            from dvp.observability import alertpolicy

            fpolicy = _policy()
            if str(alertpolicy.resolve(fpolicy)["freshness"].get("mode")) == "deadline":
                status, detail = alertpolicy.freshness_status(lag, last_load, utcnow().timestamp(), fpolicy)
                freshness_card["status"] = status
                freshness_card["configured"] = True
                if detail:
                    freshness_card["detail"] = detail
        cards = [
            freshness_card,
            P.volume_card(latest.get(P.M_VOLUME_ROWS), prior_volume, {}, weekday=weekday),
            schema_card,
            P.quality_card(quality, {}, reason=quality_reason),
        ]
        overall = P.worst([P.Health(c["status"]) for c in cards]).value
        score = P.overall_score(cards)
        last = latest.get("__last_ts__")
        return cards, overall, score, last

    def _notes(self, cards, vol_rows, gaps, watermark_col) -> dict:  # noqa: ANN001
        """Per-table 'what's missing' sentences, computed server-side from data already in hand —
        the same notes the UI used to derive via a per-table API call (now eliminated). Returns a
        dict with any of: schema_note, volume_note, freshness_note, quality_note (+ schema_unknown
        when the type-gap should flip the schema pillar to unknown, mirroring the old UI behaviour)."""
        by = {c["pillar"]: c for c in cards}
        cols = gaps.get("columns")
        notes: dict = {}
        # Schema: types were never recorded → a type change would go unseen.
        sc = by.get("schema", {})
        if sc.get("status") in ("healthy", "unknown") and isinstance(cols, list) and cols \
                and not any((c.get("data_type") or c.get("type")) for c in cols):
            notes["schema_note"] = _TYPE_GAP_NOTE
            notes["schema_unknown"] = True
        # Volume: weekday baseline still learning.
        if by.get("volume", {}).get("status") == "healthy":
            vn = _volume_gap_sentence(vol_rows)
            if vn:
                notes["volume_note"] = vn
        # Freshness: not yet configured — explain why / suggest a column.
        fc = by.get("freshness", {})
        if fc.get("status") == "unknown":
            hl = fc.get("headline")
            if hl and hl != "Not configured yet":
                notes["freshness_note"] = hl
            elif watermark_col:
                notes["freshness_note"] = f"No scan has read {watermark_col}"
            else:
                sug = P.suggest_watermark(cols or [])
                if sug:
                    notes["freshness_note"] = f"{sug['column']} looks like the load time"
        # Quality: not scored yet — reason already on the card headline.
        qc = by.get("quality", {})
        if qc.get("status") == "unknown":
            hl = qc.get("headline")
            if hl and hl != "Not configured yet":
                notes["quality_note"] = hl
        return notes

    def _latest_gaps(self, s, ctx, monitor_id, table_ref) -> dict:  # noqa: ANN001
        run = s.scalars(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor_id,
                MonitorRun.group_id == ctx.group_id,
                MonitorRun.table_ref == table_ref,
            )
            .order_by(MonitorRun.started_at.desc())
        ).first()
        return self._gaps_from_run(run)

    def _gaps_from_run(self, run) -> dict:  # noqa: ANN001
        snap = run.ruleset_snapshot if run and isinstance(run.ruleset_snapshot, dict) else {}
        return {
            "freshness_gap": snap.get("freshness_gap"),
            "quality_gap": snap.get("quality_gap"),
            "schema_changes": snap.get("schema_changes"),
            "query_shape": snap.get("query_shape"),
            "queries": snap.get("queries") or [],
            "columns": snap.get("columns"),
            "freshness_source": snap.get("freshness_source"),
            "freshness_cadence_seconds": snap.get("freshness_cadence_seconds"),
            "upstream_job": snap.get("upstream_job"),
            "root_cause": snap.get("root_cause"),
        }

    def _latest_metrics(self, s, ctx, monitor_id, table_ref) -> dict:  # noqa: ANN001
        """Latest value per table-level metric name (ignores per-column metrics). Bounded to the
        table-level metric names in SQL so wide tables' per-column history is never fetched."""
        rows = s.execute(
            select(Metric.name, Metric.value, Metric.ts, Metric.tags)
            .where(
                Metric.group_id == ctx.group_id,
                Metric.table_ref == table_ref,
                Metric.name.in_(_TABLE_LEVEL_METRICS),
            )
            .order_by(Metric.ts.asc())
        ).all()
        out: dict = {}
        last_ts = None
        for name, value, ts, tags in rows:
            if (tags or {}).get("monitor_id") != monitor_id:
                continue
            if (tags or {}).get("column") is not None:
                continue
            out[name] = value  # ascending order → ends on latest
            last_ts = ts.isoformat()
        if last_ts:
            out["__last_ts__"] = last_ts
        return out

    # ----------------------------- bulk loaders (one query for ALL tables) -----------------------
    def _latest_metrics_bulk(self, s, ctx, monitor_id, table_refs) -> dict:  # noqa: ANN001
        """{table_ref: latest-table-level-metrics} for every table in one query (vs one per table)."""
        rows = s.execute(
            select(Metric.table_ref, Metric.name, Metric.value, Metric.ts, Metric.tags)
            .where(
                Metric.group_id == ctx.group_id,
                Metric.table_ref.in_(table_refs),
                Metric.name.in_(_TABLE_LEVEL_METRICS),
            )
            .order_by(Metric.ts.asc())
        ).all()
        out: dict = {t: {} for t in table_refs}
        for table_ref, name, value, ts, tags in rows:
            if (tags or {}).get("monitor_id") != monitor_id or (tags or {}).get("column") is not None:
                continue
            d = out.setdefault(table_ref, {})
            d[name] = value  # ascending → ends on latest
            d["__last_ts__"] = ts.isoformat()
        return out

    def _volume_rows_bulk(self, s, ctx, monitor_id, table_refs, limit=400) -> dict:  # noqa: ANN001
        """{table_ref: [(id, ts, value, tags) newest-first, up to `limit`]} for volume, one query."""
        rows = s.execute(
            select(Metric.id, Metric.ts, Metric.value, Metric.tags, Metric.table_ref)
            .where(
                Metric.group_id == ctx.group_id,
                Metric.table_ref.in_(table_refs),
                Metric.name == P.M_VOLUME_ROWS,
                Metric.excluded.is_(False),
            )
            .order_by(Metric.ts.desc())
        ).all()
        out: dict = {t: [] for t in table_refs}
        for mid, ts, value, tags, table_ref in rows:
            if (tags or {}).get("monitor_id") != monitor_id or (tags or {}).get("column") is not None:
                continue
            bucket = out.setdefault(table_ref, [])
            if len(bucket) < limit:
                bucket.append((mid, ts, value, tags))
        return out

    def _latest_gaps_bulk(self, s, ctx, monitor_id, table_refs) -> dict:  # noqa: ANN001
        """{table_ref: gaps-dict from the latest run} for every table, one query (vs one per table)."""
        runs = s.scalars(
            select(MonitorRun)
            .where(
                MonitorRun.monitor_id == monitor_id,
                MonitorRun.group_id == ctx.group_id,
                MonitorRun.table_ref.in_(table_refs),
            )
            .order_by(MonitorRun.started_at.desc())
        ).all()
        seen: dict = {}
        for run in runs:  # newest-first → first per table wins
            if run.table_ref not in seen:
                seen[run.table_ref] = run
        return {t: self._gaps_from_run(seen.get(t)) for t in table_refs}

    def _resolve_patterns_bulk(self, s, ctx, table_refs, load_type) -> dict:  # noqa: ANN001
        """{table_ref: metadata-dict} for every table in one query (vs a session+query per table)."""
        from dvp.db.models import TableMetadata
        from dvp.services.table_metadata import _dict, default_pattern_for

        rows = s.scalars(
            select(TableMetadata).where(
                TableMetadata.group_id == ctx.group_id,
                TableMetadata.table_ref.in_(table_refs),
            )
        ).all()
        found = {r.table_ref: _dict(r) for r in rows}
        default = {
            "load_pattern": default_pattern_for(load_type),
            "source": "monitor_default",
            "resolved_from": "monitor",
        }
        return {t: found.get(t, {"table_ref": t, **default}) for t in table_refs}

    def _metric_rows(
        self, s, ctx, monitor_id, table_ref, metric_name, limit, column=None, since_days=None
    ):  # noqa: ANN001
        """Return up to `limit` rows (id, ts, value, tags) for one metric, newest first.
        User-excluded points are dropped so they don't skew the chart or baseline (the user's
        choice to remove a wrong value — e.g. a double load or a missed load).
        `since_days` restricts to the trailing window (None = all history)."""
        q = select(Metric.id, Metric.ts, Metric.value, Metric.tags).where(
            Metric.group_id == ctx.group_id,
            Metric.table_ref == table_ref,
            Metric.name == metric_name,
            Metric.excluded.is_(False),
        )
        if since_days:
            q = q.where(Metric.ts >= utcnow() - timedelta(days=int(since_days)))
        rows = s.execute(q.order_by(Metric.ts.desc())).all()
        filtered = []
        for mid, ts, value, tags in rows:
            if (tags or {}).get("monitor_id") != monitor_id:
                continue
            if (tags or {}).get("column") != column:  # exact match (None == table-level)
                continue
            filtered.append((mid, ts, value, tags))
            if len(filtered) >= limit:
                break
        return filtered

    def _latest_column_metrics(self, s, ctx, monitor_id, table_ref) -> dict:  # noqa: ANN001
        rows = s.execute(
            select(Metric.name, Metric.value, Metric.ts, Metric.tags)
            .where(
                Metric.group_id == ctx.group_id,
                Metric.table_ref == table_ref,
                Metric.name.in_([P.M_COL_NULL_RATE, P.M_COL_DISTINCT]),
            )
            .order_by(Metric.ts.asc())
        ).all()
        out: dict = {}
        for name, value, _ts, tags in rows:
            if (tags or {}).get("monitor_id") != monitor_id:
                continue
            col = (tags or {}).get("column")
            if col is None:
                continue
            out.setdefault(col, {})[name] = value
            if name == P.M_COL_DISTINCT and (tags or {}).get("approx"):
                out[col]["__distinct_approx"] = True
        return out


class RuleEvaluationService:
    """Capture and serve custom/built-in DQ rule results and their metrics.

    A rule evaluation (computed by the executor, pushdown SQL, or pushed in for testing)
    becomes a `rule_result` row plus a unified `metric` row named ``rule.<rule_id>`` so a
    rule's value is charted alongside the pillar metrics (docs/design/10 §5).
    """

    def __init__(self, store: MetadataStore) -> None:
        self.store = store

    def record_result(
        self, ctx: TenantContext, monitor_id: str, rule_id: str, result: dict
    ) -> dict:
        ctx.require(Permission.WRITE)
        now = _parse_ts(result["ts"]) if result.get("ts") else utcnow()
        with self.store.session(ctx) as s:
            rule = RuleService._load_rule(s, ctx, monitor_id, rule_id)
            table_ref = result.get("table_ref") or rule.table_ref
            metric_value = result.get("metric_value")
            threshold = result.get("threshold")
            if threshold is None:
                threshold = (rule.config or {}).get("threshold")
            passed = result.get("passed")
            if passed is None:
                # Derive: violation-count style (pass when value <= threshold).
                if metric_value is not None and threshold is not None:
                    passed = float(metric_value) <= float(threshold)
                else:
                    passed = True

            rr = RuleResult(
                monitor_run_id=result.get("run_id"),
                dq_rule_id=rule_id,
                rule_version=rule.version,
                passed=bool(passed),
                metric_value=metric_value,
                threshold=threshold,
                observed=result.get("observed") or {},
                table_ref=table_ref,
                bad_sample_ref=result.get("bad_sample_ref"),
                created_at=now,
            )
            s.add(rr)

            if metric_value is not None:
                s.add(
                    Metric(
                        org_id=ctx.org_id,
                        group_id=ctx.group_id,
                        ts=now,
                        table_ref=table_ref,
                        name=f"{RULE_METRIC_PREFIX}{rule_id}",
                        value=float(metric_value),
                        tags={
                            "monitor_id": monitor_id,
                            "rule_id": rule_id,
                            "rule_name": rule.name,
                            "severity": rule.severity,
                            "dimension": (rule.config or {}).get("dimension", "quality"),
                            "table_ref": table_ref,
                        },
                    )
                )
            audit.record(
                s,
                ctx,
                "rule.result",
                entity_type="dq_rule",
                entity_id=rule_id,
                detail={"passed": bool(passed), "value": metric_value, "table": table_ref},
            )
            rule_name = rule.name
            rule_severity = rule.severity
            rule_state = rule.state
            rule_dim = (rule.config or {}).get("dimension", "quality")
            observed = rr.observed or {}
            result = {
                "rule_id": rule_id,
                "monitor_id": monitor_id,
                "table_ref": table_ref,
                "passed": bool(passed),
                "metric_value": metric_value,
                "threshold": threshold,
                "ts": now.isoformat(),
                "failing_keys": [] if passed else list(observed.get("failing_keys") or []),
                "sample_sql": None if passed else observed.get("sample_sql"),
            }
        # A failing rule opens an incident (deduped); a passing one resolves it — but ONLY for
        # accepted rules. Suggested rules are evaluated for visibility (so the panel shows Pass/Fail
        # instead of "No data"), yet must not alert until the user accepts them.
        if rule_state in ("enabled", "active"):
            from dvp.observability.incidents import IncidentService

            inc = IncidentService(self.store)
            key = f"rule:{rule_id}"
            if not bool(passed):
                inc.open_or_update(
                    ctx,
                    monitor_id=monitor_id,
                    table_ref=table_ref,
                    dedup_key=key,
                    kind="rule",
                    dimension=rule_dim,
                    severity=rule_severity,
                    dq_rule_id=rule_id,
                    summary=f"Rule '{rule_name}' failed on {(table_ref or '').split('.')[-1]}: "
                    f"value {metric_value} vs threshold {threshold}",
                    evidence={
                        "rule_id": rule_id,
                        "rule_name": rule_name,
                        "value": metric_value,
                        "threshold": threshold,
                        "failing_keys": result["failing_keys"],
                        "sample_sql": result["sample_sql"],
                    },
                )
            else:
                inc.resolve_by_key(ctx, key)
        return result

    def history(self, ctx: TenantContext, monitor_id: str, rule_id: str, limit: int = 100) -> dict:
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            RuleService._load_rule(s, ctx, monitor_id, rule_id)
            rows = s.scalars(
                select(RuleResult)
                .where(RuleResult.dq_rule_id == rule_id)
                .order_by(RuleResult.created_at.desc())
                .limit(limit)
            ).all()
            points = [
                {
                    "ts": r.created_at.isoformat(),
                    "value": r.metric_value,
                    "passed": r.passed,
                    "threshold": r.threshold,
                }
                for r in reversed(rows)  # chronological
            ]
            return {"monitor_id": monitor_id, "rule_id": rule_id, "points": points}

    def rules_for_table(self, ctx: TenantContext, monitor_id: str, table_ref: str) -> list[dict]:
        """Rules bound to this table (or monitor-wide) with their latest result."""
        ctx.require(Permission.READ)
        with self.store.session(ctx) as s:
            ProfilerService._load_monitor(s, ctx, monitor_id)
            rules = s.scalars(
                select(DQRule).where(
                    DQRule.monitor_id == monitor_id,
                    DQRule.group_id == ctx.group_id,
                    DQRule.is_deleted == False,  # noqa: E712
                    or_(DQRule.table_ref == table_ref, DQRule.table_ref.is_(None)),
                )
            ).all()
            out = []
            for rule in rules:
                latest = s.scalars(
                    select(RuleResult)
                    .where(RuleResult.dq_rule_id == rule.id)
                    .order_by(RuleResult.created_at.desc())
                    .limit(1)
                ).first()
                d = _rule_dict(rule)
                d["latest"] = (
                    {
                        "passed": latest.passed,
                        "metric_value": latest.metric_value,
                        "threshold": latest.threshold,
                        "ts": latest.created_at.isoformat(),
                        "failing_keys": []
                        if latest.passed
                        else list((latest.observed or {}).get("failing_keys") or []),
                        "sample_sql": None
                        if latest.passed
                        else (latest.observed or {}).get("sample_sql"),
                    }
                    if latest
                    else None
                )
                out.append(d)
            return out
