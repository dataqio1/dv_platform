// App-wide timezone for formatting timestamps. Set from each user's saved preference
// (prefs.timezone) by the PrefsProvider, so every tz-aware formatter reflects the user's choice.

let TZ = "UTC";

export function setAppTz(tz: string | undefined | null): void {
  if (tz) TZ = tz;
}
export function appTz(): string {
  return TZ;
}

export const browserTz = (() => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
})();

/** Format an ISO timestamp as date + time in the user's timezone. */
export function fmtDateTime(iso: string | null | undefined, opts?: Intl.DateTimeFormatOptions): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, {
    timeZone: TZ,
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    ...opts,
  });
}

/** Date only, in the user's timezone. */
export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  return d.toLocaleDateString(undefined, { timeZone: TZ, year: "numeric", month: "short", day: "numeric" });
}

/** Hour-of-day (e.g. 5.25 for 05:15) of a Date, in the user's timezone — for the load-time chart. */
export function hourOfDayInTz(d: Date): number {
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false,
    }).formatToParts(d);
    const h = Number(parts.find((p) => p.type === "hour")?.value ?? "0") % 24;
    const m = Number(parts.find((p) => p.type === "minute")?.value ?? "0");
    return h + m / 60;
  } catch {
    return d.getUTCHours() + d.getUTCMinutes() / 60;
  }
}

/** Convert a UTC wall-clock "HH:MM" to the user's timezone "HH:MM" (today's date sets the offset). */
export function utcHhmmToTz(hhmm: string | null | undefined): string {
  const m = /^(\d{1,2}):(\d{2})$/.exec(hhmm ?? "");
  if (!m) return hhmm ?? "";
  const now = new Date();
  const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), Number(m[1]), Number(m[2])));
  try {
    return new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false }).format(d);
  } catch {
    return hhmm ?? "";
  }
}

/** Short timezone label for the current tz, e.g. "PST", "GMT+5:30", "UTC". */
export function tzLabel(tz: string = TZ): string {
  try {
    const parts = new Intl.DateTimeFormat(undefined, { timeZone: tz, timeZoneName: "short" }).formatToParts(new Date());
    return parts.find((p) => p.type === "timeZoneName")?.value || tz;
  } catch {
    return tz;
  }
}

/** All IANA timezones the runtime knows, with a small curated fallback. */
export function allTimezones(): string[] {
  const sv = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf;
  if (typeof sv === "function") {
    try {
      return sv("timeZone");
    } catch {
      /* fall through */
    }
  }
  return [
    "UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Sao_Paulo", "Europe/London", "Europe/Paris", "Europe/Berlin", "Europe/Moscow",
    "Asia/Kolkata", "Asia/Dubai", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney",
  ];
}
