import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api";
import type { AutosysBoxNode, AutosysGraph as Graph, Integration } from "../types";
import { Card, Field, Spinner } from "../components/ui";
import { Combobox } from "../components/Combobox";
import { TrendChart } from "../components/TrendChart";
import { appTz, fmtDateTime, hourOfDayInTz } from "../tz";

// Compact HH:MM in the user's timezone — for the last-exec label under each node.
const clock = (iso: string | null | undefined): string => {
  if (!iso) return "";
  try {
    return new Intl.DateTimeFormat("en-GB", { timeZone: appTz(), hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(iso));
  } catch {
    return "";
  }
};

type HistorySeries = { name: string; series: { day: string; status: string; end: string | null; duration_seconds: number | null }[] };

// Node fill by status (SVG hex, not tailwind classes).
const FILL: Record<string, string> = {
  success: "#34d399", failure: "#f43f5e", running: "#38bdf8", on_hold: "#fbbf24", inactive: "#cbd5e1",
};
const LEGEND: [string, string][] = [["success", "#34d399"], ["failure", "#f43f5e"], ["running", "#38bdf8"], ["on hold", "#fbbf24"]];

// Left→right layered layout: x = dependency level (longest path from a source), so a box is always
// to the right of everything it waits on — i.e. roughly in execution-time order (upstream left,
// downstream right). We don't use a strict time axis because cadences differ (daily vs weekly jobs
// would scatter), but within a column nodes are ordered by completion time so it's time-ish.
function layoutLayered(graph: Graph): { pos: Map<string, { x: number; y: number }>; minX: number; maxX: number; minY: number; maxY: number } {
  const names = new Set(graph.nodes.map((n) => n.name));
  const deps = new Map(graph.nodes.map((n) => [n.name, (n.depends_on ?? []).filter((d) => names.has(d))]));
  const level = new Map<string, number>();
  const visiting = new Set<string>();
  const calc = (name: string): number => {
    const cached = level.get(name);
    if (cached !== undefined) return cached;
    if (visiting.has(name)) return 0; // cycle guard
    visiting.add(name);
    const ds = deps.get(name) ?? [];
    const lv = ds.length ? Math.max(...ds.map(calc)) + 1 : 0;
    visiting.delete(name);
    level.set(name, lv);
    return lv;
  };
  graph.nodes.forEach((n) => calc(n.name));

  const cols = new Map<number, string[]>();
  graph.nodes.forEach((n) => {
    const l = level.get(n.name) ?? 0;
    if (!cols.has(l)) cols.set(l, []);
    cols.get(l)!.push(n.name);
  });
  const endOf = new Map(graph.nodes.map((n) => [n.name, n.day?.end ?? "~"])); // "~" sorts last (no run)
  const COLW = 210, ROWH = 74;
  const pos = new Map<string, { x: number; y: number }>();
  for (const l of [...cols.keys()].sort((a, b) => a - b)) {
    const col = cols.get(l)!.sort((a, b) => endOf.get(a)!.localeCompare(endOf.get(b)!) || a.localeCompare(b));
    col.forEach((name, i) => pos.set(name, { x: l * COLW, y: (i - (col.length - 1) / 2) * ROWH }));
  }
  let minX = 0, maxX = 0, minY = 0, maxY = 0;
  pos.forEach((p) => { minX = Math.min(minX, p.x); maxX = Math.max(maxX, p.x); minY = Math.min(minY, p.y); maxY = Math.max(maxY, p.y); });
  return { pos, minX, maxX, minY, maxY };
}

function NodeTooltip({ n, x, y }: { n: AutosysBoxNode; x: number; y: number }) {
  const color = FILL[n.day?.status ?? "unknown"] ?? "#94a3b8";
  const dur = n.day?.duration_seconds != null ? `${Math.round(n.day.duration_seconds / 60)}m` : "—";
  return (
    <div style={{ position: "fixed", left: x + 14, top: y + 14, zIndex: 50 }}
      className="pointer-events-none w-64 rounded-lg border border-slate-200 bg-white p-3 text-xs shadow-xl">
      <div className="mb-1 flex items-center gap-2">
        <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: color }} />
        <span className="font-semibold text-navy">{n.name}</span>
      </div>
      {n.day ? (
        <div className="space-y-0.5 text-slate-600">
          <div><span className="text-slate-400">status </span>{n.day.status}{n.day.raw_status ? ` (${n.day.raw_status})` : ""}</div>
          <div><span className="text-slate-400">start </span>{n.day.start ? fmtDateTime(n.day.start) : "—"}</div>
          <div><span className="text-slate-400">end </span>{n.day.end ? fmtDateTime(n.day.end) : "running…"}</div>
          <div><span className="text-slate-400">duration </span>{dur} · <span className="text-slate-400">exit </span>{n.day.exit_code ?? "—"}</div>
        </div>
      ) : <p className="text-slate-400">no run on this day</p>}
      {n.depends_on.length > 0 && (
        <div className="mt-1.5 border-t border-slate-100 pt-1.5 text-slate-500">
          <span className="text-slate-400">waits on </span>{n.depends_on.join(", ")}
        </div>
      )}
    </div>
  );
}

