"""Autosys (CA / Broadcom Workload Automation) job status as an observability signal.

A table's freshness is often really a question about the ETL *job* that loads it: the data is
fresh as of when that job last completed successfully, and a failed latest run is usually *why* a
table is stale ("the upstream load FAILED"). This module normalizes Autosys job status and
resolves job runs from either:

  - the AE REST API  (``base_url`` + ``token``), or
  - an inline list   (``runs`` in config) — real data for demo/tests, no live server needed.

It is deliberately source-agnostic: callers pass a config dict and get back normalized `JobRun`s;
the freshness runner turns those into a last-load timestamp + troubleshooting evidence.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from datetime import UTC, datetime

from dvp.core.logging import get_logger

log = get_logger("dvp.jobs.autosys")

SUCCESS = "success"
FAILURE = "failure"
RUNNING = "running"
ON_HOLD = "on_hold"
INACTIVE = "inactive"
UNKNOWN = "unknown"

# Autosys status codes → normalized status. TE (terminated) counts as a failure for freshness.
_CODES = {
    "SU": SUCCESS,
    "FA": FAILURE,
    "TE": FAILURE,
    "RU": RUNNING,
    "ST": RUNNING,
    "AC": RUNNING,
    "QU": RUNNING,
    "RE": RUNNING,
    "OH": ON_HOLD,
    "OI": ON_HOLD,
    "IN": INACTIVE,
}
# Full words (and a few synonyms) so callers can send either "SU" or "SUCCESS".
_WORDS = {
    "SUCCESS": SUCCESS,
    "SUCCEEDED": SUCCESS,
    "FAILURE": FAILURE,
    "FAILED": FAILURE,
    "TERMINATED": FAILURE,
    "RUNNING": RUNNING,
    "STARTING": RUNNING,
    "QUEUED": RUNNING,
    "ON_HOLD": ON_HOLD,
    "ONHOLD": ON_HOLD,
    "ON_ICE": ON_HOLD,
    "INACTIVE": INACTIVE,
}


def normalize_status(raw: str | None) -> str:
    """Map an Autosys status (code or word) to success | failure | running | on_hold | inactive."""
    if raw is None:
        return UNKNOWN
    s = str(raw).strip().upper()
    if not s:
        return UNKNOWN
    return _CODES.get(s) or _WORDS.get(s) or UNKNOWN


def _iso(value) -> str | None:  # noqa: ANN001
    """Best-effort → ISO-8601 string (accepts datetime, epoch seconds, or an existing string)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat()
    return str(value)


def _sort_key(run: JobRun) -> str:
    # Order by end (fall back to start) — ISO strings sort chronologically.
    return run.end or run.start or ""


@dataclass
class JobRun:
    job_name: str
    status: str  # normalized (see constants above)
    raw_status: str | None = None
    start: str | None = None  # ISO
    end: str | None = None  # ISO
    exit_code: int | None = None

    def as_dict(self) -> dict:
        return {
            "job": self.job_name,
            "status": self.status,
            "raw_status": self.raw_status,
            "start": self.start,
            "end": self.end,
            "exit_code": self.exit_code,
        }


def _run_from_dict(d: dict) -> JobRun:
    raw = d.get("status") if d.get("status") is not None else d.get("raw_status")
    return JobRun(
        job_name=str(d.get("job") or d.get("job_name") or d.get("name") or ""),
        status=normalize_status(raw),
        raw_status=(str(raw) if raw is not None else None),
        start=_iso(d.get("start") or d.get("start_time") or d.get("begin")),
        end=_iso(d.get("end") or d.get("end_time") or d.get("last_end") or d.get("finish")),
        exit_code=d.get("exit_code"),
    )


def runs_from_inline(items) -> list[JobRun]:  # noqa: ANN001
    return [_run_from_dict(d) for d in (items or []) if isinstance(d, dict)]


