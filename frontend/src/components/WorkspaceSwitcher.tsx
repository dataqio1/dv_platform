import { useEffect, useRef, useState } from "react";
import { usePrefs } from "../prefs";
import { Icon } from "./vex";

const ROLE_LABEL: Record<string, string> = {
  org_admin: "Org admin",
  group_admin: "Group admin",
  editor: "Editor",
  viewer: "Viewer",
  report_viewer: "Report viewer",
};

/** Top-bar team (tenant) switcher. Each team is a fully isolated tenant; picking one sets the
 *  X-Group-Id all requests carry, then reloads so the app refetches within that tenant. Shows a
 *  static label when the user belongs to a single team (nothing to switch). */
export function WorkspaceSwitcher() {
  const { teams, activeGroupId, switchTeam } = usePrefs();
  const [open, setOpen] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onClick = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, [open]);

  if (teams.length === 0) return null;
  const active = teams.find((t) => t.group_id === activeGroupId) ?? teams[0];
  const single = teams.length === 1;

  const chip = (
    <span className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-sm font-semibold text-navy">
      <Icon name="projects" className="h-4 w-4 text-slate-400" />
      <span className="max-w-[160px] truncate">{active?.name ?? "—"}</span>
      {!single && <Icon name="chevron" className="h-3.5 w-3.5 text-slate-400" />}
    </span>
  );

  if (single) {
    return <span title="Your team (tenant)">{chip}</span>;
  }

  return (
    <div className="relative" ref={boxRef}>
      <button
        onClick={() => setOpen((o) => !o)}
        title="Switch team"
        className="rounded-md hover:bg-slate-50"
      >
        {chip}
      </button>
      {open && (
        <div className="absolute left-0 top-9 z-50 w-64 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xl">
          <div className="border-b border-slate-100 px-3 py-2 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
            Your teams
          </div>
          <div className="max-h-80 overflow-auto py-1">
            {teams.map((t) => {
              const isActive = t.group_id === active?.group_id;
              return (
                <button
                  key={t.group_id}
                  onClick={() => { setOpen(false); switchTeam(t.group_id); }}
                  className={`flex w-full items-center justify-between gap-2 px-3 py-2 text-left hover:bg-slate-50 ${
                    isActive ? "bg-teal/5" : ""
                  }`}
                >
                  <span className="min-w-0">
                    <span className="block truncate text-sm font-medium text-navy">{t.name}</span>
                    <span className="block truncate text-[11px] text-slate-400">{ROLE_LABEL[t.role] ?? t.role}</span>
                  </span>
                  {isActive && <span className="h-2 w-2 shrink-0 rounded-full bg-teal" title="current" />}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
