import {
  Area,
  CartesianGrid,
  ComposedChart,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { HistoryPoint } from "../types";

function fmtTs(ts: string) {
  return new Date(ts).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

export function TrendChart({
  points,
  color = "#17a2b8",
  height = 150,
  band = false,
  sparkline = false,
  thresholds = [],
  format = "number",
}: {
  points: HistoryPoint[];
  color?: string;
  height?: number;
  band?: boolean; // overlay the expected baseline band + mark anomalies
  sparkline?: boolean; // minimal: no axes/grid/tooltip — for inline cards
  thresholds?: { value: number; label?: string; color?: string }[]; // horizontal reference lines
  format?: "number" | "duration" | "clock"; // duration: seconds→6h/2d · clock: hours-of-day→HH:MM
}) {
  if (points.length === 0)
    return (
      <div className="grid place-items-center text-xs text-slate-400" style={{ height }}>
        No history yet
      </div>
    );
  const hasBand = band && points.some((p) => p.lo != null && p.hi != null);
  const data = points.map((p) => ({
    ts: fmtTs(p.ts),
    value: p.value,
    // band drawn as [lo, hi-lo] stacked areas; anomaly points surfaced as a scatter series
    lo: hasBand ? (p.lo ?? null) : null,
    span: hasBand && p.lo != null && p.hi != null ? p.hi - p.lo : null,
    anomaly: p.anomaly ? p.value : null,
    batchId: p.batchId ?? null,
    durationSec: p.durationSec ?? null,
  }));
  const single = data.length === 1;
  const gid = `g-${color.replace("#", "")}`;
  // Scale the Y axis to the data range (with padding) so small changes on a large total aren't
  // flattened into a straight line at the top. Include the band bounds when they're shown.
  const ys: number[] = [];
  for (const p of points) {
    if (p.value != null) ys.push(p.value);
    if (hasBand) { if (p.lo != null) ys.push(p.lo); if (p.hi != null) ys.push(p.hi); }
  }
  for (const t of thresholds) if (t.value != null) ys.push(t.value); // keep threshold lines in view
  const vmin = ys.length ? Math.min(...ys) : 0;
  const vmax = ys.length ? Math.max(...ys) : 1;
  const pad = (vmax - vmin) * 0.08 || Math.abs(vmax) * 0.05 || 1;
  const domain: [number, number] = [Math.floor(vmin - pad), Math.ceil(vmax + pad)];
  const fmtNum = (n: number) => {
    const a = Math.abs(n);
    if (a >= 1e9) return `${(n / 1e9).toFixed(1)}B`;
    if (a >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
    if (a >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
    return `${Math.round(n)}`;
  };
  // Freshness lag etc. are durations in seconds — render them as 45s / 6h / 2d, not "2.0M".
  const fmtDuration = (n: number) => {
    const a = Math.abs(n);
    if (a < 90) return `${Math.round(a)}s`;
    const m = a / 60;
    if (m < 90) return `${Math.round(m)}m`;
    const h = m / 60;
    if (h < 36) return `${Math.round(h)}h`;
    const d = h / 24;
    return d < 10 ? `${d.toFixed(1)}d` : `${Math.round(d)}d`;
  };
  // Hours-of-day (e.g. 5.25) → "05:15" — for the freshness "load time-of-day" chart.
  const fmtClock = (n: number) => {
    let hh = Math.floor(n);
    let mm = Math.round((n - hh) * 60);
    if (mm === 60) { hh += 1; mm = 0; }
    return `${String(((hh % 24) + 24) % 24).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
  };
  const fmtVal = format === "duration" ? fmtDuration : format === "clock" ? fmtClock : fmtNum;
  // Rich tooltip for the freshness "load time-of-day" chart: batch id, finished/started clock time,
  // run duration, and a late flag — so a spike is diagnosable without leaving the chart.
  const clockTip = (p: { active?: boolean; payload?: { payload: Record<string, unknown> }[] }) => {
    if (!p.active || !p.payload?.length) return null;
    const d = p.payload[0].payload as { value: number; ts: string; batchId?: unknown; durationSec?: number | null; anomaly?: number | null };
    const started = d.durationSec != null ? (d.value - d.durationSec / 3600 + 24) % 24 : null;
    return (
      <div className="rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs shadow-md">
        {d.batchId != null && <div className="font-medium text-navy">Batch {String(d.batchId)}</div>}
        <div className="text-slate-600">Finished <b className="text-navy">{fmtClock(d.value)}</b> · {d.ts}</div>
        {started != null && <div className="text-slate-500">Started {fmtClock(started)}</div>}
        {d.durationSec != null && <div className="text-slate-500">Ran {fmtDuration(d.durationSec)}</div>}
        {d.anomaly != null && <div className="font-medium text-rose-600">⚠ late vs typical</div>}
      </div>
    );
  };
  return (
    <ResponsiveContainer width="100%" height={height}>
      <ComposedChart data={data} margin={sparkline ? { top: 2, right: 2, bottom: 0, left: 2 } : { top: 8, right: 12, bottom: 0, left: 0 }}>
        <defs>
          <linearGradient id={gid} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={color} stopOpacity={0.25} />
            <stop offset="100%" stopColor={color} stopOpacity={0} />
          </linearGradient>
        </defs>
        {!sparkline && <CartesianGrid strokeDasharray="3 3" stroke="#eef2f7" />}
        {!sparkline && <XAxis dataKey="ts" tick={{ fontSize: 11 }} stroke="#94a3b8" />}
        {!sparkline && <YAxis domain={domain} tickFormatter={fmtVal} tick={{ fontSize: 11 }} stroke="#94a3b8" width={52} />}
        {sparkline && <YAxis domain={domain} hide />}
        {!sparkline && format === "clock" && <Tooltip content={clockTip as never} />}
        {!sparkline && format !== "clock" && <Tooltip formatter={(v: number | string) => fmtVal(Number(v))} />}
        {!sparkline && thresholds.map((t, i) => (
          <ReferenceLine
            key={i}
            y={t.value}
            stroke={t.color ?? "#f59e0b"}
            strokeDasharray="4 3"
            strokeWidth={1}
            label={t.label ? { value: t.label, position: "insideTopRight", fontSize: 10, fill: t.color ?? "#f59e0b" } : undefined}
          />
        ))}
        {hasBand && (
          <>
            {/* expected band: transparent base up to `lo`, then a shaded `span` to `hi` */}
            <Area dataKey="lo" stackId="band" stroke="none" fill="none" isAnimationActive={false} />
            <Area
              dataKey="span"
              stackId="band"
              stroke="none"
              fill="#94a3b8"
              fillOpacity={0.14}
              isAnimationActive={false}
            />
          </>
        )}
        <Area
          type="monotone"
          dataKey="value"
          stroke={color}
          strokeWidth={2}
          fill={`url(#${gid})`}
          dot={sparkline ? false : single ? { r: 4, fill: color } : { r: 2 }}
          isAnimationActive={false}
        />
        {(hasBand || data.some((d) => d.anomaly != null)) && (
          <Scatter dataKey="anomaly" fill="#ef4444" shape="circle" isAnimationActive={false} />
        )}
      </ComposedChart>
    </ResponsiveContainer>
  );
}
