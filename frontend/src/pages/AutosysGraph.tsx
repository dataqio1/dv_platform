import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import type { AutosysBoxNode, AutosysGraph as Graph, Integration } from "../types";
import { Card, Field, Spinner } from "../components/ui";
import { Combobox } from "../components/Combobox";
import { fmtDateTime } from "../tz";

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

export default function AutosysGraph() {
  const [params, setParams] = useSearchParams();
  const [sources, setSources] = useState<Integration[]>([]);
  const [boxes, setBoxes] = useState<string[]>([]);
  const [sourceId, setSourceId] = useState(params.get("source") ?? "");
  const [box, setBox] = useState(params.get("box") ?? "");
  const [day, setDay] = useState(params.get("day") ?? "");
  const [depth, setDepth] = useState(Number(params.get("depth") ?? 2));
  const [graph, setGraph] = useState<Graph | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    api.listIntegrations("job_source").then((r) => {
      setSources(r.data);
      if (!sourceId && r.data[0]) setSourceId(r.data[0].id);
    }).catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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
        </>
      )}
    </div>
  );
}
