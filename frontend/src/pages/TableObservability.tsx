import { Fragment, useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api";
import type { ColumnStat, HistoryPoint, Incident, PillarCard, TablePillars } from "../types";
import { Button, Card, HealthBadge, honestyBadge, Modal, Spinner } from "../components/ui";
import { TrendChart } from "../components/TrendChart";
import { fmtDate, fmtDateTime, hourOfDayInTz, tzLabel, utcHhmmToTz } from "../tz";
import { RulesPanel } from "../components/RulesPanel";
import { IncidentList } from "../components/IncidentList";
import { TYPE_GAP, qualityGapSentence, suggestWatermark, volumeGapSentence } from "./MonitorDetail";

const PATTERN_LABEL: Record<string, string> = {
  append: "append-only",
  cdc: "upsert / CDC",
  full_snapshot: "full snapshot",
  scd2: "SCD type 2",
  partitioned: "partitioned",
  reference: "reference",
  unknown: "unknown",
};
const PATTERN_COLOR: Record<string, string> = {
  append: "bg-sky-100 text-sky-700",
  cdc: "bg-teal/10 text-teal-700",
  full_snapshot: "bg-amber-100 text-amber-700",
  scd2: "bg-violet-100 text-violet-700",
  partitioned: "bg-indigo-100 text-indigo-700",
  reference: "bg-slate-200 text-slate-600",
  unknown: "bg-slate-100 text-slate-500",
};

function LoadPatternControl({
  tableRef,
  pattern,
  source,
  onChange,
}: {
  tableRef: string;
  pattern: string;
  source?: string;
  onChange: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const injected = source && !["user", "auto", "monitor_default"].includes(source);
  const set = async (p: string) => {
    setEditing(false);
    await api.setTableMetadata(tableRef, { load_pattern: p }).catch(() => undefined);
    onChange();
  };
  if (editing)
    return (
      <select
        autoFocus
        defaultValue={pattern}
        onBlur={() => setEditing(false)}
        onChange={(e) => set(e.target.value)}
        className="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[11px]"
      >
        {Object.keys(PATTERN_LABEL).map((p) => (
          <option key={p} value={p}>
            {PATTERN_LABEL[p]}
          </option>
        ))}
      </select>
    );
  return (
    <button
      onClick={() => setEditing(true)}
      title={injected ? `load pattern injected by ${source}` : "load pattern (click to change)"}
      className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${PATTERN_COLOR[pattern] ?? PATTERN_COLOR.unknown}`}
    >
      {PATTERN_LABEL[pattern] ?? pattern}
      {injected && <span className="ml-1 opacity-60">· via {source}</span>}
    </button>
  );
}

const PILLAR_LABEL: Record<string, string> = {
  freshness: "Freshness",
  volume: "Volume",
  schema: "Schema",
  quality: "Quality/Distribution",
};

const PILLAR_COLOR: Record<string, string> = {
  freshness: "#17a2b8",
  volume: "#6366f1",
  schema: "#0ea5e9",
  quality: "#f59e0b",
};

// Plain-language explanation shown on the ⓘ hover for each pillar tile.
const PILLAR_INFO: Record<string, string> = {
  freshness:
    "How recently the table was loaded. We track the lag between now and the latest row; a growing lag means data has stopped arriving on time.",
  volume:
    "How many rows the table holds and how many arrive each day. A sudden spike (double load) or drop (missed load) versus the expected band is flagged as unusual.",
  schema:
    "The table's structure — its columns, their data types and nullability. A change here (a column added, dropped, renamed or re-typed) is flagged so downstream breakage is caught early.",
  quality:
    "Completeness and distribution of the data. The quality score is 100 × (1 − average NULL rate); the distribution charts track each column's NULL rate and distinct-value ratio over time, so you can spot a field that is going missing or losing variety.",
};

// Quality-score health cut-offs drawn as reference lines (matches the pillar status coloring,
// pillars.py: warn_score 95 / crit_score 80).
const QUALITY_THRESHOLDS = [
  { value: 95, label: "warn 95", color: "#f59e0b" },
  { value: 80, label: "crit 80", color: "#ef4444" },
];
// Direction of "bad" per pillar, so a delta arrow can color itself (freshness lag up = bad, quality
// score up = good; volume/schema have no single direction).
const HIGHER_IS_BAD: Record<string, boolean | undefined> = {
  quality: false,
  freshness: true,
  volume: undefined,
  schema: undefined,
};

// A circled "i" that reveals a plain-language explanation on hover (keyboard-focusable too).
function InfoDot({ text, className = "" }: { text: string; className?: string }) {
  return (
    <span className={`group relative inline-flex ${className}`}>
      <span
        tabIndex={0}
        role="img"
        aria-label={text}
        className="inline-flex h-4 w-4 cursor-help items-center justify-center rounded-full border border-slate-300 text-[10px] font-semibold leading-none text-slate-400 hover:border-slate-400 hover:text-slate-600 focus:outline-none focus:ring-1 focus:ring-slate-400"
      >
        i
      </span>
      <span className="pointer-events-none absolute left-1/2 top-5 z-30 hidden w-64 -translate-x-1/2 rounded-md bg-navy px-3 py-2 text-left text-[11px] font-normal normal-case leading-snug text-white shadow-lg group-hover:block group-focus-within:block">
        {text}
      </span>
    </span>
  );
}

// Per-column attention markers — one color per signal kind so issues are scannable at a glance.
const ATTENTION_STYLE: Record<string, { color: string; label: string }> = {
  null_spike: { color: "#f59e0b", label: "null spike" },
  cardinality_drift: { color: "#8b5cf6", label: "drift" },
  type_change: { color: "#3b82f6", label: "type change" },
  all_null: { color: "#ef4444", label: "all null" },
};
function attentionStyle(kind: string | null | undefined): { color: string; label: string } {
  return ATTENTION_STYLE[kind ?? ""] ?? { color: "#f59e0b", label: "attention" };
}

function LineageSide({
  title,
  rows,
}: {
  title: string;
  rows?: { name: string; hops: number }[];
}) {
  if (!rows || rows.length === 0) return null;
  return (
    <div className="mt-3">
      <div className="text-xs font-medium uppercase tracking-wide text-slate-400">{title}</div>
      <ul className="mt-1 space-y-1">
        {rows.map((row) => (
          <li key={`${title}-${row.name}`} className="text-sm text-navy">
            {row.name.split(".").slice(-1)[0]}
            <span className="ml-2 text-xs text-slate-400">
              {row.hops} hop{row.hops === 1 ? "" : "s"}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function offeredFreshness(
  pillars: PillarCard[],
  suggestion: { column: string } | null,
  watermark: string | null | undefined,
): PillarCard[] {
  if (watermark || !suggestion) return pillars;
  return pillars.map((card) => {
    if (card.pillar !== "freshness" || card.headline !== "Not configured yet") return card;
    return {
      ...card,
      status: "unknown",
      headline: `${suggestion.column} looks like the load time`,
      detail: "Confirm it and the next check reads that column",
      configured: true,
    };
  });
}

function thinVolume(pillars: PillarCard[], points: HistoryPoint[] | undefined): PillarCard[] {
  if (!points || points.length === 0) return pillars;
  return pillars.map((card) => {
    if (card.pillar !== "volume" || card.detail !== "not enough history to alert") return card;
    const detail = volumeGapSentence(points);
    return detail ? { ...card, detail } : card;
  });
}

function unscoredQuality(pillars: PillarCard[], queryShape: string | null | undefined): PillarCard[] {
  const headline = qualityGapSentence(pillars, queryShape);
  if (!headline) return pillars;
  return pillars.map((card) => {
    if (card.pillar !== "quality" || card.headline !== "Not configured yet") return card;
    return { ...card, status: "unknown", headline, detail: null, configured: true };
  });
}

function unreadWatermark(pillars: PillarCard[], watermark: string | null | undefined): PillarCard[] {
  if (!watermark) return pillars;
  const headline = `No scan has read ${watermark}`;
  return pillars.map((card) => {
    if (card.pillar !== "freshness" || card.headline !== "Not configured yet") return card;
    return { ...card, status: "unknown", headline, detail: null, configured: true };
  });
}

function schemaWithoutTypes(pillars: PillarCard[], columns: ColumnStat[] | null): PillarCard[] {
  if (!columns || columns.length === 0 || columns.some((column) => column.data_type)) return pillars;
  return pillars.map((card) => {
    if (card.pillar !== "schema" || card.detail === TYPE_GAP) return card;
    if (card.status === "warning" || card.status === "critical") return card;
    return { ...card, status: "unknown", detail: TYPE_GAP, configured: true };
  });
}

// Per-column series helpers (shared by the Columns table + its expanded charts).
function nullPctSeries(metrics?: Record<string, HistoryPoint[]>): HistoryPoint[] {
  return (metrics?.["quality.null_rate"] ?? []).map((p) => ({ ...p, value: Math.round(p.value * 1000) / 10 }));
}
function distinctSeries(metrics?: Record<string, HistoryPoint[]>): HistoryPoint[] {
  return metrics?.["quality.distinct_ratio"] ?? [];
}
// now − oldest point in the loaded window (≈ 7–30d depending on lookback) for a direction arrow.
function windowDelta(series: HistoryPoint[]): number | null {
  if (series.length < 2) return null;
  return series[series.length - 1].value - series[0].value;
}

function median(nums: number[]): number | null {
  if (!nums.length) return null;
  const s = [...nums].sort((a, b) => a - b);
  return s[Math.floor(s.length / 2)];
}

// Each completed load → a point at its clock time-of-day (05:15 → 5.25). The time comes from the
// load VALUE (the load's epoch, UTC), not the metric's recorded ts — so the live point (recorded
// "now") still shows the actual load time. Carries batch id + duration for the tooltip, and flags a
// load as late (anomaly) when it finishes > ~1h after the typical time.
function loadTimeOfDayPoints(
  loads?: { ts: string; value: number; batch_id?: string | number | null; duration_seconds?: number | null }[] | null,
): HistoryPoint[] {
  if (!loads) return [];
  const pts = loads.map((l) => {
    const hod = hourOfDayInTz(new Date(l.value * 1000)); // clock time in the user's timezone
    return { ts: l.ts, value: Math.round(hod * 100) / 100, batchId: l.batch_id ?? null, durationSec: l.duration_seconds ?? null } as HistoryPoint;
  });
  const typical = median(pts.map((p) => p.value));
  if (typical != null) for (const p of pts) p.anomaly = p.value > typical + 1; // >1h later than usual
  return pts;
}
// A small ↑/↓ delta. higherIsBad flips the color (null rate up = bad; distinct up = neutral).
// Seconds → "6h" / "2d" for a duration delta (freshness lag), so it isn't shown as raw seconds.
function fmtDur(s: number): string {
  if (s < 90) return `${Math.round(s)}s`;
  const m = s / 60;
  if (m < 90) return `${Math.round(m)}m`;
  const h = m / 60;
  if (h < 36) return `${Math.round(h)}h`;
  const d = h / 24;
  return d < 10 ? `${d.toFixed(1)}d` : `${Math.round(d)}d`;
}
function DeltaArrow({ delta, suffix = "", higherIsBad, format }: { delta: number | null; suffix?: string; higherIsBad?: boolean; format?: "duration" }) {
  if (delta == null || Math.abs(delta) < 0.05) return null;
  const up = delta > 0;
  const tone = higherIsBad == null ? "text-slate-400" : up === higherIsBad ? "text-rose-500" : "text-emerald-500";
  return (
    <span className={`ml-1 whitespace-nowrap text-[10px] font-medium ${tone}`}>
      {up ? "↑" : "↓"}
      {format === "duration" ? fmtDur(Math.abs(delta)) : `${Math.abs(delta).toFixed(1)}${suffix}`}
    </span>
  );
}

// ---- Activity timeline (client-side, from data already loaded) ----
type TLTone = "critical" | "warning" | "info" | "ok";
interface TLEvent {
  ts: string;
  title: string;
  detail?: string;
  tone: TLTone;
}
function cap(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}
// Merge incidents (opened/resolved) + detected anomalies + last check into one newest-first feed.
// NOTE: deliberately does not claim completeness — schema-change and per-run events aren't
// available client-side yet, so the card says so rather than implying it saw everything.
function buildTimeline(
  incidents: Incident[],
  histories: Record<string, HistoryPoint[]>,
  lastProfiledAt?: string | null,
): TLEvent[] {
  const ev: TLEvent[] = [];
  for (const i of incidents) {
    const label = cap(i.dimension ?? i.kind ?? "issue");
    const tone: TLTone = i.severity === "critical" ? "critical" : "warning";
    if (i.created_at) ev.push({ ts: i.created_at, title: `${label} incident opened`, detail: i.summary ?? undefined, tone });
    if (i.resolved_at) ev.push({ ts: i.resolved_at, title: `${label} incident resolved`, detail: i.resolution ?? undefined, tone: "ok" });
  }
  for (const [pillar, pts] of Object.entries(histories)) {
    for (const p of pts) {
      if (!p.anomaly) continue;
      ev.push({
        ts: p.ts,
        title: `${PILLAR_LABEL[pillar] ?? cap(pillar)} looked unusual`,
        detail: `value ${Math.round(p.value * 100) / 100}${p.direction ? ` · ${p.direction}` : ""}`,
        tone: "warning",
      });
    }
  }
  if (lastProfiledAt) ev.push({ ts: lastProfiledAt, title: "Last checked", tone: "info" });
  ev.sort((a, b) => new Date(b.ts).getTime() - new Date(a.ts).getTime());
  return ev.slice(0, 15);
}

// Short "2h ago" style relative time for the summary + card metadata.
function relTime(iso?: string | null): string {
  if (!iso) return "never";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 90) return "just now";
  const m = s / 60;
  if (m < 90) return `${Math.round(m)}m ago`;
  const h = m / 60;
  if (h < 36) return `${Math.round(h)}h ago`;
  return `${Math.round(h / 24)}d ago`;
}

// The freshness headline is built server-side with a "… UTC" suffix; when we have the raw load
// timestamp, re-render it in the user's timezone instead.
function displayHeadline(card: PillarCard): string {
  if (card.pillar === "freshness" && card.last_load_at) return `Last load ${fmtDateTime(card.last_load_at)}`;
  return card.headline;
}

function PillarCardView({
  card,
  active,
  points,
  onClick,
}: {
  card: PillarCard;
  active: boolean;
  points?: HistoryPoint[];
  onClick: () => void;
}) {
  return (
    <button
      onClick={onClick}
      className={`block w-full rounded-xl border bg-white p-5 text-left shadow-sm transition hover:shadow ${
        active ? "border-teal ring-2 ring-teal/20" : "border-slate-200"
      }`}
    >
      <div className="flex items-start justify-between">
        <span className="flex items-center gap-1.5 text-sm font-semibold text-slate-500">
          {PILLAR_LABEL[card.pillar]}
          {PILLAR_INFO[card.pillar] && <InfoDot text={PILLAR_INFO[card.pillar]} />}
        </span>
        <HealthBadge status={card.status} />
      </div>
      <div className="mt-3 text-lg font-bold text-navy">{displayHeadline(card)}</div>
      {card.detail && <div className="mt-0.5 text-xs text-slate-400">{card.detail}</div>}
      {card.configured && (points?.length ?? 0) > 1 && (
        <div className="mt-2 -mb-1">
          <TrendChart points={points ?? []} color={PILLAR_COLOR[card.pillar]} height={40} sparkline />
        </div>
      )}
    </button>
  );
}

// Header chip showing where freshness comes from, with a click-to-change column picker. The
// watermark is monitor-level (same as the "Use <column>" offer), so changing it affects the
// monitor; clearing falls back to auto (SCD2 effective_from / warehouse last-altered).
function FreshnessControl({
  monitorId,
  columns,
  kind,
  column,
  onChange,
}: {
  monitorId: string;
  columns: ColumnStat[] | null;
  kind?: string;
  column?: string | null;
  onChange: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const label =
    kind === "batch_control"
      ? `${column ?? "batch control"} · batch control`
      : kind === "custom_sql"
      ? `${column ?? "control table"} · custom SQL`
      : kind === "autosys"
        ? `${column ?? "load job"} · Autosys`
      : kind === "explicit"
        ? `${column}`
        : kind === "auto_scd2"
          ? `${column} · auto`
          : kind === "warehouse"
            ? "LAST_ALTERED · warehouse"
            : kind === "file_arrival"
              ? "file arrival"
              : "not set";
  const apply = async (col: string | null) => {
    setSaving(true);
    try {
      let type: string | null = null;
      if (col) {
        const dt = (columns?.find((c) => c.column === col)?.data_type || "").toUpperCase();
        type = dt.includes("DATE") && !dt.includes("TIME") ? "date" : "timestamp";
      }
      await api.setWatermark(monitorId, col, type);
      onChange();
    } finally {
      setSaving(false);
      setEditing(false);
    }
  };
  if (editing)
    return (
      <select
        autoFocus
        defaultValue={kind === "explicit" ? column ?? "" : ""}
        onBlur={() => setEditing(false)}
        onChange={(e) => apply(e.target.value || null)}
        disabled={saving}
        className="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[11px]"
      >
        <option value="">(auto / clear)</option>
        {(columns ?? []).map((c) => (
          <option key={c.column} value={c.column}>
            {c.column}
          </option>
        ))}
      </select>
    );
  return (
    <button
      onClick={() => setEditing(true)}
      title="Freshness source — click to pick the load-timestamp column, or clear to let it auto-resolve (SCD2 effective_from / warehouse last-altered)"
      className="rounded-full bg-cyan-50 px-2 py-0.5 text-[11px] font-medium text-cyan-700 hover:bg-cyan-100"
    >
      freshness: {label}
    </button>
  );
}

export default function TableObservability() {
  const { monitorId = "", tableRef = "" } = useParams();
  const [data, setData] = useState<TablePillars | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [histories, setHistories] = useState<Record<string, HistoryPoint[]>>({});
  // DQ-rule pass-rate over time (the "all DQ rules" chart, distinct from the null-rate chart).
  const [rulesHist, setRulesHist] = useState<HistoryPoint[] | null>(null);
  // "Daily load volume" — the SCD2 rows/day metric, charted alongside the total-volume pillar.
  const [dailyVol, setDailyVol] = useState<HistoryPoint[] | null>(null);
  // Freshness as "load time-of-day": each completed load plotted at its clock time (loaded at 05:15).
  const [freshLoads, setFreshLoads] = useState<HistoryPoint[] | null>(null);
  // Activity timeline is collapsed by default (it's supplementary context, not the headline).
  const [timelineOpen, setTimelineOpen] = useState(false);
  // Suggested run schedule derived from the historical load times (poll after the data lands).
  const [schedSug, setSchedSug] = useState<{ cron: string; freshness: Record<string, unknown>; description: string } | null>(null);
  const [applyingSched, setApplyingSched] = useState(false);
  // A chart the user clicked to view enlarged (title + series).
  const [enlarged, setEnlarged] = useState<{ title: string; points: HistoryPoint[]; color: string; band?: boolean; format?: "number" | "duration" | "clock" } | null>(null);
  const [focus, setFocus] = useState<string | null>(null);
  const [columns, setColumns] = useState<ColumnStat[] | null>(null);
  const [activeCol, setActiveCol] = useState<string | null>(null);
  // Per-column metric history (null_rate / distinct_ratio series), keyed by column — fetched up
  // front so every row in the Columns table can show a sparkline + delta.
  const [colSeries, setColSeries] = useState<Record<string, Record<string, HistoryPoint[]>>>({});
  const [colSort, setColSort] = useState<"attention" | "name" | "null" | "distinct">("attention");
  const [profiling, setProfiling] = useState(false);
  const [savingWatermark, setSavingWatermark] = useState(false);
  const [downstreamName, setDownstreamName] = useState("");
  const [savingLineage, setSavingLineage] = useState(false);
  const [lineageErr, setLineageErr] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [confirmProfile, setConfirmProfile] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [incidents, setIncidents] = useState<Incident[]>([]);
  const [impacted, setImpacted] = useState<{ name: string; workbook: string | null; status: string; source: string }[]>([]);
  // null = use the monitor's configured analysis window (lookback); 0 = all history; N = N days.
  const [windowDays, setWindowDays] = useState<number | null>(null);
  const [lookback, setLookback] = useState(30);
  const [monitorName, setMonitorName] = useState<string | null>(null);
  // The window actually charted: the monitor's lookback unless the user picked one.
  const effectiveDays = windowDays === null ? lookback : windowDays;

  useEffect(() => {
    api
      .getMonitor(monitorId)
      .then((r) => {
        setMonitorName(r.data.name);
        setLookback(r.data.lookback_days ?? 30);
      })
      .catch(() => setMonitorName(null));
  }, [monitorId]);

  const loadIncidents = useCallback(() => {
    api
      .tableIncidents(monitorId, tableRef)
      .then((r) => setIncidents(r.data))
      .catch(() => setIncidents([]));
  }, [monitorId, tableRef]);

  // Downstream Tableau dashboards that consume this table — the blast radius of a problem here.
  useEffect(() => {
    api.impactedDashboards(tableRef).then((r) => setImpacted(r.data.dashboards)).catch(() => setImpacted([]));
  }, [tableRef]);

  const load = useCallback(() => {
    api
      .tablePillars(monitorId, tableRef)
      .then((r) => {
        setData(r.data);
        // Load history for every configured pillar up front → charts show by default.
        const configured = r.data.pillars.filter((p) => p.configured);
        if (configured.length && !focus) setFocus(configured[0].pillar);
        setDailyVol(null);
        setFreshLoads(null);
        Promise.all(
          configured.map((p) =>
            api
              .pillarHistory(monitorId, tableRef, p.pillar, effectiveDays)
              .then((h) => {
                // Volume carries a companion "daily load" series (rows/day) from the backend.
                if (p.pillar === "volume") setDailyVol(h.data.daily ?? []);
                // Freshness: completed-load timestamps → plot each load's time-of-day.
                if (p.pillar === "freshness") setFreshLoads(loadTimeOfDayPoints(h.data.load_times));
                return [p.pillar, h.data.points] as const;
              })
              .catch(() => [p.pillar, [] as HistoryPoint[]] as const)
          )
        ).then((pairs) => setHistories(Object.fromEntries(pairs)));
      })
      .catch((e) => setErr(e.message));
    setRulesHist(null);
    api.tableRulesHistory(monitorId, tableRef, effectiveDays)
      .then((r) => setRulesHist(r.data.points)).catch(() => setRulesHist([]));
    api.tableColumns(monitorId, tableRef).then((r) => {
      setColumns(r.data);
      // Pull every column's history in parallel → each table row gets a sparkline + 7-day delta.
      Promise.all(
        r.data.map((c) =>
          api
            .columnHistory(monitorId, tableRef, c.column)
            .then((h) => [c.column, h.data.metrics] as const)
            .catch(() => [c.column, {} as Record<string, HistoryPoint[]>] as const)
        )
      ).then((pairs) => setColSeries(Object.fromEntries(pairs)));
    });
    loadIncidents();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [monitorId, tableRef, effectiveDays]);

  useEffect(() => {
    api.suggestFreshness(monitorId, tableRef).then((r) => setSchedSug(r.data.schedule)).catch(() => setSchedSug(null));
  }, [monitorId, tableRef, refreshKey]);

  // Apply the suggested schedule: set the polling cron + the deadline freshness policy (merged into
  // the monitor's existing alert policy so other pillars' settings are preserved).
  const applySchedule = async () => {
    if (!schedSug) return;
    setApplyingSched(true);
    try {
      const mon = (await api.getMonitor(monitorId)).data as { alert_policy?: Record<string, unknown> };
      const ap = mon.alert_policy ?? {};
      const keep = ["mode", "deadline_time", "grace_minutes", "cadence_hours", "warn_after_hours", "severe_after_hours"];
      const frUpdate = Object.fromEntries(Object.entries(schedSug.freshness).filter(([k]) => keep.includes(k)));
      const freshness = { ...((ap.freshness as Record<string, unknown>) ?? {}), ...frUpdate };
      await api.updateMonitor(monitorId, { schedule_cron: schedSug.cron, alert_policy: { ...ap, freshness } as never });
      setSchedSug(null);
      load();
    } finally {
      setApplyingSched(false);
    }
  };

  const ackIncident = (id: string) => api.ackIncident(id).then(loadIncidents);
  const resolveIncident = (id: string) => api.resolveIncident(id).then(loadIncidents);

  useEffect(() => {
    load();
  }, [load]);

  const profileNow = async () => {
    setProfiling(true);
    try {
      await api.profileTable(monitorId, tableRef);
      load();
    } finally {
      setProfiling(false);
    }
  };

  const runNow = async () => {
    setRunning(true);
    try {
      await api.runMonitor(monitorId); // pushdown: profile + evaluate rules
      load();
      setRefreshKey((k) => k + 1); // refresh the rules panel too
    } finally {
      setRunning(false);
    }
  };

  if (err) return <p className="text-sm text-rose-600">{err}</p>;
  if (!data) return <Spinner />;

  const watermarkOffer = data.watermark_column
    ? null
    : (data.suggested_watermark ?? suggestWatermark(columns));
  const pillars = offeredFreshness(
    thinVolume(
      unscoredQuality(
        unreadWatermark(schemaWithoutTypes(data.pillars, columns), data.watermark_column),
        data.query_shape,
      ),
      histories.volume,
    ),
    watermarkOffer,
    data.watermark_column,
  );
  const configured = pillars.filter((p) => p.configured);
  const problems = configured.filter((p) => p.status === "warning" || p.status === "critical");
  const learning = configured.filter((p) => p.status === "unknown");
  const healthyPillars = configured.filter((p) => p.status === "healthy");
  const openIncidents = incidents.filter((i) => i.status !== "resolved");
  // Default the big chart to the first thing that's wrong, not just the first pillar.
  const focusCard = pillars.find((p) => p.pillar === focus) ?? problems[0] ?? configured[0];
  // Freshness is charted as "load time-of-day" (when each load finished), not lag.
  const focusIsFresh = !!focusCard && focusCard.pillar === "freshness";
  const focusSeries = focusIsFresh ? (freshLoads ?? []) : (focusCard ? histories[focusCard.pillar] ?? [] : []);
  const focusFormat: "number" | "duration" | "clock" = focusIsFresh ? "clock" : "number";
  // Freshness: a dashed "typical" line at the median load time, so late loads read above it.
  const freshTypical = focusIsFresh ? median(focusSeries.map((p) => p.value)) : null;
  const verdict = problems.some((p) => p.status === "critical")
    ? { tone: "critical" as const, icon: "🔴", text: `Action needed — ${problems.length} issue${problems.length > 1 ? "s" : ""}` }
    : problems.length
      ? { tone: "warning" as const, icon: "🟠", text: `Needs attention — ${problems.length} of ${configured.length} checks` }
      : learning.length
        ? { tone: "unknown" as const, icon: "⏳", text: `Healthy so far — ${learning.length} check${learning.length > 1 ? "s" : ""} still learning` }
        : { tone: "healthy" as const, icon: "✅", text: `Healthy — all ${configured.length} checks passing` };
  const TONE: Record<string, string> = {
    critical: "border-rose-300 bg-rose-50",
    warning: "border-amber-300 bg-amber-50",
    unknown: "border-slate-200 bg-slate-50",
    healthy: "border-emerald-200 bg-emerald-50",
  };
  const scrollToId = (id: string) => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
  const investigate = (pillar: string) => { setFocus(pillar); scrollToId("focus-chart"); };

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between">
        <div>
          <div className="text-xs text-slate-400">
            <Link to="/observability" className="hover:text-navy">Data Observability</Link>
            {" / "}
            <Link to={`/observability/${monitorId}`} className="hover:text-navy">{monitorName ?? "Monitor"}</Link>
          </div>
          <div className="mt-1 flex items-center gap-3">
            <h1 className="text-2xl font-bold text-navy">{data.table_ref}</h1>
            <HealthBadge
              {...honestyBadge(
                data.health,
                data.score,
                pillars.map((p) => p.status),
              )}
            />
          </div>
          <div className="mt-1 flex items-center gap-2 text-xs text-slate-400">
            <span>
              {data.last_profiled_at
                ? `Last profiled ${fmtDateTime(data.last_profiled_at)}`
                : "Not profiled yet"}
              {data.query_shape === "check"
                ? " · last check read the watermark and a row count"
                : data.query_shape === "full_profile"
                  ? " · last run was a full column profile"
                  : ""}
              {data.watermark_column && (
                <> · watermark: <b className="text-slate-500">{data.watermark_column}</b></>
              )}
            </span>
            <LoadPatternControl
              tableRef={data.table_ref}
              pattern={data.load_pattern || "unknown"}
              source={data.load_pattern_source}
              onChange={load}
            />
            <FreshnessControl
              monitorId={monitorId}
              columns={columns}
              kind={data.freshness_source_kind}
              column={data.freshness_column}
              onChange={load}
            />
          </div>
        </div>
        <div className="flex gap-2">
          <Button variant="ghost" onClick={() => setConfirmProfile(true)} disabled={profiling}>
            Full profile
          </Button>
          <Button onClick={runNow} disabled={running}>
            {running ? "Checking…" : "Check now"}
          </Button>
        </div>
      </div>
      {confirmProfile && (
        <Card className="max-w-xl space-y-3 p-4">
          <p className="text-sm font-medium text-navy">
            Full profile scans every column of {data.table_ref}.
          </p>
          <div className="flex gap-2">
            <Button
              onClick={async () => {
                await profileNow();
                setConfirmProfile(false);
              }}
              disabled={profiling}
            >
              {profiling ? "Scanning…" : "Scan this table"}
            </Button>
            <Button variant="ghost" onClick={() => setConfirmProfile(false)} disabled={profiling}>
              Cancel
            </Button>
          </div>
        </Card>
      )}

      {/* At-a-glance verdict: the answer first, then only what needs action. */}
      <Card className={`border p-5 ${TONE[verdict.tone]}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-base font-semibold text-navy">
            <span className="mr-2">{verdict.icon}</span>
            {verdict.text}
          </div>
          <div className="text-xs text-slate-500">
            {data.score != null && (
              <span className="mr-3">
                Health score <b className="text-navy">{Math.round(data.score)}</b>
              </span>
            )}
            last checked {relTime(data.last_profiled_at)}
          </div>
        </div>
        {problems.length > 0 && (
          <div className="mt-3 space-y-2">
            {problems.map((p) => (
              <div
                key={p.pillar}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-white/70 px-3 py-2"
              >
                <div className="min-w-0 text-sm">
                  <span className="font-medium text-navy">{PILLAR_LABEL[p.pillar]}</span>
                  <span className="text-slate-600"> — {displayHeadline(p)}</span>
                  {p.detail && <span className="text-slate-400"> ({p.detail})</span>}
                </div>
                <div className="flex shrink-0 flex-wrap gap-1.5">
                  <button
                    onClick={() => investigate(p.pillar)}
                    className="rounded bg-navy px-2.5 py-1 text-[11px] font-medium text-white hover:bg-navy/90"
                  >
                    Investigate
                  </button>
                  {p.pillar === "quality" && (
                    <button
                      onClick={() => scrollToId("rules-panel")}
                      className="rounded border border-slate-300 px-2.5 py-1 text-[11px] font-medium text-slate-600 hover:bg-white"
                    >
                      Add rule
                    </button>
                  )}
                  {p.pillar === "freshness" && (
                    <button
                      onClick={runNow}
                      disabled={running}
                      className="rounded border border-slate-300 px-2.5 py-1 text-[11px] font-medium text-slate-600 hover:bg-white disabled:opacity-50"
                    >
                      {running ? "Checking…" : "Check now"}
                    </button>
                  )}
                  {openIncidents.length > 0 && (
                    <button
                      onClick={() => scrollToId("incidents")}
                      className="rounded border border-slate-300 px-2.5 py-1 text-[11px] font-medium text-slate-600 hover:bg-white"
                    >
                      View incident
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
        {(healthyPillars.length > 0 || learning.length > 0) && (
          <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
            {healthyPillars.map((p) => (
              <span key={p.pillar} className="inline-flex items-center gap-1">
                <span className="text-emerald-500">✓</span>
                {PILLAR_LABEL[p.pillar]}
              </span>
            ))}
            {learning.map((p) => (
              <span key={p.pillar} className="inline-flex items-center gap-1 text-slate-400">
                ⏳ {PILLAR_LABEL[p.pillar]} learning
              </span>
            ))}
          </div>
        )}
      </Card>

      {/* Four pillars + lineage */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {pillars.map((c) => (
          <PillarCardView
            key={c.pillar}
            card={c}
            active={focus === c.pillar}
            points={c.pillar === "freshness" ? (freshLoads ?? []) : histories[c.pillar]}
            onClick={() => {
              if (!c.configured) return;
              setFocus(c.pillar);
              scrollToId("focus-chart");
            }}
          />
        ))}
        <Card className="p-5">
          <div className="flex items-start justify-between">
            <span className="text-sm font-semibold text-slate-500">Lineage</span>
            <HealthBadge
              status={data.lineage.status === "mapped" ? "healthy" : "unknown"}
              label={data.lineage.status}
            />
          </div>
          <LineageSide title="Upstream" rows={data.lineage.upstream} />
          <LineageSide title="Downstream" rows={data.lineage.downstream} />
          {impacted.length > 0 && (
            <div className="mt-3 border-t border-slate-100 pt-3">
              <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">
                Dashboards impacted ({impacted.length})
              </div>
              <div className="space-y-1">
                {impacted.map((d) => (
                  <div key={d.source + d.name} className="flex items-center justify-between gap-2 text-sm">
                    <span className="min-w-0 truncate text-navy">
                      📊 {d.name}
                      {d.workbook && <span className="text-xs text-slate-400"> · {d.workbook}</span>}
                    </span>
                    <span className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium ${
                      d.status === "failure" ? "bg-rose-50 text-rose-700"
                        : d.status === "success" ? "bg-emerald-50 text-emerald-700"
                        : "bg-slate-100 text-slate-500"}`}>
                      {d.status}
                    </span>
                  </div>
                ))}
              </div>
              <p className="mt-1 text-[11px] text-slate-400">
                Tableau dashboards downstream of this table — the blast radius if it's late or wrong.
              </p>
            </div>
          )}
          {(data.lineage.upstream ?? []).length === 0 && (data.lineage.downstream ?? []).length === 0 && (
            <div className="mt-3 space-y-1">
              {data.lineage.nodes.map((n) => (
                <div key={n.name} className="text-sm text-navy">
                  {n.name} <span className="text-xs text-slate-400">({n.type})</span>
                </div>
              ))}
            </div>
          )}
          <form
            className="mt-3 space-y-2"
            onSubmit={async (event) => {
              event.preventDefault();
              const name = downstreamName.trim();
              if (!name) return;
              setSavingLineage(true);
              setLineageErr(null);
              try {
                await api.addLineageEdges([{ upstream: tableRef, downstream: name }]);
                setDownstreamName("");
                load();
              } catch (e) {
                setLineageErr((e as Error).message);
              } finally {
                setSavingLineage(false);
              }
            }}
          >
            <label className="block text-xs text-slate-500" htmlFor="downstream-model">
              Model built on this table
            </label>
            <input
              id="downstream-model"
              value={downstreamName}
              onChange={(e) => setDownstreamName(e.target.value)}
              placeholder="DATABASE.SCHEMA.MODEL"
              className="w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm outline-none focus:border-teal"
            />
            <Button type="submit" disabled={savingLineage || !downstreamName.trim()}>
              {savingLineage ? "Saving…" : "Add downstream"}
            </Button>
            {lineageErr && <p className="text-xs text-rose-600">{lineageErr}</p>}
          </form>
        </Card>
      </div>
      {watermarkOffer && (
        <div className="flex items-center gap-3">
          <Button
            disabled={savingWatermark}
            onClick={async () => {
              const pick = watermarkOffer;
              if (!pick) return;
              setSavingWatermark(true);
              try {
                await api.setWatermark(monitorId, pick.column, pick.type);
                load();
              } finally {
                setSavingWatermark(false);
              }
            }}
          >
            {savingWatermark ? "Saving…" : `Use ${watermarkOffer.column}`}
          </Button>
          <span className="text-sm text-slate-500">The next check reads that column.</span>
        </div>
      )}

      {/* Schedule from load history — poll right after the data lands, keep polling until it does. */}
      {schedSug && (() => {
        // Re-render the schedule blurb in the user's timezone (the backend builds it in UTC).
        const fp = schedSug.freshness as { typical_time?: string; deadline_time?: string; grace_minutes?: number };
        const pollM = schedSug.cron.match(/^\*\/(\d+)/)?.[1];
        const desc = fp.deadline_time
          ? `Loads ~${utcHhmmToTz(fp.typical_time ?? fp.deadline_time)} ${tzLabel()} daily${pollM ? ` — poll every ${pollM}m` : ""}, due by ${utcHhmmToTz(fp.deadline_time)} (+${fp.grace_minutes ?? 20}m grace)`
          : schedSug.description;
        return (
        <Card className="flex flex-wrap items-center justify-between gap-3 border border-cyan-100 bg-cyan-50/40 p-4">
          <div className="min-w-0 text-sm">
            <span className="font-medium text-navy">Schedule from load history</span>
            <span className="text-slate-600"> — {desc}</span>
            <div className="mt-0.5 text-[11px] text-slate-400">
              If the load is late, the check keeps polling and the table is marked overdue only past the deadline + grace.
            </div>
          </div>
          <Button onClick={applySchedule} disabled={applyingSched}>
            {applyingSched ? "Applying…" : "Use this schedule"}
          </Button>
        </Card>
        );
      })()}

      {/* Active incidents for this table (deduped, evidence-backed) */}
      {incidents.filter((i) => i.status !== "resolved").length > 0 && (
        <Card id="incidents" className="border-rose-200 p-5">
          <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-navy">
            <span className="h-2 w-2 rounded-full bg-rose-500" />
            Active incidents
          </h3>
          <IncidentList
            incidents={incidents.filter((i) => i.status !== "resolved")}
            onAck={ackIncident}
            onResolve={resolveIncident}
            onChange={loadIncidents}
            showTable={false}
          />
        </Card>
      )}

      {/* Focused pillar chart (defaults to the first pillar that needs attention) */}
      {focusCard && (
        <Card id="focus-chart" className="p-5">
          <div className="mb-2 flex items-center justify-between">
            <h3 className="inline-flex items-center gap-1.5 text-sm font-semibold text-navy">
              {PILLAR_LABEL[focusCard.pillar]} — history
              {PILLAR_INFO[focusCard.pillar] && <InfoDot text={PILLAR_INFO[focusCard.pillar]} />}
              {focusCard.pillar === "volume" && (
                <span className="ml-2 text-xs font-normal text-slate-400">
                  shaded = expected band · red = unusual vs baseline
                </span>
              )}
              {focusCard.pillar === "quality" && (
                <span className="ml-2 text-xs font-normal text-slate-400">
                  dashed = health lines (warn 95 · crit 80)
                </span>
              )}
              {focusIsFresh && (
                <span className="ml-2 text-xs font-normal text-slate-400">
                  each point = when that load finished ({tzLabel()}) · a late load rises
                </span>
              )}
            </h3>
            <div className="flex items-center gap-3">
              <span className="flex items-center text-xs text-slate-400">
                {displayHeadline(focusCard)}
                {!focusIsFresh && (
                  <DeltaArrow delta={windowDelta(histories[focusCard.pillar] ?? [])} higherIsBad={HIGHER_IS_BAD[focusCard.pillar]} />
                )}
              </span>
              <div className="flex gap-1">
                {(
                  [
                    ["1w", 7],
                    ["1m", 30],
                    ["3m", 90],
                    ["1y", 365],
                    ["All", 0],
                  ] as const
                ).map(([lbl, d]) => (
                  <button
                    key={lbl}
                    onClick={() => setWindowDays(d)}
                    className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                      effectiveDays === d
                        ? "bg-navy text-white"
                        : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                    }`}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
              <button
                onClick={() => setEnlarged({
                  title: focusCard.pillar === "volume" ? "Total volume — all versions" : focusIsFresh ? "Freshness — load time of day" : `${PILLAR_LABEL[focusCard.pillar]} — history`,
                  points: focusSeries,
                  color: PILLAR_COLOR[focusCard.pillar],
                  band: focusCard.pillar === "volume",
                  format: focusFormat,
                })}
                className="rounded bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600 hover:bg-slate-200"
                title="Enlarge chart"
              >
                ⤢ Enlarge
              </button>
            </div>
          </div>
          {/* Volume shows two charts: total (all versions) and daily load (new rows/day). Click any
              chart to enlarge it. */}
          {focusCard.pillar === "volume" && (
            <div className="mb-1 flex items-center justify-between text-xs font-medium text-slate-500">
              <span>Total volume — all versions</span>
              <button
                onClick={() => setEnlarged({ title: "Total volume — all versions", points: histories.volume ?? [], color: PILLAR_COLOR.volume, band: true })}
                className="text-slate-400 hover:text-teal-700"
              >
                ⤢ enlarge
              </button>
            </div>
          )}
          <div
            onClick={() => setEnlarged({
              title: focusCard.pillar === "volume" ? "Total volume — all versions" : focusIsFresh ? "Freshness — load time of day" : `${PILLAR_LABEL[focusCard.pillar]} — history`,
              points: focusSeries,
              color: PILLAR_COLOR[focusCard.pillar],
              band: focusCard.pillar === "volume",
              format: focusFormat,
            })}
            className="cursor-zoom-in"
            title="Click to enlarge"
          >
            <TrendChart
              points={focusSeries}
              color={PILLAR_COLOR[focusCard.pillar]}
              height={220}
              band={!focusIsFresh && (focusCard.pillar === "volume" || (histories[focusCard.pillar] ?? []).some((p) => p.lo != null && p.hi != null))}
              thresholds={
                focusIsFresh && freshTypical != null
                  ? [{ value: freshTypical, label: "typical", color: "#94a3b8" }]
                  : focusCard.pillar === "quality"
                    ? QUALITY_THRESHOLDS
                    : []
              }
              format={focusFormat}
            />
          </div>
          {focusCard.pillar === "volume" && (
            <div className="mt-5">
              <div className="mb-1 flex items-center justify-between text-xs font-medium text-slate-500">
                <span>Daily load volume — new rows per day</span>
                {dailyVol && dailyVol.length > 0 && (
                  <button
                    onClick={() => setEnlarged({ title: "Daily load volume — new rows per day", points: dailyVol, color: "#7c3aed" })}
                    className="text-slate-400 hover:text-teal-700"
                  >
                    ⤢ enlarge
                  </button>
                )}
              </div>
              {dailyVol && dailyVol.length > 0 ? (
                <div
                  onClick={() => setEnlarged({ title: "Daily load volume — new rows per day", points: dailyVol, color: "#7c3aed" })}
                  className="cursor-zoom-in"
                  title="Click to enlarge"
                >
                  <TrendChart points={dailyVol} color="#7c3aed" height={180} />
                </div>
              ) : (
                <div className="grid h-[120px] place-items-center rounded-lg border border-dashed border-slate-200 text-xs text-slate-400">
                  {dailyVol == null ? "Loading…" : "No daily-load history yet — run the monitor to populate it."}
                </div>
              )}
            </div>
          )}
          {/* Flagged points — e.g. data loaded twice (spike) or not loaded (drop). The user
              can remove a point they consider wrong so it stops skewing the chart + baseline. */}
          {(() => {
            const flagged = (histories[focusCard.pillar] ?? []).filter((p) => p.anomaly && p.id);
            if (flagged.length === 0) return null;
            const remove = (id: string) => api.excludePoint(id, true).then(load).catch(() => undefined);
            return (
              <div className="mt-3 border-t border-slate-100 pt-3">
                <div className="mb-1.5 text-xs font-medium text-slate-500">
                  Unusual points — remove any that are wrong (double load / missed load):
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {flagged.slice(-12).map((p) => (
                    <span key={p.id} className="inline-flex items-center gap-1 rounded-full bg-amber-50 px-2 py-0.5 text-[11px] text-amber-800">
                      {fmtDate(p.ts)}:
                      {" "}{p.value.toLocaleString()}
                      <button
                        onClick={() => remove(p.id!)}
                        title="remove this point from the chart and baseline"
                        className="text-amber-400 hover:text-rose-600"
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              </div>
            );
          })()}
        </Card>
      )}

      {/* (The old "Trends" small-multiples card was removed — its sparklines now live on the
          pillar cards above, so the signal isn't shown three times.) */}

      {/* Activity timeline — the story of this table (incidents + detected anomalies). */}
      {(() => {
        const events = buildTimeline(incidents, histories, data.last_profiled_at);
        if (events.length === 0) return null;
        const TONE_DOT: Record<TLTone, string> = {
          critical: "bg-rose-500",
          warning: "bg-amber-500",
          ok: "bg-emerald-500",
          info: "bg-slate-300",
        };
        return (
          <Card className="p-5">
            <button
              onClick={() => setTimelineOpen((v) => !v)}
              className="flex w-full items-center justify-between text-left"
              aria-expanded={timelineOpen}
            >
              <h3 className="flex items-center gap-2 text-sm font-semibold text-navy">
                <span className="text-slate-400">{timelineOpen ? "▾" : "▸"}</span>
                Activity timeline
                <span className="rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-500">{events.length}</span>
              </h3>
              {!timelineOpen && (
                <span className="text-[11px] text-slate-400">latest: {events[0].title} · {relTime(events[0].ts)}</span>
              )}
            </button>
            {timelineOpen && (
              <>
                <ol className="relative mt-4 space-y-4 border-l border-slate-200 pl-5">
                  {events.map((e, idx) => (
                    <li key={idx} className="relative">
                      <span className={`absolute -left-[22px] top-1 h-2.5 w-2.5 rounded-full ring-2 ring-white ${TONE_DOT[e.tone]}`} />
                      <div className="flex items-baseline justify-between gap-3">
                        <span className="text-sm font-medium text-navy">{e.title}</span>
                        <span className="shrink-0 text-[11px] text-slate-400">
                          {fmtDate(e.ts)} · {relTime(e.ts)}
                        </span>
                      </div>
                      {e.detail && <div className="text-xs text-slate-500">{e.detail}</div>}
                    </li>
                  ))}
                </ol>
                <p className="mt-4 text-[11px] text-slate-400">
                  Built from incidents and detected anomalies. Schema-change and per-run events will appear here as they're recorded.
                </p>
              </>
            )}
          </Card>
        );
      })()}

      {/* Custom data quality rules + their metrics */}
      <div id="rules-panel">
        <RulesPanel monitorId={monitorId} tableRef={tableRef} refreshSignal={refreshKey} />
      </div>

      {/* Quality / Distribution — overall (always visible, independent of the focused pillar).
          Two distinct views: DQ-rule pass rate (all rules) on the left, and the null rate
          (completeness) on the right. */}
      {((histories.quality ?? []).length > 0 || (rulesHist ?? []).length > 0) && (() => {
        const score = histories.quality ?? [];
        const overallNull = score.map((p) => ({ ...p, value: Math.max(0, Math.round((100 - p.value) * 10) / 10) }));
        const rules = rulesHist ?? [];
        return (
          <Card className="p-5">
            <h3 className="mb-3 inline-flex items-center gap-1.5 text-sm font-semibold text-navy">
              Quality / Distribution — overall
              <InfoDot text={PILLAR_INFO.quality} />
            </h3>
            <div className="grid gap-5 sm:grid-cols-2">
              <div>
                <div className="mb-1 flex items-center justify-between text-xs font-medium text-slate-500">
                  <span className="flex items-center gap-1.5">
                    DQ rules — passing (%)
                    <InfoDot text="Of the Data Quality rules that ran each day, the percentage that passed (latest result per rule per day). This is the pass/fail health of your DQ rules — not the NULL rate. 100% = every rule passed that day." />
                    {rules.length > 0 && <DeltaArrow delta={windowDelta(rules)} higherIsBad={false} />}
                  </span>
                  {rules.length > 0 && (
                    <button
                      onClick={() => setEnlarged({ title: "DQ rules — passing (%)", points: rules, color: PILLAR_COLOR.quality })}
                      className="text-slate-400 hover:text-teal-700"
                    >
                      ⤢ enlarge
                    </button>
                  )}
                </div>
                {rules.length > 0 ? (
                  <div
                    onClick={() => setEnlarged({ title: "DQ rules — passing (%)", points: rules, color: PILLAR_COLOR.quality })}
                    className="cursor-zoom-in"
                    title="Click to enlarge"
                  >
                    <TrendChart points={rules} color={PILLAR_COLOR.quality} height={200} thresholds={[{ value: 100, label: "all passing", color: "#10b981" }]} />
                  </div>
                ) : (
                  <div className="grid h-[200px] place-items-center text-center text-xs text-slate-400">
                    No DQ-rule runs yet — results appear here as the monitor runs its rules.
                  </div>
                )}
              </div>
              <div>
                <div className="mb-1 flex items-center justify-between text-xs font-medium text-slate-500">
                  <span className="flex items-center gap-1.5">
                    Null rate — overall (%)
                    <InfoDot text="The percentage of all cells in the table that are empty (NULL), averaged across columns (= 100 − the quality score). Shown on its own so a rise in missing data is easy to read directly. This is about completeness, not the DQ rules on the left." />
                    <DeltaArrow delta={windowDelta(overallNull)} suffix="%" higherIsBad />
                  </span>
                  <button
                    onClick={() => setEnlarged({ title: "Null rate — overall (%)", points: overallNull, color: "#f59e0b" })}
                    className="text-slate-400 hover:text-teal-700"
                  >
                    ⤢ enlarge
                  </button>
                </div>
                <div
                  onClick={() => setEnlarged({ title: "Null rate — overall (%)", points: overallNull, color: "#f59e0b" })}
                  className="cursor-zoom-in"
                  title="Click to enlarge"
                >
                  <TrendChart points={overallNull} color="#f59e0b" height={200} />
                </div>
              </div>
            </div>
          </Card>
        );
      })()}

      {/* Column drill-down (first column auto-selected) */}
      <Card className="p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-navy">Columns</h3>
          {columns && (
            <div className="flex flex-wrap items-center gap-3">
              {[...new Set(columns.filter((c) => c.attention).map((c) => c.attention_kind ?? ""))].map(
                (kind) => (
                  <span key={kind} className="flex items-center gap-1 text-[11px] text-slate-500">
                    <span
                      className="inline-block h-2 w-2 rounded-full"
                      style={{ backgroundColor: attentionStyle(kind).color }}
                    />
                    {attentionStyle(kind).label}
                  </span>
                ),
              )}
            </div>
          )}
        </div>
        {columns === null ? (
          <Spinner />
        ) : columns.length === 0 ? (
          <div className="text-xs text-slate-400">
            No column metrics yet. Record a snapshot with per-column null rates to populate this.
          </div>
        ) : (() => {
          // Scannable table: one row per column with sparkline + current + delta, sorted by
          // attention. Click a row to expand its full null-rate / distinct charts.
          const sorted = [...columns].sort((a, b) => {
            if (colSort === "name") return a.column.localeCompare(b.column);
            if (colSort === "null") return (b.null_rate ?? -1) - (a.null_rate ?? -1);
            if (colSort === "distinct") return (b.distinct_ratio ?? -1) - (a.distinct_ratio ?? -1);
            return (
              Number(b.attention ?? false) - Number(a.attention ?? false) ||
              (b.null_rate ?? -1) - (a.null_rate ?? -1)
            );
          });
          const Th = ({ id, label, right }: { id: typeof colSort; label: string; right?: boolean }) => (
            <th className={`px-3 py-2 font-medium ${right ? "text-right" : "text-left"}`}>
              <button onClick={() => setColSort(id)} className={`hover:text-navy ${colSort === id ? "text-navy" : ""}`}>
                {label}
                {colSort === id ? " ↓" : ""}
              </button>
            </th>
          );
          const nullInfo = "For this column only: the percentage of rows where the value is empty (NULL), tracked per day. A climbing line means this field is increasingly not being populated.";
          const distInfo = "For this column only: distinct values ÷ row count. ~1.0 means every value is unique (an ID or key); near 0 means a few values repeat a lot (a category like STATUS). A sudden change hints at duplicates or an unexpected new value.";
          return (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="border-b border-slate-100 text-[11px] uppercase tracking-wide text-slate-400">
                  <tr>
                    <Th id="name" label="Column" />
                    <Th id="null" label="Null rate" />
                    <Th id="distinct" label="Distinct ratio" />
                    <Th id="attention" label="Status" right />
                  </tr>
                </thead>
                <tbody>
                  {sorted.map((c) => {
                    const metrics = colSeries[c.column];
                    const nulls = nullPctSeries(metrics);
                    const dist = distinctSeries(metrics);
                    const open = activeCol === c.column;
                    const nowNull = c.null_rate != null ? c.null_rate * 100 : nulls.length ? nulls[nulls.length - 1].value : null;
                    const nowDist = c.distinct_ratio != null ? c.distinct_ratio : dist.length ? dist[dist.length - 1].value : null;
                    const zoom = (e: React.MouseEvent, title: string, points: HistoryPoint[], color: string) => {
                      e.stopPropagation();
                      setEnlarged({ title, points, color });
                    };
                    return (
                      <Fragment key={c.column}>
                        <tr
                          onClick={() => setActiveCol(open ? null : c.column)}
                          className={`cursor-pointer border-b border-slate-50 hover:bg-slate-50 ${open ? "bg-teal/5" : ""}`}
                        >
                          <td className="px-3 py-2 align-top">
                            <div className="flex items-center gap-1.5 font-medium text-navy">
                              <span className="text-slate-300">{open ? "▾" : "▸"}</span>
                              {c.attention && (
                                <span
                                  title={c.attention_reason ?? "Needs attention"}
                                  className="inline-block h-2 w-2 shrink-0 rounded-full"
                                  style={{ backgroundColor: attentionStyle(c.attention_kind).color }}
                                />
                              )}
                              {c.column}
                            </div>
                            <div className="pl-5 text-[11px] text-slate-400">{c.data_type || "type not recorded"}</div>
                          </td>
                          <td className="px-3 py-2">
                            <div className="flex items-center gap-2">
                              <div className="h-7 w-20 shrink-0">
                                {nulls.length > 1 && <TrendChart points={nulls} color="#f59e0b" height={28} sparkline />}
                              </div>
                              <span className="tabular-nums text-slate-600">{nowNull != null ? `${nowNull.toFixed(1)}%` : "—"}</span>
                              <DeltaArrow delta={windowDelta(nulls)} suffix="%" higherIsBad />
                            </div>
                          </td>
                          <td className="px-3 py-2">
                            <div className="flex items-center gap-2">
                              <div className="h-7 w-20 shrink-0">
                                {dist.length > 1 && <TrendChart points={dist} color="#6366f1" height={28} sparkline />}
                              </div>
                              <span className="tabular-nums text-slate-600">{nowDist != null ? nowDist.toFixed(2) : "—"}</span>
                              {c.distinct_approx && <span className="text-[10px] text-slate-400" title="approximate (HyperLogLog)">≈</span>}
                            </div>
                          </td>
                          <td className="px-3 py-2 text-right align-top">
                            {c.attention ? (
                              <span
                                className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                                title={c.attention_reason ?? undefined}
                                style={{
                                  backgroundColor: attentionStyle(c.attention_kind).color + "22",
                                  color: attentionStyle(c.attention_kind).color,
                                }}
                              >
                                {attentionStyle(c.attention_kind).label}
                              </span>
                            ) : (
                              <span className="text-emerald-500" title="no issues">✓</span>
                            )}
                          </td>
                        </tr>
                        {open && (
                          <tr className="bg-slate-50/60">
                            <td colSpan={4} className="px-3 py-4">
                              <div className="grid gap-5 sm:grid-cols-2">
                                <div>
                                  <div className="mb-1 flex items-center justify-between text-xs font-medium text-slate-500">
                                    <span className="flex items-center gap-1.5">
                                      Null rate (%)
                                      <InfoDot text={nullInfo} />
                                    </span>
                                    <button onClick={(e) => zoom(e, `${c.column} — null rate (%)`, nulls, "#f59e0b")} className="text-slate-400 hover:text-teal-700">⤢ enlarge</button>
                                  </div>
                                  <div onClick={(e) => zoom(e, `${c.column} — null rate (%)`, nulls, "#f59e0b")} className="cursor-zoom-in" title="Click to enlarge">
                                    <TrendChart points={nulls} color="#f59e0b" height={200} />
                                  </div>
                                </div>
                                <div>
                                  <div className="mb-1 flex items-center justify-between gap-1.5 text-xs font-medium text-slate-500">
                                    <span className="flex items-center gap-1.5">
                                      Distinct ratio
                                      <InfoDot text={distInfo} />
                                      {c.distinct_approx && (
                                        <span className="rounded bg-slate-100 px-1 py-0.5 text-[10px] font-normal text-slate-500" title="Distinct counts use the warehouse's approximate (HyperLogLog) function to save cost.">≈ approximate</span>
                                      )}
                                    </span>
                                    {dist.length > 0 && (
                                      <button onClick={(e) => zoom(e, `${c.column} — distinct ratio`, dist, "#6366f1")} className="text-slate-400 hover:text-teal-700">⤢ enlarge</button>
                                    )}
                                  </div>
                                  {dist.length > 0 ? (
                                    <div onClick={(e) => zoom(e, `${c.column} — distinct ratio`, dist, "#6366f1")} className="cursor-zoom-in" title="Click to enlarge">
                                      <TrendChart points={dist} color="#6366f1" height={200} />
                                    </div>
                                  ) : (
                                    <div className="grid h-[200px] place-items-center rounded-lg border border-dashed border-slate-200 text-xs text-slate-400">
                                      Distinct ratio not recorded for this column.
                                    </div>
                                  )}
                                </div>
                              </div>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          );
        })()}
      </Card>

      {/* Enlarged chart view (click any chart to open). */}
      <Modal open={!!enlarged} onClose={() => setEnlarged(null)} wide title={enlarged?.title ?? "Chart"}>
        {enlarged && (
          <TrendChart points={enlarged.points} color={enlarged.color} band={enlarged.band} height={440} format={enlarged.format} />
        )}
      </Modal>
    </div>
  );
}
