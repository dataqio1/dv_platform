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


def latest_run(runs: list[JobRun]) -> JobRun | None:
    return max(runs, key=_sort_key) if runs else None


def latest_success(runs: list[JobRun]) -> JobRun | None:
    done = [r for r in runs if r.status == SUCCESS and (r.end or r.start)]
    return max(done, key=_sort_key) if done else None
