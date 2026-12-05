// Brand-colored icons for connection source types. Separate from the monochrome `Icon` set in
// vex.tsx because these carry their own brand colors (Snowflake blue, Oracle red, AWS orange).
// Keyed purely on `source_type` — the per-connection data — so every team's own connections render
// the right mark regardless of who configured them.

type Meta = { label: string; glyph: JSX.Element };

const SLATE = "#64748b";

// 6-spoke snowflake in Snowflake blue.
const snowflake = (
  <g stroke="#29b5e8" strokeWidth={1.6} strokeLinecap="round">
    <line x1="12" y1="3" x2="12" y2="21" />
    <line x1="4.2" y1="7.5" x2="19.8" y2="16.5" />
    <line x1="19.8" y1="7.5" x2="4.2" y2="16.5" />
    <line x1="12" y1="3" x2="10.3" y2="4.8" /><line x1="12" y1="3" x2="13.7" y2="4.8" />
    <line x1="12" y1="21" x2="10.3" y2="19.2" /><line x1="12" y1="21" x2="13.7" y2="19.2" />
    <line x1="19.8" y1="7.5" x2="17.6" y2="6.9" /><line x1="19.8" y1="7.5" x2="19.2" y2="9.6" />
    <line x1="4.2" y1="16.5" x2="6.4" y2="17.1" /><line x1="4.2" y1="16.5" x2="4.8" y2="14.4" />
    <line x1="4.2" y1="7.5" x2="6.4" y2="6.9" /><line x1="4.2" y1="7.5" x2="4.8" y2="9.6" />
    <line x1="19.8" y1="16.5" x2="17.6" y2="17.1" /><line x1="19.8" y1="16.5" x2="19.2" y2="14.4" />
  </g>
);

// Oracle's red "O" wordmark, rendered as a bold red ring.
const oracle = <ellipse cx="12" cy="12" rx="9" ry="5.2" fill="none" stroke="#c74634" strokeWidth={2.4} />;

// Database cylinder (local / sqlite / generic SQL sources).
const cylinder = (color: string) => (
  <g fill="none" stroke={color} strokeWidth={1.7} strokeLinecap="round" strokeLinejoin="round">
    <ellipse cx="12" cy="6" rx="7" ry="2.6" />
    <path d="M5 6v12c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6V6" />
    <path d="M5 12c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6" />
  </g>
);

// Document (local file).
const document = (
  <g fill="none" stroke={SLATE} strokeWidth={1.7} strokeLinecap="round" strokeLinejoin="round">
    <path d="M7 3h7l5 5v13H7z" /><path d="M14 3v5h5" />
  </g>
);

// Cloud (S3 / object store) in AWS orange.
const cloud = (
  <path d="M7 18a4 4 0 1 1 1-7.9A5 5 0 0 1 18 11a3.5 3.5 0 0 1-1 6.9H7Z"
    fill="none" stroke="#ff9900" strokeWidth={1.7} strokeLinecap="round" strokeLinejoin="round" />
);

const META: Record<string, Meta> = {
  snowflake: { label: "Snowflake", glyph: snowflake },
  oracle: { label: "Oracle", glyph: oracle },
  s3: { label: "Amazon S3", glyph: cloud },
  file: { label: "File", glyph: document },
  local: { label: "Local", glyph: cylinder(SLATE) },
  local_sql: { label: "Local SQL", glyph: cylinder(SLATE) },
  sqlite: { label: "SQLite", glyph: cylinder(SLATE) },
  inline: { label: "Inline", glyph: cylinder(SLATE) },
};

const FALLBACK: Meta = { label: "Database", glyph: cylinder(SLATE) };

export function sourceMeta(type?: string | null): Meta {
  return (type && META[type.toLowerCase()]) || { ...FALLBACK, label: type || FALLBACK.label };
}

/** Brand icon for a connection's source type. */
export function SourceIcon({ type, className = "h-4 w-4", title }: { type?: string | null; className?: string; title?: string }) {
  const meta = sourceMeta(type);
  return (
    <svg viewBox="0 0 24 24" className={className} role="img" aria-label={meta.label}>
      {title !== undefined ? <title>{title || meta.label}</title> : <title>{meta.label}</title>}
      {meta.glyph}
    </svg>
  );
}

/** Pretty, human label for a source type ("snowflake" → "Snowflake"). */
export function sourceLabel(type?: string | null): string {
  return sourceMeta(type).label;
}