def runs_from_rest(base_url: str, token: str | None, *, timeout: float = 10.0) -> list[JobRun]:
    """Pull job status from the Autosys AE REST API. Best-effort and tolerant of version-specific
    response shapes (a top-level list, or a dict under data/jobs/result). Raises on transport error
    so the caller can record a freshness gap rather than silently showing stale data."""
    import requests  # local import: only needed for the real REST path

    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(base_url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict):
        for key in ("data", "jobs", "result", "results"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        return []
    return [_run_from_dict(d) for d in payload if isinstance(d, dict)]


def job_runs(config: dict, secret: dict | None = None) -> list[JobRun]:
    """Resolve job runs from a freshness/job-source config. Inline `runs` win (demo/tests); else
    the AE REST API via `base_url` (+ token from config or the secret store)."""
    cfg = config or {}
    if cfg.get("runs"):
        return runs_from_inline(cfg["runs"])
    base_url = cfg.get("base_url")
    if base_url:
        token = (secret or {}).get("token") or cfg.get("token")
        return runs_from_rest(base_url, token, timeout=float(cfg.get("timeout") or 10.0))
    return []


def match_job(runs: list[JobRun], pattern: str) -> list[JobRun]:
    """Runs whose job name matches `pattern` (exact, or an fnmatch glob like LOAD_*)."""
    if not pattern:
        return list(runs)
    return [r for r in runs if r.job_name == pattern or fnmatch.fnmatch(r.job_name, pattern)]


def match_any(runs: list[JobRun], patterns: list[str]) -> list[JobRun]:
    """Union of runs matching any of `patterns` (a box and/or its task names), de-duplicated."""
    seen: set[int] = set()
    out: list[JobRun] = []
    for p in patterns:
        for r in match_job(runs, p):
            if id(r) not in seen:
                seen.add(id(r))
                out.append(r)
    return out


def latest_run(runs: list[JobRun]) -> JobRun | None:
    return max(runs, key=_sort_key) if runs else None


def latest_success(runs: list[JobRun]) -> JobRun | None:
    done = [r for r in runs if r.status == SUCCESS and (r.end or r.start)]
    return max(done, key=_sort_key) if done else None


# ------------------------------- discovery (boxes) -------------------------------
@dataclass
class Box:
    """An Autosys box (the ETL-pipeline unit) with its latest run and declared dependencies."""

    name: str
    status: str = UNKNOWN  # normalized status of the latest run
    last_start: str | None = None
    last_end: str | None = None
    depends_on: list[str] = None  # type: ignore[assignment]  # upstream box names (from `condition`)

    def __post_init__(self) -> None:
        if self.depends_on is None:
            self.depends_on = []

    def as_dict(self) -> dict:
        return {
            "name": self.name, "status": self.status,
            "last_start": self.last_start, "last_end": self.last_end,
            "depends_on": list(self.depends_on),
        }


def _box_from_dict(d: dict) -> Box:
    raw = d.get("status") if d.get("status") is not None else d.get("raw_status")
    return Box(
        name=str(d.get("name") or d.get("box") or d.get("job") or ""),
        status=normalize_status(raw),
        last_start=_iso(d.get("last_start") or d.get("start")),
        last_end=_iso(d.get("last_end") or d.get("end")),
        depends_on=[str(x) for x in (d.get("depends_on") or d.get("dependencies") or [])],
    )


def list_boxes(config: dict, secret: dict | None = None) -> list[Box]:
    """Discover the boxes a team's Autosys exposes. Inline `boxes` win (demo/tests); else the AE
    REST API. A box is job_type == BOX; dependencies come from its `condition`. Best-effort parsing
    tolerant of version-specific shapes."""
    cfg = config or {}
    if cfg.get("boxes"):
        return [_box_from_dict(b) for b in cfg["boxes"] if isinstance(b, dict)]
    if cfg.get("runs"):
        # Derive the box list from run history: latest run per box name.
        by_name: dict[str, Box] = {}
        for r in runs_from_inline(cfg["runs"]):
            cur = by_name.get(r.job_name)
            if cur is None or (r.end or r.start or "") > (cur.last_end or cur.last_start or ""):
                by_name[r.job_name] = Box(
                    name=r.job_name, status=r.status, last_start=r.start, last_end=r.end
                )
        return list(by_name.values())
    base_url = cfg.get("base_url")
    if not base_url:
        return []
    import requests

    token = (secret or {}).get("api_token") or (secret or {}).get("token") or cfg.get("api_token")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(base_url, headers=headers, timeout=float(cfg.get("timeout") or 10.0))
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict):
        for key in ("data", "jobs", "boxes", "result", "results"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        return []
    out = []
    for d in payload:
        if not isinstance(d, dict):
            continue
        # Only boxes (containers); skip child jobs if the API returns a job_type.
        jt = str(d.get("job_type") or d.get("type") or "BOX").upper()
        if jt not in ("BOX", "B", ""):
            continue
        out.append(_box_from_dict(d))
    return out


def root_cause(boxes: list[Box], start_names: list[str]) -> Box | None:
    """Walk the dependency DAG upstream from the watched boxes and return the NEAREST upstream box
    whose latest run FAILED — the thing to actually fix ("ORDERS is stale because RAW_LOAD failed").
    BFS by `depends_on`; the start boxes themselves are not candidates. None if nothing upstream
    failed (or no dependency info)."""
    from collections import deque

    by_name = {b.name: b for b in boxes}
    seen = set(start_names)
    q: deque[str] = deque()
    for n in start_names:
        b = by_name.get(n)
        for up in (b.depends_on if b else []):
            if up not in seen:
                seen.add(up)
                q.append(up)
    while q:
        b = by_name.get(q.popleft())
        if b is None:
            continue
        if b.status == FAILURE:
            return b
        for up in b.depends_on:
            if up not in seen:
                seen.add(up)
                q.append(up)
    return None


def box_graph(boxes: list[Box], root: str, *, depth: int = 2, max_nodes: int = 200) -> dict:
    """The dependency neighborhood around `root`: ancestors (what it waits on, via depends_on) and
    descendants (what waits on it), BFS'd up to `depth` hops each direction, deduped and cycle-safe,
    capped at `max_nodes`. Returns nodes (with relation + hop distance) and edges (upstream→down)."""
    from collections import deque

    by_name = {b.name: b for b in boxes}
    children: dict[str, list[str]] = {}
    for b in boxes:
        for up in b.depends_on:
            children.setdefault(up, []).append(b.name)

    included = {root}
    relation = {root: "root"}
    hops = {root: 0}

    def bfs(step) -> None:  # noqa: ANN001 - step(name) -> neighbor names in one direction
        q = deque([(root, 0)])
        while q:
            name, d = q.popleft()
            if d >= depth:
                continue
            for nb in step(name):
                if nb not in included and len(included) < max_nodes:
                    included.add(nb)
                    relation[nb] = "ancestor" if step is _up else "descendant"
                    hops[nb] = d + 1
                    q.append((nb, d + 1))

    def _up(name: str) -> list[str]:
        b = by_name.get(name)
        return b.depends_on if b else []

    def _down(name: str) -> list[str]:
        return children.get(name, [])

    if root in by_name:
        bfs(_up)
        bfs(_down)

    nodes = [
        {"name": n, "relation": relation[n], "depth": hops[n],
         "depends_on": (by_name[n].depends_on if n in by_name else [])}
        for n in included
    ]
    edges = [
        {"from": up, "to": n}
        for n in included for up in (by_name[n].depends_on if n in by_name else []) if up in included
    ]
    return {"root": root, "nodes": nodes, "edges": edges, "truncated": len(included) >= max_nodes}


def day_status(runs: list[JobRun], box: str, day: str) -> dict | None:
    """The box's LAST run on `day` (YYYY-MM-DD) — status + timing for the tree's per-day view."""
    same = [r for r in runs if r.job_name == box and (r.end or r.start or "")[:10] == day]
    if not same:
        return None
    last = max(same, key=_sort_key)
    return {
        "status": last.status, "raw_status": last.raw_status,
        "start": last.start, "end": last.end, "exit_code": last.exit_code,
        "duration_seconds": _duration(last.start, last.end),
    }


def box_history(runs: list[JobRun], box_names: list[str], since: str | None = None,
                until: str | None = None) -> dict:
    """Per-box daily series (the LAST run each day): status + completion time + duration — drives the
    failure heatmap and the completion-time-drift chart. Days are bounded by since/until (YYYY-MM-DD)."""
    names = set(box_names)
    per: dict[str, dict[str, dict]] = {n: {} for n in names}
    for r in runs:
        if r.job_name not in names:
            continue
        key = r.end or r.start or ""
        d = key[:10]
        if not d or (since and d < since) or (until and d > until):
            continue
        prev = per[r.job_name].get(d)
        if prev is None or key >= prev["_k"]:
            per[r.job_name][d] = {
                "day": d, "status": r.status, "end": r.end,
                "duration_seconds": _duration(r.start, r.end), "_k": key,
            }
    out = {}
    for n in names:
        out[n] = [{k: v for k, v in rec.items() if k != "_k"}
                  for rec in sorted(per[n].values(), key=lambda x: x["day"])]
    return out


def _duration(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    try:
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return (e - s).total_seconds()
    except (ValueError, TypeError):
        return None


def test_connection(config: dict, secret: dict | None = None) -> tuple[bool, str]:
    """Verify we can reach the Autosys source and report how many boxes were discovered."""
    try:
        boxes = list_boxes(config, secret)
    except Exception as exc:  # noqa: BLE001
        return False, f"Autosys unreachable: {exc}"
    return True, f"discovered {len(boxes)} box(es)"


def _normalize_name(s: str) -> str:
    """Collapse a box/table name to comparable tokens: lowercase alphanumerics, drop common
    prefixes/suffixes (load/box/job/_vw/schema qualifiers)."""
    import re

    s = (s or "").lower().split(".")[-1]  # strip schema/db qualifier
    s = re.sub(r"[^a-z0-9]+", " ", s)
    drop = {"load", "box", "job", "daily", "etl", "vw", "stg", "staging", "tbl", "table"}
    return " ".join(t for t in s.split() if t and t not in drop)


def suggest_box(box_names: list[str], table_ref: str) -> str | None:
    """Best box for a table by name similarity (e.g. LOAD_ORDERS → DW.GOLD.ORDERS). Returns the
    box name when there's a confident token-overlap match, else None (caller lets the user pick)."""
    target = set(_normalize_name(table_ref).split())
    if not target:
        return None
    best, best_score = None, 0.0
    for name in box_names:
        toks = set(_normalize_name(name).split())
        if not toks:
            continue
        overlap = len(target & toks)
        if not overlap:
            continue
        score = overlap / len(target | toks)  # Jaccard
        if score > best_score:
            best, best_score = name, score
    return best if best_score >= 0.5 else None
