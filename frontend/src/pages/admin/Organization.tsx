import { useEffect, useState } from "react";
import { api } from "../../api";
import { usePrefs } from "../../prefs";
import { Button, Card, Field, Spinner, TextInput } from "../../components/ui";

type SettingsKey = "organization" | "auth" | "governance";
type FieldSpec = { key: string; label: string; input: "text" | "number" | "bool"; hint?: string };
// `scope: "org"` = enterprise-wide policy (super admin, /org/*); default is per-team (/settings/*).
type Section = { key: SettingsKey; title: string; blurb: string; fields: FieldSpec[]; scope?: "org" };

// The backend stores each section as a free-form JSON blob; the UI owns the shape. These are
// the fields the Organization-settings screen edits. Unknown keys already stored are
// preserved on save (we merge, not replace).
const SECTIONS: Section[] = [
  {
    key: "organization",
    title: "Organization identity",
    blurb: "How this workspace presents itself.",
    fields: [
      { key: "name", label: "Organization name", input: "text" },
      { key: "timezone", label: "Default timezone", input: "text", hint: "e.g. UTC, America/New_York" },
      { key: "support_email", label: "Support email", input: "text" },
    ],
  },
  {
    key: "auth",
    scope: "org",
    title: "User authentication (enterprise-wide)",
    blurb: "Set once by the organization admin; applies to every team's sign-in.",
    fields: [
      { key: "mode", label: "Sign-in mode", input: "text", hint: "sso | password | ldap" },
      { key: "sso_required", label: "Require SSO", input: "bool" },
      { key: "mfa_required", label: "Require MFA", input: "bool" },
      { key: "session_ttl_minutes", label: "Session timeout (minutes)", input: "number" },
      { key: "sso_provider", label: "SSO provider", input: "text", hint: "azure | okta | google | oidc" },
      { key: "sso_tenant_id", label: "Tenant ID", input: "text" },
      { key: "sso_client_id", label: "Client ID", input: "text" },
      { key: "sso_redirect_url", label: "Redirect URL", input: "text" },
    ],
  },
  {
    key: "governance",
    title: "Governance policies",
    blurb: "Alert-silence limits and data retention.",
    fields: [
      { key: "max_silence_hours", label: "Max alert-silence (hours)", input: "number" },
      { key: "silence_requires_ticket", label: "Require a ticket to silence", input: "bool" },
      { key: "audit_retention_days", label: "Audit retention (days)", input: "number" },
      { key: "deleted_retention_days", label: "Soft-deleted retention (days)", input: "number" },
    ],
  },
];

function SettingsSection({ spec }: { spec: Section }) {
  const { can } = usePrefs();
  const [value, setValue] = useState<Record<string, unknown> | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const isOrg = spec.scope === "org";
  // Enterprise-wide policy is read-only unless you're the org (super) admin.
  const canEdit = !isOrg || can("manage_org");

  useEffect(() => {
    const load = isOrg ? api.orgPolicy(spec.key as "auth") : api.orgSettings(spec.key);
    load.then((r) => setValue(r.data.value ?? {})).catch((e) => setErr((e as Error).message));
  }, [spec.key, isOrg]);

  const set = (k: string, v: unknown) => {
    setSaved(false);
    setValue((prev) => ({ ...(prev ?? {}), [k]: v }));
  };

  const save = async () => {
    if (!value) return;
    setBusy(true);
    setErr(null);
    try {
      const r = isOrg ? await api.setOrgPolicy(spec.key as "auth", value) : await api.setOrgSettings(spec.key, value);
      setValue(r.data.value ?? {});
      setSaved(true);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className="p-5">
      <div className="mb-3">
        <h3 className="flex items-center gap-2 text-sm font-semibold text-navy">
          {spec.title}
          {isOrg && (
            <span className="rounded-full bg-violet-50 px-2 py-0.5 text-[10px] font-medium text-violet-700 ring-1 ring-violet-200">
              Enterprise-wide · super admin
            </span>
          )}
        </h3>
        <p className="text-xs text-slate-500">{spec.blurb}</p>
      </div>
      {value === null ? (
        <Spinner />
      ) : (
        <div className="space-y-3">
          {spec.fields.map((f) => {
            const current = value[f.key];
            if (f.input === "bool") {
              return (
                <label key={f.key} className="flex items-center gap-2 text-sm text-slate-700">
                  <input
                    type="checkbox"
                    checked={Boolean(current)}
                    disabled={!canEdit}
                    onChange={(e) => set(f.key, e.target.checked)}
                    className="h-4 w-4 rounded border-slate-300 text-teal focus:ring-teal/30 disabled:opacity-50"
                  />
                  {f.label}
                </label>
              );
            }
            return (
              <Field key={f.key} label={f.label} hint={f.hint}>
                <TextInput
                  type={f.input === "number" ? "number" : "text"}
                  disabled={!canEdit}
                  value={current === undefined || current === null ? "" : String(current)}
                  onChange={(e) =>
                    set(f.key, f.input === "number" ? (e.target.value === "" ? null : Number(e.target.value)) : e.target.value)
                  }
                />
              </Field>
            );
          })}
          <div className="flex items-center gap-3 pt-1">
            {canEdit && (
              <Button onClick={save} disabled={busy}>
                Save
              </Button>
            )}
            {!canEdit && (
              <span className="text-xs text-slate-400">Only the organization admin can change this.</span>
            )}
            {saved && <span className="text-xs text-emerald-600">Saved.</span>}
            {err && <span className="text-xs text-rose-600">{err}</span>}
          </div>
        </div>
      )}
    </Card>
  );
}

export default function Organization() {
  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-bold text-navy">Organization settings</h2>
        <p className="text-sm text-slate-500">Identity, authentication, and governance policies.</p>
      </div>
      {SECTIONS.map((s) => (
        <SettingsSection key={s.key} spec={s} />
      ))}
    </div>
  );
}
