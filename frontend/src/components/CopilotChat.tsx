import { useEffect, useRef, useState } from "react";
import { api } from "../api";

type Msg = { role: "user" | "assistant"; content: string; steps?: { tool: string; ok: boolean }[] };

/** Floating copilot chat: ask plain-English questions about your data (monitors, freshness,
 *  incidents, Autosys). Uses the team's configured LLM, or the built-in assistant. */
export function CopilotChat() {
  const [open, setOpen] = useState(false);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [configured, setConfigured] = useState<boolean | null>(null);
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (open && configured === null) {
      api.copilotStatus().then((r) => setConfigured(r.data.configured)).catch(() => setConfigured(false));
    }
  }, [open, configured]);

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [msgs, busy]);

  const send = async () => {
    const text = input.trim();
    if (!text || busy) return;
    const history = [...msgs, { role: "user" as const, content: text }];
    setMsgs(history);
    setInput("");
    setBusy(true);
    try {
      const r = await api.copilotChat(history.map((m) => ({ role: m.role, content: m.content })));
      setConfigured(r.data.configured);
      setMsgs((m) => [...m, {
        role: "assistant",
        content: r.data.answer || "(no answer)",
        steps: r.data.steps?.map((s) => ({ tool: s.tool, ok: s.ok })),
      }]);
    } catch (e) {
      setMsgs((m) => [...m, { role: "assistant", content: `Error: ${(e as Error).message}` }]);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <button
        onClick={() => setOpen((o) => !o)}
        title="Ask the copilot"
        className="fixed bottom-5 right-5 z-40 flex h-12 w-12 items-center justify-center rounded-full bg-teal text-white shadow-lg transition hover:bg-teal-600"
      >
        <svg viewBox="0 0 24 24" fill="none" className="h-6 w-6" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round">
          <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
        </svg>
      </button>

      {open && (
        <div className="fixed bottom-20 right-5 z-40 flex h-[32rem] w-96 flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
          <div className="flex items-center justify-between border-b border-slate-100 px-4 py-3">
            <div>
              <div className="text-sm font-semibold text-navy">Copilot</div>
              <div className="text-[11px] text-slate-400">
                {configured === false ? "Built-in assistant" : "Ask about your data health"}
              </div>
            </div>
            <button onClick={() => setOpen(false)} className="text-slate-400 hover:text-slate-600">✕</button>
          </div>

          <div className="flex-1 space-y-3 overflow-auto px-4 py-3">
            {msgs.length === 0 && (
              <div className="space-y-2 text-xs text-slate-400">
                <p>Try:</p>
                {["Do I have any open incidents?", "Which monitors do I have?", "Show my Autosys job sources"].map((ex) => (
                  <button key={ex} onClick={() => setInput(ex)} className="block w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-left text-slate-600 hover:bg-slate-50">
                    {ex}
                  </button>
                ))}
                {configured === false && (
                  <p className="pt-1 text-[11px] text-slate-400">
                    Using the built-in assistant. For richer answers, add an OpenAI or Anthropic copilot in
                    Administration → Integrations.
                  </p>
                )}
              </div>
            )}
            {msgs.map((m, i) => (
              <div key={i} className={m.role === "user" ? "text-right" : ""}>
                <div className={`inline-block max-w-[85%] whitespace-pre-wrap rounded-2xl px-3 py-2 text-sm ${
                  m.role === "user" ? "bg-teal text-white" : "bg-slate-100 text-navy"
                }`}>
                  {m.content}
                </div>
                {m.steps && m.steps.length > 0 && (
                  <div className="mt-1 text-[10px] text-slate-400">
                    used: {m.steps.map((s) => s.tool).join(", ")}
                  </div>
                )}
              </div>
            ))}
            {busy && <div className="text-xs text-slate-400">thinking…</div>}
            <div ref={endRef} />
          </div>

          <div className="flex items-center gap-2 border-t border-slate-100 p-3">
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter") send(); }}
              placeholder="Ask about monitors, freshness, incidents…"
              className="flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-teal"
            />
            <button onClick={send} disabled={busy || !input.trim()} className="rounded-lg bg-teal px-3 py-2 text-sm font-semibold text-white disabled:opacity-40">
              Send
            </button>
          </div>
        </div>
      )}
    </>
  );
}
