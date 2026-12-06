import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api, getActiveGroupId, setActiveGroupId } from "./api";
import type { TeamInfo } from "./types";
import { browserTz, setAppTz } from "./tz";

/**
 * Per-user UI preferences, persisted server-side (follows the user across devices).
 * The store is a single JSON blob; add a key here and it's saved automatically.
 * Known keys: lastSection, lastProjectId.
 */
type Prefs = Record<string, unknown>;

export type RecentItem = { kind: string; id: string; name: string; path: string };
const MAX_RECENTS = 8;

const PrefsContext = createContext<{
  prefs: Prefs;
  loaded: boolean;
  setPref: (key: string, value: unknown) => void;
  permissions: string[];
  can: (permission: string) => boolean;
  role: string;
  groupId: string;
  meLoaded: boolean;
  timezone: string;
  recents: RecentItem[];
  recordRecent: (item: RecentItem) => void;
  teams: TeamInfo[];
  activeGroupId: string;
  switchTeam: (groupId: string) => void;
}>({
  prefs: {}, loaded: false, setPref: () => {}, permissions: [], can: () => false,
  role: "", groupId: "", meLoaded: false, timezone: "UTC",
  recents: [], recordRecent: () => {},
  teams: [], activeGroupId: "", switchTeam: () => {},
});

export function PrefsProvider({ children }: { children: ReactNode }) {
  const [prefs, setPrefs] = useState<Prefs>({});
  const [loaded, setLoaded] = useState(false);
  const [permissions, setPermissions] = useState<string[]>([]);
  const [role, setRole] = useState("");
  const [groupId, setGroupId] = useState("");
  const [meLoaded, setMeLoaded] = useState(false);
  const [teams, setTeams] = useState<TeamInfo[]>([]);
  const [activeGroupId, setActiveGroup] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      // 1) Resolve the teams (tenants) the user may act within. This call needs no X-Group-Id,
      //    so it works even for a multi-team user who hasn't chosen one yet. Pick the stored team
      //    if still valid, else the first — and persist it BEFORE any tenant-scoped call, so /me
      //    and preferences resolve inside the right tenant (no "multiple tenants" 401).
      let ts: TeamInfo[] = [];
      try { ts = (await api.myGroups()).data || []; } catch { ts = []; }
      if (cancelled) return;
      const stored = getActiveGroupId();
      const active = ts.find((t) => t.group_id === stored)?.group_id || ts[0]?.group_id || "";
      if (active) setActiveGroupId(active);
      setTeams(ts);
      setActiveGroup(active);

      // 2) Now load preferences + capabilities within the active tenant.
      api.getPreferences()
        .then((r) => { if (!cancelled) setPrefs(r.data || {}); })
        .catch(() => undefined)
        .finally(() => { if (!cancelled) setLoaded(true); });
      api.me()
        .then((r) => {
          if (cancelled) return;
          setPermissions(r.data.permissions || []);
          setRole(r.data.role || "");
          setGroupId(r.data.group_id || "");
        })
        .catch(() => { if (!cancelled) setPermissions([]); })
        .finally(() => { if (!cancelled) setMeLoaded(true); });
    })();
    return () => { cancelled = true; };
  }, []);

  // Switching tenants reloads the app: every page holds its own per-tenant data, so a clean
  // reload is the simplest way to guarantee nothing from the previous team lingers.
  const switchTeam = (gid: string) => {
    if (gid === activeGroupId) return;
    setActiveGroupId(gid);
    window.location.reload();
  };

  // Optimistic local update + fire-and-forget persistence (never block the UI on it).
  const setPref = (key: string, value: unknown) => {
    setPrefs((prev) => {
      if (prev[key] === value) return prev;
      api.savePreferences({ [key]: value }).catch(() => undefined);
      return { ...prev, [key]: value };
    });
  };

  const can = (permission: string) => permissions.includes(permission);

  // The user's timezone preference (falls back to the browser's) drives every tz-aware
  // formatter app-wide via the shared tz module. Set it synchronously during render so
  // children (which render after this provider) format with the correct tz on the SAME
  // render that changes it — not one render late. The effect is a belt-and-suspenders sync.
  const timezone = (prefs.timezone as string) || browserTz;
  setAppTz(timezone);
  useEffect(() => {
    setAppTz(timezone);
  }, [timezone]);

  const recents = (prefs.recents as RecentItem[] | undefined) ?? [];
  // Push an item to the front of the recently-viewed list (deduped by path, capped).
  const recordRecent = (item: RecentItem) => {
    setPrefs((prev) => {
      const prior = (prev.recents as RecentItem[] | undefined) ?? [];
      if (prior[0]?.path === item.path && prior[0]?.name === item.name) return prev; // no-op
      const next = [item, ...prior.filter((r) => r.path !== item.path)].slice(0, MAX_RECENTS);
      api.savePreferences({ recents: next }).catch(() => undefined);
      return { ...prev, recents: next };
    });
  };

  return (
    <PrefsContext.Provider
      value={{ prefs, loaded, setPref, permissions, can, role, groupId, meLoaded, timezone, recents, recordRecent, teams, activeGroupId, switchTeam }}
    >
      {children}
    </PrefsContext.Provider>
  );
}

export const usePrefs = () => useContext(PrefsContext);