function GraphView({ graph, onSelect }: { graph: Graph; onSelect: (b: string) => void }) {
  const layout = useMemo(() => layoutLayered(graph), [graph]);
  const PAD = 110;
  const initVb = useMemo(
    () => ({ x: layout.minX - PAD, y: layout.minY - PAD, w: (layout.maxX - layout.minX) + 2 * PAD, h: (layout.maxY - layout.minY) + 2 * PAD }),
    [layout],
  );
  const svgRef = useRef<SVGSVGElement>(null);
  const pan = useRef<{ x: number; y: number } | null>(null);
  const moved = useRef(false);
  const [vb, setVb] = useState(initVb);
  const [hover, setHover] = useState<{ n: AutosysBoxNode; x: number; y: number } | null>(null);

  useEffect(() => setVb(initVb), [initVb]);

  // Wheel zoom toward the cursor (non-passive listener so we can stop the page from scrolling).
  useEffect(() => {
    const el = svgRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rect = el.getBoundingClientRect();
      setVb((v) => {
        const px = v.x + ((e.clientX - rect.left) / rect.width) * v.w;
        const py = v.y + ((e.clientY - rect.top) / rect.height) * v.h;
        const w = Math.min(Math.max(v.w * (e.deltaY > 0 ? 1.1 : 0.9), initVb.w / 6), initVb.w * 3);
        const h = w * (v.h / v.w);
        return { x: px - (px - v.x) * (w / v.w), y: py - (py - v.y) * (h / v.h), w, h };
      });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [initVb]);

  const onDown = (e: { clientX: number; clientY: number }) => { pan.current = { x: e.clientX, y: e.clientY }; moved.current = false; };
  const onMove = (e: { clientX: number; clientY: number }) => {
    if (!pan.current || !svgRef.current) return;
    const rect = svgRef.current.getBoundingClientRect();
    const dx = e.clientX - pan.current.x, dy = e.clientY - pan.current.y;
    if (Math.abs(dx) + Math.abs(dy) > 3) moved.current = true;
    pan.current = { x: e.clientX, y: e.clientY };
    setVb((v) => ({ ...v, x: v.x - dx * (v.w / rect.width), y: v.y - dy * (v.h / rect.height) }));
  };
  const zoom = (f: number) => setVb((v) => {
    const w = Math.min(Math.max(v.w * f, initVb.w / 6), initVb.w * 3);
    const h = w * (v.h / v.w);
    return { x: v.x + (v.w - w) / 2, y: v.y + (v.h - h) / 2, w, h };
  });
  const btn = "grid h-7 w-7 place-items-center rounded-md border border-slate-200 bg-white text-base leading-none text-slate-600 shadow-sm hover:bg-slate-50";

  return (
    <div className="relative">
      <div className="absolute right-2 top-2 z-10 flex flex-col gap-1">
        <button className={btn} title="Zoom in" onClick={() => zoom(0.8)}>+</button>
        <button className={btn} title="Zoom out" onClick={() => zoom(1.25)}>−</button>
        <button className={btn} title="Reset view" onClick={() => setVb(initVb)}>⤢</button>
      </div>
      <svg ref={svgRef} viewBox={`${vb.x} ${vb.y} ${vb.w} ${vb.h}`}
        className="block w-full cursor-grab active:cursor-grabbing" style={{ maxHeight: 560, touchAction: "none" }}
        role="img" aria-label="Autosys dependency graph"
        onMouseDown={onDown} onMouseMove={onMove} onMouseUp={() => { pan.current = null; }}
        onMouseLeave={() => { pan.current = null; setHover(null); }}>
        {graph.edges.map((e, i) => {
          const a = layout.pos.get(e.from), b = layout.pos.get(e.to);
          return a && b ? <line key={i} x1={a.x} y1={a.y} x2={b.x} y2={b.y} stroke="#cbd5e1" strokeWidth={1.5} /> : null;
        })}
        {graph.nodes.map((n) => {
          const p = layout.pos.get(n.name);
          if (!p) return null;
          const st = n.day?.status ?? "unknown";
          const isRoot = n.name === graph.root;
          const r = isRoot ? 13 : 9;
          return (
            <g key={n.name} transform={`translate(${p.x},${p.y})`} className="cursor-pointer"
              onMouseEnter={(e) => setHover({ n, x: e.clientX, y: e.clientY })}
              onMouseMove={(e) => setHover((h) => (h && h.n.name === n.name ? { n, x: e.clientX, y: e.clientY } : h))}
              onMouseLeave={() => setHover((h) => (h && h.n.name === n.name ? null : h))}
              onClick={() => { if (!moved.current) onSelect(n.name); }}>
              <circle r={r} fill={FILL[st] ?? "#94a3b8"} stroke={isRoot ? "#0d9488" : "#ffffff"} strokeWidth={isRoot ? 3 : 1.5} />
              <text y={-r - 6} textAnchor="middle" style={{ fontSize: 11, fill: isRoot ? "#0f172a" : "#475569", fontWeight: isRoot ? 600 : 400 }}>{n.name}</text>
              <text y={r + 13} textAnchor="middle" style={{ fontSize: 9, fill: "#94a3b8" }}>
                {n.day ? (n.day.end ? clock(n.day.end) : "running") : "—"}
              </text>
            </g>
          );
        })}
      </svg>
      {hover && <NodeTooltip n={hover.n} x={hover.x} y={hover.y} />}
    </div>
  );
}

// A realistic sample pipeline shown when no Autosys source is connected yet, so the screen is
// presentable out of the box. Clearly labeled as sample; dates are relative to today.
// ~20-box sample pipeline (raw → staging → core load → marts → reports) so the empty-state graph
// looks full and realistic. Everything connects to the root (LOAD_ORDERS) so the radial layout
// places it all. [name, deps, status-on-the-day].
const SAMPLE_SPEC: [string, string[], string][] = [
  ["RAW_ORDERS", [], "success"], ["RAW_RETURNS", [], "success"],
  ["RAW_CUSTOMERS", [], "success"], ["RAW_CRM", [], "success"], ["RAW_WEB", [], "success"],
  ["RAW_PAYMENTS", [], "success"], ["RAW_LEDGER", [], "success"],
  ["STG_ORDERS", ["RAW_ORDERS", "RAW_RETURNS"], "success"],
  ["STG_CUSTOMERS", ["RAW_CUSTOMERS", "RAW_CRM", "RAW_WEB"], "success"],
  ["STG_PAYMENTS", ["RAW_PAYMENTS", "RAW_LEDGER"], "success"],
  ["LOAD_ORDERS", ["STG_ORDERS", "STG_CUSTOMERS", "STG_PAYMENTS"], "success"],  // root
  ["DM_SALES_DAILY", ["LOAD_ORDERS"], "success"],
  ["DM_REVENUE", ["LOAD_ORDERS"], "running"],
  ["DM_ORDERS_HOURLY", ["LOAD_ORDERS"], "success"],
  ["DM_CHURN", ["LOAD_ORDERS"], "on_hold"],
  ["RPT_EXEC_DASH", ["DM_SALES_DAILY", "DM_REVENUE"], "success"],
  ["RPT_REGIONAL", ["DM_SALES_DAILY"], "success"],
  ["RPT_FINANCE", ["DM_REVENUE"], "failure"],
  ["RPT_OPS", ["DM_ORDERS_HOURLY"], "success"],
  ["RPT_RETENTION", ["DM_CHURN"], "success"],
];

function buildSample(): { graph: Graph; history: HistorySeries[] } {
  const d = (off: number) => new Date(Date.now() - off * 86_400_000).toISOString().slice(0, 10);
  const t = (off: number, mm: number) => `${d(off)}T01:${String(Math.max(0, mm)).padStart(2, "0")}:00Z`;
  const root = "LOAD_ORDERS";
  const mmFor = (n: string) => n.startsWith("RAW_") ? 5 : n.startsWith("STG_") ? 13 : n.startsWith("LOAD_") ? 25 : n.startsWith("DM_") ? 40 : 55;
  const relFor = (n: string): AutosysBoxNode["relation"] =>
    n === root ? "root" : (n.startsWith("DM_") || n.startsWith("RPT_")) ? "descendant" : "ancestor";
  const rawOf = (s: string) => s === "success" ? "SU" : s === "failure" ? "FA" : s === "running" ? "RU" : "OH";

  const nodes: AutosysBoxNode[] = SAMPLE_SPEC.map(([name, deps, status]) => {
    const mm = mmFor(name);
    return {
      name, relation: relFor(name), depth: 0, depends_on: deps,
      day: {
        status, raw_status: rawOf(status),
        start: t(0, mm - 8), end: status === "running" ? null : t(0, mm),
        exit_code: status === "failure" ? 1 : 0, duration_seconds: 480,
      },
    };
  });
  const edges = SAMPLE_SPEC.flatMap(([name, deps]) => deps.map((up) => ({ from: up, to: name })));
  const graph: Graph = { root, day: d(0), depth: 3, truncated: false, nodes, edges };

  const fails: Record<string, number[]> = { RPT_FINANCE: [3, 8], DM_REVENUE: [6], STG_PAYMENTS: [10] };
  const history: HistorySeries[] = SAMPLE_SPEC.map(([name]) => ({
    name,
    series: Array.from({ length: 14 }, (_, i) => {
      const off = 13 - i;
      const failed = (fails[name] ?? []).includes(off);
      const mm = mmFor(name) + ((off * 7) % 9) - 4;  // gentle completion-time drift
      return { day: d(off), status: failed ? "failure" : "success",
               end: failed ? null : t(off, mm), duration_seconds: 480 };
    }),
  }));
  return { graph, history };
}

export default function AutosysGraph() {
  const [params, setParams] = useSearchParams();
  const [sources, setSources] = useState<Integration[]>([]);
  const [boxes, setBoxes] = useState<string[]>([]);
  const [sourceId, setSourceId] = useState(params.get("source") ?? "");
  const [box, setBox] = useState(params.get("box") ?? "");
  const [day, setDay] = useState(params.get("day") ?? "");
  const [depth, setDepth] = useState(Number(params.get("depth") ?? 2));
  const [graph, setGraph] = useState<Graph | null>(null);
  const [history, setHistory] = useState<HistorySeries[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [sourcesLoaded, setSourcesLoaded] = useState(false);
  const WINDOW = 14;

  // No Autosys connected yet → show a labeled sample so the screen is presentable.
  const demo = sourcesLoaded && sources.length === 0;
  const demoData = useMemo(() => buildSample(), []);

  useEffect(() => {
    api.listIntegrations("job_source").then((r) => {
      // Defensive: only Autosys job sources belong here — never a notification channel, even if a
      // stale backend ignores the category filter. With none, the screen shows the sample.
      const js = r.data.filter((i) => i.category === "job_source");
      setSources(js);
      if (!sourceId && js[0]) setSourceId(js[0].id);
    }).catch(() => undefined).finally(() => setSourcesLoaded(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (demo) { setGraph(demoData.graph); setHistory(demoData.history); setLoading(false); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [demo]);

  useEffect(() => {
    if (!sourceId) return;
    api.discoverBoxes(sourceId).then((r) => {
      const names = r.data.boxes.map((b) => b.name);
      setBoxes(names);
      if (!box && names[0]) setBox(names[0]);
    }).catch(() => setBoxes([]));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sourceId]);

  useEffect(() => {
    if (demo) return;
    if (!sourceId || !box) { setGraph(null); return; }
    setLoading(true); setErr(null);
    // keep the URL shareable / contextual-link friendly
    setParams({ source: sourceId, box, depth: String(depth), ...(day ? { day } : {}) }, { replace: true });
    api.autosysGraph(sourceId, box, day || undefined, depth)
      .then((r) => setGraph(r.data))
      .catch((e) => setErr((e as Error).message))
      .finally(() => setLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sourceId, box, day, depth]);

  useEffect(() => {
    if (demo) return;
    if (!sourceId || !box) { setHistory(null); return; }
    const since = new Date(Date.now() - WINDOW * 86400000).toISOString().slice(0, 10);
    api.autosysHistory(sourceId, box, { since, depth })
      .then((r) => setHistory(r.data.boxes)).catch(() => setHistory(null));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sourceId, box, depth]);

  const { days, statusGrid, rootPoints } = useMemo(() => {
    const h = history ?? [];
    const daySet = new Set<string>();
    const grid: Record<string, Record<string, string>> = {};
    for (const b of h) {
      grid[b.name] = {};
      for (const r of b.series) { daySet.add(r.day); grid[b.name][r.day] = r.status; }
    }
    const root = h.find((b) => b.name === (graph?.root ?? box));
    const pts = (root?.series ?? [])
      .filter((r) => r.end)
      .map((r) => ({ ts: r.day, value: hourOfDayInTz(new Date(r.end as string)), anomaly: r.status === "failure" }));
    return { days: [...daySet].sort(), statusGrid: grid, rootPoints: pts };
  }, [history, box, graph]);

  const rootNode = graph ? graph.nodes.find((n) => n.name === graph.root) ?? null : null;

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-2xl font-bold text-navy">Autosys job graph</h1>
        <p className="text-sm text-slate-500">Dependency tree around a box — upstream it waits on, downstream it feeds — with each box's status on a day.</p>
      </div>

      {demo && (
        <Card className="flex flex-wrap items-center justify-between gap-3 border-amber-200 bg-amber-50/60 p-4">
          <div>
            <div className="text-sm font-semibold text-amber-900">Sample data</div>
            <p className="text-xs text-amber-800">
              No Autosys source is connected yet — this is a preview. Connect Autosys to see your real
              job graph, statuses, and history.
            </p>
          </div>
          <Link to="/admin/integrations" className="rounded-lg bg-teal px-3 py-2 text-sm font-semibold text-white hover:bg-teal-600">
            Connect Autosys
          </Link>
        </Card>
      )}

      {!demo && (
      <Card className="grid grid-cols-1 gap-3 p-4 sm:grid-cols-4">
        <Field label="Source">
          <select value={sourceId} onChange={(e) => { setSourceId(e.target.value); setBox(""); }}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal">
            <option value="">Select a source…</option>
            {sources.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
        </Field>
        <Field label="Box">
          <Combobox value={box} onChange={setBox} allowCustom options={boxes}
            placeholder={boxes.length ? "pick a box" : "type a box name"} />
        </Field>
        <Field label="Day">
          <input type="date" value={day} onChange={(e) => setDay(e.target.value)}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal" />
        </Field>
        <Field label="Depth">
          <select value={depth} onChange={(e) => setDepth(Number(e.target.value))}
            className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal">
            {[1, 2, 3, 4].map((d) => <option key={d} value={d}>{d} hop{d > 1 ? "s" : ""}</option>)}
          </select>
        </Field>
      </Card>
      )}

      {err && <p className="text-sm text-rose-600">{err}</p>}
      {loading ? <Spinner /> : !graph || !rootNode ? (
        <Card className="p-6 text-center text-sm text-slate-400">Pick a source and box to see its dependency graph.</Card>
      ) : (
        <>
          {graph.truncated && <p className="rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">Graph truncated — increase depth carefully or start from a more specific box.</p>}
          <Card className="p-3">
            <GraphView graph={graph} onSelect={(b) => setBox(b)} />
            <div className="flex flex-wrap items-center justify-between gap-2 px-2 pb-1 pt-2 text-[11px] text-slate-400">
              <span>Status on {graph.day} · click a box to re-center · hover for run details</span>
              <span className="flex items-center gap-3">
                {LEGEND.map(([label, c]) => (
                  <span key={label} className="inline-flex items-center gap-1">
                    <span className="h-2.5 w-2.5 rounded-full" style={{ background: c }} />{label}
                  </span>
                ))}
              </span>
            </div>
          </Card>

          {history && history.length > 0 && (
            <Card className="space-y-4 p-4">
              <div className="text-sm font-semibold text-navy">History — last {WINDOW} days</div>
              <div>
                <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">Runs by box &amp; day (red = failed)</div>
                <div className="overflow-x-auto">
                  <table className="border-separate" style={{ borderSpacing: "2px" }}>
                    <tbody>
                      {history.map((b) => (
                        <tr key={b.name}>
                          <td className="whitespace-nowrap pr-2 text-right text-xs text-slate-600">{b.name}</td>
                          {days.map((d) => {
                            const st = statusGrid[b.name]?.[d];
                            const c = st === "success" ? "bg-emerald-400" : st === "failure" ? "bg-rose-500"
                              : st === "running" ? "bg-sky-400" : st ? "bg-amber-300" : "bg-slate-100";
                            return <td key={d}><span title={`${b.name} · ${d}: ${st ?? "no run"}`} className={`block h-4 w-4 rounded-sm ${c}`} /></td>;
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
              {rootPoints.length > 1 && (
                <div>
                  <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">{graph.root} — completion time of day (spot drift)</div>
                  <TrendChart points={rootPoints} format="clock" color="#0d9488" />
                </div>
              )}
            </Card>
          )}
        </>
      )}
    </div>
  );
}
