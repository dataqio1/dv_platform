import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api";
import type { AutosysBoxNode, AutosysGraph as Graph, Integration } from "../types";
import { Card, Field, Spinner } from "../components/ui";
import { Combobox } from "../components/Combobox";
import { TrendChart } from "../components/TrendChart";
import { fmtDateTime, hourOfDayInTz } from "../tz";

type HistorySeries = { name: string; series: { day: string; status: string; end: string | null; duration_seconds: number | null }[] };

const STATUS_DOT: Record<string, string> = {
  success: "bg-emerald-500", failure: "bg-rose-500", running: "bg-sky-500",
  on_hold: "bg-amber-400", inactive: "bg-slate-300",
};
const STATUS_PILL: Record<string, string> = {
  success: "bg-emerald-50 text-emerald-700", failure: "bg-rose-50 text-rose-700",
  running: "bg-sky-50 text-sky-700", on_hold: "bg-amber-50 text-amber-700",
};

function tooltip(n: AutosysBoxNode): string {
  if (!n.day) return "no run on this day";
  const d = n.day;
  const dur = d.duration_seconds != null ? ` · ${Math.round(d.duration_seconds / 60)}m` : "";
  return `${d.status}${dur}\n${d.start ?? "?"} → ${d.end ?? "?"}\nexit ${d.exit_code ?? "—"} · ${d.raw_status ?? ""}`;
}

function Row({ n, root }: { n: AutosysBoxNode; root?: boolean }) {
  const st = n.day?.status ?? "unknown";
  return (
    <span className={`inline-flex items-center gap-2 rounded-md px-2 py-1 ${root ? "bg-teal/10 ring-1 ring-teal/30" : ""}`} title={tooltip(n)}>
      <span className={`h-2 w-2 shrink-0 rounded-full ${STATUS_DOT[st] ?? "bg-slate-300"}`} />
      <span className={`text-sm ${root ? "font-semibold text-navy" : "text-slate-700"}`}>{n.name}</span>
      {n.day?.end && <span className="text-[11px] text-slate-400">{fmtDateTime(n.day.end)}</span>}
      <span className={`rounded-full px-1.5 py-0.5 text-[10px] font-medium ${STATUS_PILL[st] ?? "bg-slate-100 text-slate-500"}`}>{st}</span>
    </span>
  );
}

// One side of the tree (upstream or downstream), recursively, deduped + cycle-safe.
function Branch({ name, dir, byName, adj, seen }: {
  name: string; dir: "up" | "down";
  byName: Map<string, AutosysBoxNode>; adj: (n: string) => string[]; seen: Set<string>;
}) {
  const node = byName.get(name);
  if (!node) return null;
  if (seen.has(name)) {
    return <div className="py-0.5 pl-3 text-slate-400"><Row n={node} /> <span className="text-[10px]">(shown above)</span></div>;
  }
  const next = new Set(seen).add(name);
  const kids = adj(name);
  return (
    <div className="border-l border-slate-200 pl-3">
      <div className="py-0.5"><Row n={node} /></div>
      {kids.map((k) => <Branch key={k} name={k} dir={dir} byName={byName} adj={adj} seen={next} />)}
    </div>
  );
}

// A realistic sample pipeline shown when no Autosys source is connected yet, so the screen is
// presentable out of the box. Clearly labeled as sample; dates are relative to today.
function buildSample(): { graph: Graph; history: HistorySeries[] } {
  const d = (off: number) => new Date(Date.now() - off * 86_400_000).toISOString().slice(0, 10);
  const t = (off: number, hh: number, mm: number) =>
    `${d(off)}T${String(hh).padStart(2, "0")}:${String(Math.max(0, mm)).padStart(2, "0")}:00Z`;
  const node = (name: string, relation: AutosysBoxNode["relation"], depth: number, deps: string[], status: string, mm: number): AutosysBoxNode => ({
    name, relation, depth, depends_on: deps,
    day: {
      status, raw_status: status === "success" ? "SU" : status === "failure" ? "FA" : "RU",
      start: t(0, 1, mm - 8), end: status === "running" ? null : t(0, 1, mm),
      exit_code: status === "failure" ? 1 : 0, duration_seconds: 480,
    },
  });
  const graph: Graph = {
    root: "LOAD_ORDERS", day: d(0), depth: 2, truncated: false,
    nodes: [
      node("RAW_INGEST", "ancestor", 2, [], "success", 8),
      node("STG_ORDERS", "ancestor", 1, ["RAW_INGEST"], "success", 14),
      node("STG_CUSTOMERS", "ancestor", 1, ["RAW_INGEST"], "success", 16),
      node("LOAD_ORDERS", "root", 0, ["STG_ORDERS", "STG_CUSTOMERS"], "success", 25),
      node("DM_ORDERS_DAILY", "descendant", 1, ["LOAD_ORDERS"], "success", 40),
      node("REPORT_SALES", "descendant", 2, ["DM_ORDERS_DAILY"], "running", 55),
    ],
    edges: [
      { from: "RAW_INGEST", to: "STG_ORDERS" }, { from: "RAW_INGEST", to: "STG_CUSTOMERS" },
      { from: "STG_ORDERS", to: "LOAD_ORDERS" }, { from: "STG_CUSTOMERS", to: "LOAD_ORDERS" },
      { from: "LOAD_ORDERS", to: "DM_ORDERS_DAILY" }, { from: "DM_ORDERS_DAILY", to: "REPORT_SALES" },
    ],
  };
  const fails: Record<string, number[]> = { LOAD_ORDERS: [4], STG_ORDERS: [9] };  // a couple of red cells
  const history: HistorySeries[] = graph.nodes.map((n) => ({
    name: n.name,
    series: Array.from({ length: 14 }, (_, i) => {
      const off = 13 - i;
      const failed = (fails[n.name] ?? []).includes(off);
      const mm = 25 + ((off * 7) % 9) - 4;  // gentle completion-time drift
      return { day: d(off), status: failed ? "failure" : "success",
               end: failed ? null : t(off, 1, mm), duration_seconds: 480 };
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

  const { byName, parents, children } = useMemo(() => {
    const bn = new Map((graph?.nodes ?? []).map((n) => [n.name, n]));
    const up: Record<string, string[]> = {}, down: Record<string, string[]> = {};
    for (const e of graph?.edges ?? []) {
      (up[e.to] ||= []).push(e.from);     // e.to depends on e.from → from is upstream parent
      (down[e.from] ||= []).push(e.to);
    }
    return { byName: bn, parents: (n: string) => up[n] ?? [], children: (n: string) => down[n] ?? [] };
  }, [graph]);

  const rootNode = graph ? byName.get(graph.root) : null;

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
          <Card className="space-y-4 p-4">
            <div>
              <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">▲ Upstream — what {graph.root} waits on</div>
              {parents(graph.root).length === 0 ? <p className="pl-3 text-xs text-slate-400">no upstream dependencies</p> :
                parents(graph.root).map((p) => <Branch key={p} name={p} dir="up" byName={byName} adj={parents} seen={new Set([graph.root])} />)}
            </div>
            <div className="border-y border-slate-100 py-2"><Row n={rootNode} root /></div>
            <div>
              <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">▼ Downstream — what waits on {graph.root}</div>
              {children(graph.root).length === 0 ? <p className="pl-3 text-xs text-slate-400">nothing depends on this box</p> :
                children(graph.root).map((c) => <Branch key={c} name={c} dir="down" byName={byName} adj={children} seen={new Set([graph.root])} />)}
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
