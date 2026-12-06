"""Tableau as a BI source: dashboards (workbooks) backed by extracts that refresh on a schedule.

A dashboard is only as fresh as its extract's last successful refresh, so a failed/old refresh is
why a dashboard shows stale numbers — usually downstream of a data-load problem. This module
normalizes Tableau extract-refresh status and lists dashboards from either the Tableau REST API
(server_url + site + token) or an inline list (demo/tests — real data, no live server).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

SUCCESS = "success"
FAILURE = "failure"
RUNNING = "running"
UNKNOWN = "unknown"

# Tableau background-job finishCode + status strings → normalized refresh status.
_CODES = {"0": SUCCESS, "1": FAILURE, "2": FAILURE, "-1": RUNNING}
_WORDS = {
    "SUCCESS": SUCCESS, "SUCCEEDED": SUCCESS, "COMPLETED": SUCCESS,
    "FAILED": FAILURE, "FAILURE": FAILURE, "ERROR": FAILURE, "CANCELLED": FAILURE, "CANCELED": FAILURE,
    "INPROGRESS": RUNNING, "IN_PROGRESS": RUNNING, "PENDING": RUNNING, "RUNNING": RUNNING,
}


def normalize_refresh_status(raw: object) -> str:
    if raw is None or raw == "":
        return UNKNOWN
    s = str(raw).strip().upper()
    return _CODES.get(s) or _WORDS.get(s) or UNKNOWN


def _iso(value) -> str | None:  # noqa: ANN001
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    return str(value)


@dataclass
class Dashboard:
    name: str
    workbook: str | None = None
    project: str | None = None
    status: str = UNKNOWN  # normalized last-refresh status
    last_refresh_at: str | None = None
    datasources: list[str] = None  # type: ignore[assignment]  # upstream Tableau data sources

    def __post_init__(self) -> None:
        if self.datasources is None:
            self.datasources = []

    def as_dict(self) -> dict:
        return {
            "name": self.name, "workbook": self.workbook, "project": self.project,
            "status": self.status, "last_refresh_at": self.last_refresh_at,
            "datasources": list(self.datasources),
        }


def _dash_from_dict(d: dict) -> Dashboard:
    raw = d.get("status") if d.get("status") is not None else d.get("finish_code")
    return Dashboard(
        name=str(d.get("name") or d.get("dashboard") or d.get("view") or ""),
        workbook=d.get("workbook"),
        project=d.get("project"),
        status=normalize_refresh_status(raw),
        last_refresh_at=_iso(d.get("last_refresh_at") or d.get("last_refresh") or d.get("updated_at")),
        datasources=[str(x) for x in (d.get("datasources") or d.get("sources") or [])],
    )


def list_dashboards(config: dict, secret: dict | None = None) -> list[Dashboard]:
    """Discover dashboards + their latest extract-refresh status. Inline `dashboards` win
    (demo/tests); else the Tableau REST API. Best-effort, tolerant of response shapes."""
    cfg = config or {}
    if cfg.get("dashboards"):
        return [_dash_from_dict(d) for d in cfg["dashboards"] if isinstance(d, dict)]
    base = cfg.get("server_url") or cfg.get("base_url")
    if not base:
        return []
    import requests

    token = (secret or {}).get("token") or (secret or {}).get("api_token") or cfg.get("token")
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Tableau-Auth"] = token
    resp = requests.get(base.rstrip("/"), headers=headers, timeout=float(cfg.get("timeout") or 10.0))
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict):
        for key in ("data", "dashboards", "views", "workbooks", "result"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        return []
    return [_dash_from_dict(d) for d in payload if isinstance(d, dict)]


def test_connection(config: dict, secret: dict | None = None) -> tuple[bool, str]:
    """Verify we can reach Tableau and report how many dashboards were discovered."""
    try:
        items = list_dashboards(config, secret)
    except Exception as exc:  # noqa: BLE001
        return False, f"Tableau unreachable: {exc}"
    return True, f"discovered {len(items)} dashboard(s)"


def stale_or_failed(dashboards: list[Dashboard]) -> list[Dashboard]:
    """Dashboards whose latest extract refresh failed (the ones worth surfacing first)."""
    return [d for d in dashboards if d.status == FAILURE]


def dashboards_for_table(dashboards: list[Dashboard], table_ref: str) -> list[Dashboard]:
    """Dashboards that consume `table_ref` (via one of their upstream data sources) — the blast
    radius of a data problem. Matches the full ref, the bare table name, or a suffix (db/schema
    qualifiers differ between Tableau and the warehouse)."""
    full = (table_ref or "").upper()
    name = full.split(".")[-1]
    if not name:
        return []
    out = []
    for d in dashboards:
        for ds in d.datasources:
            u = str(ds).upper()
            if u == full or u == name or u.endswith("." + name) or name in u.split("."):
                out.append(d)
                break
    return out
