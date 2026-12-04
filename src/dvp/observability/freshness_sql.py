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

_VW_SUFFIX = re.compile(r"_VW$", re.IGNORECASE)
_ANGLE_TOKEN = re.compile(r"<([A-Za-z_]+)>")
_BRACE_TOKEN = re.compile(r"\{([A-Za-z_]+)\}")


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
