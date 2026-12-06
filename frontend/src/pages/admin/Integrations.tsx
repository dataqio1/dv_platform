import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../../api";
import type { Integration, IntegrationSpecs, Monitor, NotificationRoute, SystemInfo } from "../../types";
import { Button, Card, EmptyState, Field, HealthBadge, Spinner, TextInput } from "../../components/ui";
import { Combobox } from "../../components/Combobox";
import { SortTh, useSort } from "../../components/sortable";

const statusTone = (s: string) =>
  s === "active" ? "healthy" : s === "error" ? "critical" : "unknown";

export default function Integrations() {
  const [specs, setSpecs] = useState<IntegrationSpecs | null>(null);
  const [sys, setSys] = useState<SystemInfo | null>(null);
  const [channels, setChannels] = useState<Integration[]>([]);
  const [jobSources, setJobSources] = useState<Integration[]>([]);
  // add-job-source (Autosys) form
  const [jsName, setJsName] = useState("");
  const [jsUrl, setJsUrl] = useState("");
  const [jsToken, setJsToken] = useState("");
  const [jsBusy, setJsBusy] = useState(false);
  // add-BI-source (Tableau) form
  const [biSources, setBiSources] = useState<Integration[]>([]);
  const [tbName, setTbName] = useState("");
  const [tbUrl, setTbUrl] = useState("");
  const [tbSite, setTbSite] = useState("");
  const [tbToken, setTbToken] = useState("");
  const [tbBusy, setTbBusy] = useState(false);
  // add-copilot (LLM) form
  const [copilots, setCopilots] = useState<Integration[]>([]);
  const [cpProvider, setCpProvider] = useState("openai");
  const [cpName, setCpName] = useState("");
  const [cpKey, setCpKey] = useState("");
  const [cpModel, setCpModel] = useState("");
  const [cpUrl, setCpUrl] = useState("");
  const [cpBusy, setCpBusy] = useState(false);
  const [routes, setRoutes] = useState<NotificationRoute[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [specsErr, setSpecsErr] = useState<string | null>(null);

  // add-channel form
  const [provider, setProvider] = useState("slack");
  const [name, setName] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [testResult, setTestResult] = useState<Record<string, string>>({});

  // add-route form
  const [monitors, setMonitors] = useState<Monitor[]>([]);
  const [routeInteg, setRouteInteg] = useState("");
  const [routeSev, setRouteSev] = useState("warning");
  const [routeMonitor, setRouteMonitor] = useState(""); // "" = all monitors
  const [routeDims, setRouteDims] = useState<string[]>([]); // [] = all pillars
  const [quietOn, setQuietOn] = useState(false);
  const [quietStart, setQuietStart] = useState("22:00");
  const [quietEnd, setQuietEnd] = useState("06:00");
  const [quietTz, setQuietTz] = useState("");

  const reload = useCallback(() => {
    Promise.all([api.listIntegrations("channel"), api.listRoutes(), api.listIntegrations("job_source"), api.listIntegrations("copilot"), api.listIntegrations("bi_source")])
      .then(([i, r, j, c, b]) => {
        setChannels(i.data);
        setRoutes(r.data);
        setJobSources(j.data);
        setCopilots(c.data);
        setBiSources(b.data);
      })
      .catch((e) => setErr((e as Error).message))
      .finally(() => setLoaded(true));
  }, []);

  useEffect(() => {
    api.integrationSpecs().then((r) => setSpecs(r.data)).catch((e) => setSpecsErr((e as Error).message));
    api.systemInfo().then((r) => setSys(r.data)).catch(() => undefined);
    api.listMonitors().then((r) => setMonitors(r.data)).catch(() => undefined);
    reload();
  }, [reload]);

  const spec = useMemo(
    () => specs?.providers.find((p) => p.provider === provider),
    [specs, provider]
  );

  const add = async () => {
    setBusy(true);
    setErr(null);
    try {
      await api.createIntegration({ provider, name, values });
      setName("");
      setValues({});
      reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const addJobSource = async () => {
    if (!jsName.trim() || !jsUrl.trim()) return;
    setJsBusy(true);
    setErr(null);
    try {
      await api.createIntegration({
        provider: "autosys", name: jsName,
        values: { base_url: jsUrl, api_token: jsToken },
      });
      setJsName(""); setJsUrl(""); setJsToken("");
      reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setJsBusy(false);
    }
  };

  const addBiSource = async () => {
    if (!tbName.trim() || !tbUrl.trim()) return;
    setTbBusy(true);
    setErr(null);
    try {
      await api.createIntegration({
        provider: "tableau", name: tbName,
        values: { server_url: tbUrl, site: tbSite, token: tbToken },
      });
      setTbName(""); setTbUrl(""); setTbSite(""); setTbToken("");
      reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setTbBusy(false);
    }
  };

  const addCopilot = async () => {
    if (!cpName.trim() || !cpKey.trim()) return;
    setCpBusy(true);
    setErr(null);
    try {
      await api.createIntegration({
        provider: cpProvider, name: cpName,
        values: { api_key: cpKey, model: cpModel, ...(cpProvider === "openai" && cpUrl ? { base_url: cpUrl } : {}) },
      });
      setCpName(""); setCpKey(""); setCpModel(""); setCpUrl("");
      reload();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setCpBusy(false);
    }
  };

  const toggle = async (c: Integration) => {
    await api.updateIntegration(c.id, { enabled: !c.enabled }).catch((e) => setErr((e as Error).message));
    reload();
  };
  const test = async (c: Integration) => {
    const r = await api.testIntegration(c.id).catch((e) => ({ data: { ok: false, detail: (e as Error).message } }));
    setTestResult((m) => ({ ...m, [c.id]: `${r.data.ok ? "✓" : "✗"} ${r.data.detail}` }));
    reload();
  };
  const remove = async (c: Integration) => {
    if (!window.confirm(`Delete integration "${c.name}"? Its routes are removed too.`)) return;
    await api.deleteIntegration(c.id).catch((e) => setErr((e as Error).message));
    reload();
  };

  const toggleDim = (d: string) =>
    setRouteDims((cur) => (cur.includes(d) ? cur.filter((x) => x !== d) : [...cur, d]));

  const addRoute = async () => {
    if (!routeInteg) return;
    setErr(null);
    try {
      await api.createRoute({
        event: "incident_opened",
        min_severity: routeSev,
        integration_id: routeInteg,
        monitor_id: routeMonitor || undefined,
        dimensions: routeDims.length ? routeDims : undefined,
        quiet_hours:
          quietOn && quietStart && quietEnd
            ? { start: quietStart, end: quietEnd, ...(quietTz ? { tz: quietTz } : {}) }
            : undefined,
      });
      setRouteMonitor("");
      setRouteDims([]);
      setQuietOn(false);
      reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  };
  const removeRoute = async (r: NotificationRoute) => {
    await api.deleteRoute(r.id).catch((e) => setErr((e as Error).message));
    reload();
  };

  const integName = (id: string) => channels.find((c) => c.id === id)?.name ?? id.slice(0, 8);
  const monName = (id: string) => monitors.find((m) => m.id === id)?.name ?? id.slice(0, 8);
  const { sorted: sortedChannels, sort, requestSort } = useSort(channels, {
    channel: (c) => c.name,
    status: (c) => (c.enabled ? c.status : "disabled"),
    last_delivery: (c) => c.last_delivery_at,
  });

  if (!specs) {
    if (!loaded && !specsErr) return <Spinner />;
    return <p className="text-sm text-rose-600">{specsErr || "Could not load channels."}</p>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-navy">Integrations</h2>
        <p className="text-sm text-slate-500">
          A new incident at or above the severity you choose pages the channel once.
          Later updates stay on that same page.
        </p>
      </div>

      {sys?.is_local && (
        <div className="rounded-lg border border-sky-200 bg-sky-50 px-4 py-3 text-sm text-sky-800">
          In <b>local mode</b>, deliveries are <b>recorded</b> (shown below) rather than sent
          externally — so you can configure and test channels without live credentials.
        </div>
      )}
      {err && <p className="text-sm text-rose-600">{err}</p>}

      {/* Add a channel */}
      <Card className="space-y-4 p-4">
        <div className="text-sm font-semibold text-navy">Add a channel</div>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Field label="Provider">
            <Combobox
              value={provider}
              onChange={(v) => {
                setProvider(v);
                setValues({});
              }}
              allowCustom={false}
              options={specs.providers.filter((p) => (p.category ?? "channel") === "channel").map((p) => ({ value: p.provider, label: p.label }))}
            />
          </Field>
          <Field label="Name">
            <TextInput value={name} onChange={(e) => setName(e.target.value)} placeholder="#data-alerts" />
          </Field>
        </div>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {spec?.fields.map((f) => (
            <Field key={f.key} label={f.label + (f.secret ? " (secret)" : "")}>
              <TextInput
                type={f.input === "password" ? "password" : f.input === "number" ? "number" : "text"}
                value={values[f.key] ?? ""}
                onChange={(e) => setValues((m) => ({ ...m, [f.key]: e.target.value }))}
              />
            </Field>
          ))}
        </div>
        <div className="flex justify-end">
          <Button onClick={add} disabled={busy || !name}>
            {busy ? "Adding…" : "Add channel"}
          </Button>
        </div>
      </Card>

      {/* Channels */}
      {channels.length === 0 ? (
        <EmptyState
          title="No channels yet"
          hint="Add Slack, PagerDuty, email, Teams, or a webhook above."
        />
      ) : (
        <Card className="overflow-hidden">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
                <SortTh label="Channel" columnKey="channel" sort={sort} onSort={requestSort} className="px-4 py-2 font-semibold" />
                <SortTh label="Status" columnKey="status" sort={sort} onSort={requestSort} className="px-4 py-2 font-semibold" />
                <SortTh label="Last delivery" columnKey="last_delivery" sort={sort} onSort={requestSort} className="px-4 py-2 font-semibold" />
                <th className="px-4 py-2"></th>
              </tr>
            </thead>
            <tbody>
              {sortedChannels.map((c) => (
                <tr key={c.id} className="border-b border-slate-100 align-top last:border-0">
                  <td className="px-4 py-2">
                    <div className="font-medium text-navy">{c.name}</div>
                    <div className="text-xs text-slate-400">{c.provider}{c.has_secret ? " · secret set" : ""}</div>
                    {testResult[c.id] && <div className="mt-1 text-xs text-slate-500">{testResult[c.id]}</div>}
                    {c.last_error && <div className="mt-1 text-xs text-rose-500">{c.last_error}</div>}
                  </td>
                  <td className="px-4 py-2">
                    <HealthBadge status={statusTone(c.status)} label={c.enabled ? c.status : "disabled"} />
                  </td>
                  <td className="px-4 py-2 text-slate-500">
                    {c.last_delivery_at ? new Date(c.last_delivery_at).toLocaleString() : "—"}
                  </td>
                  <td className="px-4 py-2 text-right">
                    <div className="flex justify-end gap-3 text-xs font-medium">
                      <button onClick={() => test(c)} className="text-teal-700 hover:underline">Test</button>
                      <button onClick={() => toggle(c)} className="text-slate-500 hover:underline">
                        {c.enabled ? "Disable" : "Enable"}
                      </button>
                      <button onClick={() => remove(c)} className="text-slate-400 hover:text-rose-600">Delete</button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
      )}

      {/* Job sources (Autosys) — inbound ETL job status for freshness */}
      <div>
        <div className="mb-2 text-sm font-semibold text-navy">Job sources</div>
        <Card className="space-y-3 p-4">
          <p className="text-xs text-slate-500">
            Connect Autosys once. We discover its boxes and run status; a monitor's freshness can then
            read "fresh as of the box's last successful run" — no per-monitor URL or token.
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr,1.4fr,1fr,auto] sm:items-end">
            <Field label="Name">
              <TextInput value={jsName} onChange={(e) => setJsName(e.target.value)} placeholder="prod-autosys" />
            </Field>
            <Field label="AE REST base URL">
              <TextInput value={jsUrl} onChange={(e) => setJsUrl(e.target.value)} placeholder="https://autosys.example/ae" />
            </Field>
            <Field label="API token">
              <input
                type="password"
                value={jsToken}
                onChange={(e) => setJsToken(e.target.value)}
                placeholder="stored encrypted"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal"
              />
            </Field>
            <Button onClick={addJobSource} disabled={jsBusy || !jsName.trim() || !jsUrl.trim()}>
              Add source
            </Button>
          </div>
          {jobSources.length === 0 ? (
            <p className="text-xs text-slate-400">No job sources yet.</p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {jobSources.map((j) => (
                <li key={j.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                  <span className="min-w-0">
                    <span className="font-medium text-navy">{j.name}</span>
                    <span className="ml-2 text-xs text-slate-400">
                      {String((j.config as Record<string, unknown>)?.base_url ?? "")}{j.has_secret ? " · token set" : " · no token"}
                    </span>
                    {testResult[j.id] && <span className="ml-2 text-xs text-slate-500">{testResult[j.id]}</span>}
                  </span>
                  <span className="flex shrink-0 items-center gap-3">
                    <button onClick={() => test(j)} className="text-xs font-medium text-teal-700 hover:underline">Test</button>
                    <button onClick={() => remove(j)} className="text-xs text-slate-400 hover:text-rose-600">Delete</button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      {/* BI sources (Tableau) — dashboard/extract refresh status */}
      <div>
        <div className="mb-2 text-sm font-semibold text-navy">BI dashboards</div>
        <Card className="space-y-3 p-4">
          <p className="text-xs text-slate-500">
            Connect Tableau to see which dashboards are stale or failed to refresh — so a bad extract
            (usually downstream of a data-load problem) surfaces here and in the copilot.
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr,1.2fr,0.8fr,0.8fr,auto] sm:items-end">
            <Field label="Name">
              <TextInput value={tbName} onChange={(e) => setTbName(e.target.value)} placeholder="prod-tableau" />
            </Field>
            <Field label="REST base URL">
              <TextInput value={tbUrl} onChange={(e) => setTbUrl(e.target.value)} placeholder="https://tableau.example/api" />
            </Field>
            <Field label="Site">
              <TextInput value={tbSite} onChange={(e) => setTbSite(e.target.value)} placeholder="default" />
            </Field>
            <Field label="Access token">
              <input type="password" value={tbToken} onChange={(e) => setTbToken(e.target.value)}
                placeholder="stored encrypted"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal" />
            </Field>
            <Button onClick={addBiSource} disabled={tbBusy || !tbName.trim() || !tbUrl.trim()}>Add source</Button>
          </div>
          {biSources.length === 0 ? (
            <p className="text-xs text-slate-400">No BI sources yet.</p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {biSources.map((b) => (
                <li key={b.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                  <span className="min-w-0">
                    <span className="font-medium text-navy">{b.name}</span>
                    <span className="ml-2 text-xs text-slate-400">
                      {String((b.config as Record<string, unknown>)?.server_url ?? "")}{b.has_secret ? " · token set" : " · no token"}
                    </span>
                    {testResult[b.id] && <span className="ml-2 text-xs text-slate-500">{testResult[b.id]}</span>}
                  </span>
                  <span className="flex shrink-0 items-center gap-3">
                    <button onClick={() => test(b)} className="text-xs font-medium text-teal-700 hover:underline">Test</button>
                    <button onClick={() => remove(b)} className="text-xs text-slate-400 hover:text-rose-600">Delete</button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      {/* Copilot (per-tenant LLM for the in-app chat) */}
      <div>
        <div className="mb-2 text-sm font-semibold text-navy">Copilot</div>
        <Card className="space-y-3 p-4">
          <p className="text-xs text-slate-500">
            Connect your own LLM to power the in-app chat assistant. The API key is stored encrypted
            and used only for your team. Without one, the built-in assistant is used.
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[150px,1fr,1fr] sm:items-end">
            <Field label="Provider">
              <select
                value={cpProvider}
                onChange={(e) => setCpProvider(e.target.value)}
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal"
              >
                <option value="openai">OpenAI / compatible</option>
                <option value="anthropic">Anthropic (Claude)</option>
              </select>
            </Field>
            <Field label="Name">
              <TextInput value={cpName} onChange={(e) => setCpName(e.target.value)} placeholder="team-llm" />
            </Field>
            <Field label="Model">
              <TextInput value={cpModel} onChange={(e) => setCpModel(e.target.value)}
                placeholder={cpProvider === "anthropic" ? "claude-sonnet-4-6" : "gpt-4o"} />
            </Field>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr,1fr,auto] sm:items-end">
            <Field label="API key">
              <input type="password" value={cpKey} onChange={(e) => setCpKey(e.target.value)}
                placeholder="stored encrypted"
                className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal" />
            </Field>
            {cpProvider === "openai" ? (
              <Field label="Base URL (optional)">
                <TextInput value={cpUrl} onChange={(e) => setCpUrl(e.target.value)} placeholder="Azure/compatible endpoint" />
              </Field>
            ) : <div />}
            <Button onClick={addCopilot} disabled={cpBusy || !cpName.trim() || !cpKey.trim()}>Add copilot</Button>
          </div>
          {copilots.length === 0 ? (
            <p className="text-xs text-slate-400">No copilot configured — the built-in assistant is in use.</p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {copilots.map((c) => (
                <li key={c.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                  <span className="min-w-0">
                    <span className="font-medium text-navy">{c.name}</span>
                    <span className="ml-2 text-xs text-slate-400">
                      {c.provider}{(c.config as Record<string, unknown>)?.model ? ` · ${String((c.config as Record<string, unknown>).model)}` : ""}{c.has_secret ? " · key set" : " · no key"}
                    </span>
                    {testResult[c.id] && <span className="ml-2 text-xs text-slate-500">{testResult[c.id]}</span>}
                  </span>
                  <span className="flex shrink-0 items-center gap-3">
                    <button onClick={() => test(c)} className="text-xs font-medium text-teal-700 hover:underline">Test</button>
                    <button onClick={() => remove(c)} className="text-xs text-slate-400 hover:text-rose-600">Delete</button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      {/* Routing rules */}
      <div>
        <div className="mb-2 text-sm font-semibold text-navy">Incident routing</div>
        <Card className="space-y-3 p-4">
          <div className="space-y-3">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <Field label="When an incident opens, notify">
                <Combobox
                  value={routeInteg}
                  onChange={setRouteInteg}
                  allowCustom={false}
                  placeholder="select a channel"
                  options={channels.map((c) => ({ value: c.id, label: `${c.name} (${c.provider})` }))}
                />
              </Field>
              <Field label="At or above severity">
                <Combobox
                  value={routeSev}
                  onChange={setRouteSev}
                  allowCustom={false}
                  options={specs.severities.map((s) => ({ value: s, label: s }))}
                />
              </Field>
              <Field label="For monitor">
                <Combobox
                  value={routeMonitor}
                  onChange={setRouteMonitor}
                  allowCustom={false}
                  options={[{ value: "", label: "All monitors" }, ...monitors.map((m) => ({ value: m.id, label: m.name }))]}
                />
              </Field>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Field label="Pillars">
                <div className="flex flex-wrap gap-1.5">
                  {(specs.dimensions ?? []).map((d) => {
                    const on = routeDims.includes(d);
                    return (
                      <button
                        key={d}
                        type="button"
                        onClick={() => toggleDim(d)}
                        className={`rounded-full px-2.5 py-1 text-xs font-medium capitalize ring-1 ${
                          on ? "bg-teal/10 text-teal-700 ring-teal/30" : "bg-slate-50 text-slate-500 ring-slate-200 hover:bg-slate-100"
                        }`}
                      >
                        {d}
                      </button>
                    );
                  })}
                  <span className="self-center text-[11px] text-slate-400">
                    {routeDims.length ? "selected only" : "all pillars"}
                  </span>
                </div>
              </Field>
              <Field label="Quiet hours">
                <div className="flex flex-wrap items-center gap-2 text-sm">
                  <label className="flex items-center gap-1.5 text-slate-600">
                    <input type="checkbox" checked={quietOn} onChange={(e) => setQuietOn(e.target.checked)} />
                    Mute during
                  </label>
                  <input type="time" value={quietStart} disabled={!quietOn} onChange={(e) => setQuietStart(e.target.value)}
                    className="rounded border border-slate-300 px-1.5 py-1 text-sm disabled:bg-slate-50" />
                  <span className="text-slate-400">–</span>
                  <input type="time" value={quietEnd} disabled={!quietOn} onChange={(e) => setQuietEnd(e.target.value)}
                    className="rounded border border-slate-300 px-1.5 py-1 text-sm disabled:bg-slate-50" />
                  <input type="text" value={quietTz} disabled={!quietOn} placeholder="tz (e.g. America/New_York)"
                    onChange={(e) => setQuietTz(e.target.value)}
                    className="min-w-[160px] flex-1 rounded border border-slate-300 px-2 py-1 text-sm disabled:bg-slate-50" />
                </div>
              </Field>
            </div>

            <div className="flex justify-end">
              <Button onClick={addRoute} disabled={!routeInteg}>Add rule</Button>
            </div>
          </div>

          {routes.length === 0 ? (
            <p className="text-xs text-slate-400">No routing rules — incidents won't notify anyone yet.</p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {routes.map((r) => {
                const q = r.quiet_hours as { start?: string; end?: string; tz?: string } | undefined;
                return (
                  <li key={r.id} className="flex items-start justify-between py-2 text-sm">
                    <div className="text-slate-600">
                      <div>
                        <span className="font-medium text-navy">{r.event.replace("_", " ")}</span>
                        {" ≥ "}
                        <span className="font-medium">{r.min_severity}</span>
                        {" → "}
                        {integName(r.integration_id)}
                      </div>
                      <div className="mt-0.5 flex flex-wrap gap-1.5 text-[11px] text-slate-400">
                        <span className="rounded bg-slate-100 px-1.5 py-0.5">
                          {r.monitor_id ? monName(r.monitor_id) : "all monitors"}
                        </span>
                        <span className="rounded bg-slate-100 px-1.5 py-0.5 capitalize">
                          {r.dimensions && r.dimensions.length ? r.dimensions.join(", ") : "all pillars"}
                        </span>
                        {q?.start && q?.end && (
                          <span className="rounded bg-amber-50 px-1.5 py-0.5 text-amber-700">
                            quiet {q.start}–{q.end}{q.tz ? ` ${q.tz}` : ""}
                          </span>
                        )}
                      </div>
                    </div>
                    <button onClick={() => removeRoute(r)} className="text-xs text-slate-400 hover:text-rose-600">
                      Remove
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </Card>
      </div>
    </div>
  );
}
