"""Custom freshness: read a table's last-load time from a *separate* control/audit table via a
user-supplied, monitor-level SQL. Some ETL tools don't stamp a load timestamp on the table itself —
it lives in a control table keyed by table name. The monitor supplies one SQL; we substitute the
monitored object's name per table and read the begin/end timestamp the ETL-tool YAML named.

A trailing ``_VW`` (view) is trimmed so the lookup keys on the base table: a monitor pointed at
``CLAIMS_VW`` searches the control table for ``CLAIMS`` (the view name isn't a row there).

Pure functions only — no DB/connector here, so they're trivially testable.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime

_VW_SUFFIX = re.compile(r"_VW$", re.IGNORECASE)
_ANGLE_TOKEN = re.compile(r"<([A-Za-z_]+)>")
_BRACE_TOKEN = re.compile(r"\{([A-Za-z_]+)\}")
# The batch-ids placeholder — flexible so authors aren't tripped by case or a missing 's':
# <batch_ids>, <batch_id>, <BATCH_ID>, {batch_ids}, {batch_id} (optional surrounding spaces).
_BATCH_IDS_TOKEN = re.compile(r"[<{]\s*batch_ids?\s*[>}]", re.IGNORECASE)


def has_batch_token(sql: str | None) -> bool:
    """True when the SQL contains the batch-ids placeholder → it's a batch-control query."""
    return bool(_BATCH_IDS_TOKEN.search(sql or ""))


def base_table_name(object_name: str) -> str:
    """Trim a trailing ``_VW`` so a view ``CLAIMS_VW`` resolves to the base table ``CLAIMS``."""
    return _VW_SUFFIX.sub("", object_name or "")


def _esc(value: str) -> str:
    """Escape single quotes so a value substituted inside a quoted literal can't break out."""
    return (value or "").replace("'", "''")


def render_freshness_sql(
    sql: str, *, object_name: str, schema: str = "", database: str = ""
) -> str:
    """Substitute table-name tokens into the monitor's freshness SQL.

    Case-insensitive; both ``<token>`` and ``{token}`` forms work:
      - ``<table_name>`` / ``{table}`` / ``{table_name}`` → base table (``_VW`` trimmed) — the key
        the control table is expected to hold.
      - ``<object>`` / ``{object}`` → the exact monitored object name (keeps ``_VW``).
      - ``<schema>`` / ``<database>`` (and brace forms) → the qualifiers.
    Unknown tokens are left untouched.
    """
    base = base_table_name(object_name)
    subs = {
        "table_name": base,
        "table": base,
        "object": object_name or "",
        "view": object_name or "",
        "schema": schema or "",
        "database": database or "",
    }

    def repl(match: re.Match) -> str:
        key = match.group(1).lower()
        return _esc(subs[key]) if key in subs else match.group(0)

    return _BRACE_TOKEN.sub(repl, _ANGLE_TOKEN.sub(repl, sql or ""))


def pick_freshness_value(
    columns: list, row: list, begin_column: str | None = None, end_column: str | None = None
) -> tuple[object | None, object | None]:
    """From the result's first row, pick ``(last_load, begin)`` by the configured column names.

    ``end`` is the "last load" (load completion); ``begin`` is kept as context. Falls back
    end → begin → first column so a scalar-returning SQL still works.
    """
    if not row:
        return None, None
    idx = {str(c).lower(): i for i, c in enumerate(columns or [])}

    def val(colname: str | None) -> object | None:
        if not colname:
            return None
        i = idx.get(str(colname).lower())
        return row[i] if i is not None and i < len(row) else None

    end_v = val(end_column)
    begin_v = val(begin_column)
    last = end_v if end_v is not None else begin_v if begin_v is not None else (row[0] if row else None)
    return last, begin_v


# --------------------------------------------------------------------------------------------------
# Batch-control freshness: the load time lives in a control table keyed by BATCH ID (not table name).
# Everything tool-specific — the SQL, the column names, the success value, the sentinel ids — is
# declared in the ETL-tool YAML and passed in here, so this engine stays generic.
# --------------------------------------------------------------------------------------------------

def _sql_literal(value: object) -> str:
    """A safe SQL literal for a batch id — bare for ints, quoted+escaped otherwise."""
    if isinstance(value, bool):
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if re.fullmatch(r"-?\d+", text):
        return text
    return "'" + text.replace("'", "''") + "'"


def render_batch_ids(sql: str, batch_ids: list) -> str:
    """Substitute ``<batch_ids>`` / ``{batch_ids}`` with a comma-separated literal list for an IN(…)."""
    literals = ", ".join(_sql_literal(b) for b in batch_ids) if batch_ids else "NULL"
    return _BATCH_IDS_TOKEN.sub(lambda _m: literals, sql or "")


def parse_dt(value: object) -> datetime | None:
    """Parse a control-table timestamp (datetime passthrough, or an ISO-ish string)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("T", " "))
    except ValueError:
        return None


def completed_loads(
    rows: list, columns: list, *, batch_column: str, end_column: str,
    begin_column: str | None = None, status_column: str | None = None, success_value: object | None = None,
) -> list[dict]:
    """Reduce control-table rows to one completed load per batch id, sorted by end time ascending.

    Keeps only rows whose ``status_column`` equals ``success_value`` (when configured — this is how a
    failed/in-flight rerun is dropped); per batch id keeps the row with the newest end time. All of
    the column names + the success value come from the YAML, so nothing is hardcoded.
    Returns ``[{batch_id, end, end_ts, begin}]``.
    """
    idx = {str(c).lower(): i for i, c in enumerate(columns or [])}

    def col(row: list, name: str | None) -> object | None:
        if not name:
            return None
        i = idx.get(str(name).lower())
        return row[i] if i is not None and i < len(row) else None

    best: dict[object, dict] = {}
    for row in rows or []:
        if status_column and success_value is not None:
            st = col(row, status_column)
            if st is None or str(st).strip().upper() != str(success_value).strip().upper():
                continue  # not a completed load
        end_ts = parse_dt(col(row, end_column))
        if end_ts is None:
            continue
        bid = col(row, batch_column)
        prev = best.get(bid)
        if prev is None or end_ts > prev["end_ts"]:
            best[bid] = {"batch_id": bid, "end": col(row, end_column), "end_ts": end_ts, "begin": col(row, begin_column)}
    return sorted(best.values(), key=lambda d: d["end_ts"])


def infer_cadence_seconds(end_ts_list: list[datetime]) -> float | None:
    """Typical interval between successive completed loads (median gap) — the detected cadence.

    Median is robust to a missed run (a double-length gap) or a burst of same-day reruns, so a table
    that loads every ~6h reads as ~6h even with the occasional hiccup.
    """
    pts = sorted(t for t in end_ts_list if isinstance(t, datetime))
    gaps = [(pts[i] - pts[i - 1]).total_seconds() for i in range(1, len(pts))]
    gaps = [g for g in gaps if g > 0]
    return statistics.median(gaps) if gaps else None


def cadence_label(seconds: float | None) -> str | None:
    """Human cadence, e.g. 'every ~6h' / 'every ~2d' / 'every ~45m'."""
    if not seconds or seconds <= 0:
        return None
    hours = seconds / 3600
    if hours < 1.5:
        return f"every ~{round(seconds / 60)}m"
    if hours < 36:
        return f"every ~{round(hours)}h"
    return f"every ~{round(hours / 24)}d"
