import { useEffect, useState } from "react";
import { api } from "../../api";
import { fmtDate } from "../../tz";
import { Button, Card, Field, Spinner, TextInput } from "../../components/ui";

type Team = { id: string; name: string; description: string | null; created_at: string | null; members: number };

/** Super-admin (org admin) team management: create and rename the teams in the organization.
 *  Each team is an isolated tenant; its own admin then manages members, connections, and channels. */
export default function Teams() {
  const [teams, setTeams] = useState<Team[] | null>(null);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [editId, setEditId] = useState<string | null>(null);
  const [editName, setEditName] = useState("");

  const load = () => api.listTeams().then((r) => setTeams(r.data)).catch((e) => setErr((e as Error).message));
  useEffect(() => { load(); }, []);

  const create = async () => {
    if (!name.trim()) return;
    setBusy(true); setErr(null);
    try { await api.createTeam(name.trim()); setName(""); load(); }
    catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); }
  };

  const saveRename = async (id: string) => {
    if (!editName.trim()) return;
    try { await api.renameTeam(id, editName.trim()); setEditId(null); load(); }
    catch (e) { setErr((e as Error).message); }
  };

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-navy">Teams</h2>
        <p className="text-sm text-slate-500">
          Create and name the teams in your organization. Each team is an isolated workspace; its own
          admin manages its members, connections, and channels.
        </p>
      </div>

      <Card className="p-4">
        <div className="flex items-end gap-3">
          <div className="flex-1">
            <Field label="New team name">
              <TextInput value={name} onChange={(e) => setName(e.target.value)} placeholder="Finance-DW"
                onKeyDown={(e) => { if (e.key === "Enter") create(); }} />
            </Field>
          </div>
          <Button onClick={create} disabled={busy || !name.trim()}>Create team</Button>
        </div>
        {err && <p className="mt-2 text-xs text-rose-600">{err}</p>}
      </Card>

      {teams === null ? (
        <Spinner />
      ) : (
        <Card>
          <table className="w-full text-sm">
            <thead className="border-b border-slate-200 text-left text-xs uppercase text-slate-400">
              <tr>
                <th className="px-5 py-3 font-medium">Team</th>
                <th className="px-5 py-3 font-medium">Members</th>
                <th className="px-5 py-3 font-medium">Created</th>
                <th className="px-5 py-3 font-medium"></th>
              </tr>
            </thead>
            <tbody>
              {teams.map((t) => (
                <tr key={t.id} className="border-b border-slate-100 last:border-0">
                  <td className="px-5 py-3 font-medium text-navy">
                    {editId === t.id ? (
                      <div className="flex items-center gap-2">
                        <TextInput value={editName} onChange={(e) => setEditName(e.target.value)}
                          onKeyDown={(e) => { if (e.key === "Enter") saveRename(t.id); }} />
                        <button onClick={() => saveRename(t.id)} className="text-xs font-medium text-teal-700 hover:underline">Save</button>
                        <button onClick={() => setEditId(null)} className="text-xs text-slate-400 hover:text-slate-600">Cancel</button>
                      </div>
                    ) : t.name}
                  </td>
                  <td className="px-5 py-3 text-slate-500">{t.members}</td>
                  <td className="px-5 py-3 text-slate-500">{t.created_at ? fmtDate(t.created_at) : "—"}</td>
                  <td className="px-5 py-3 text-right">
                    {editId !== t.id && (
                      <button onClick={() => { setEditId(t.id); setEditName(t.name); }}
                        className="text-xs font-medium text-teal-700 hover:underline">Rename</button>
                    )}
                  </td>
                </tr>
              ))}
              {teams.length === 0 && (
                <tr><td colSpan={4} className="px-5 py-6 text-center text-xs text-slate-400">No teams yet.</td></tr>
              )}
            </tbody>
          </table>
        </Card>
      )}
    </div>
  );
}
