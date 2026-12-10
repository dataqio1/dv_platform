"""Autosys job status as a freshness source — unit (status mapping + resolution) and end-to-end
through the real monitor run with an inline job backend (no mocks, no live Autosys server).

Story under test: a table is fresh as of when its load job last SUCCEEDED; a failed latest run
leaves freshness at the prior success (so it reads stale) and attaches upstream-job evidence that
explains the incident.
"""

from __future__ import annotations

from dvp.jobs import autosys

API = "/api/v1"


# ------------------------------- unit: status mapping -------------------------------
def test_normalize_status_codes_and_words():
    assert autosys.normalize_status("SU") == "success"
    assert autosys.normalize_status("FA") == "failure"
    assert autosys.normalize_status("TE") == "failure"   # terminated → failure
    assert autosys.normalize_status("RU") == "running"
    assert autosys.normalize_status("OH") == "on_hold"
    assert autosys.normalize_status("IN") == "inactive"
    assert autosys.normalize_status("SUCCESS") == "success"
    assert autosys.normalize_status("failed") == "failure"
    assert autosys.normalize_status("weird") == "unknown"
    assert autosys.normalize_status(None) == "unknown"


def test_latest_success_ignores_later_failure():
    runs = autosys.runs_from_inline([
        {"job": "LOAD_ORDERS", "status": "SU", "end": "2026-12-04T01:30:00"},
        {"job": "LOAD_ORDERS", "status": "SU", "end": "2026-12-05T01:30:00"},
        {"job": "LOAD_ORDERS", "status": "FA", "end": "2026-12-06T01:10:00"},  # newest, but failed
    ])
    assert autosys.latest_run(runs).status == "failure"
    succ = autosys.latest_success(runs)
    assert succ.status == "success" and succ.end.startswith("2026-12-05T01:30")


def test_match_job_glob():
    runs = autosys.runs_from_inline([
        {"job": "LOAD_ORDERS", "status": "SU", "end": "2026-12-05T01:00:00"},
        {"job": "LOAD_CUSTOMERS", "status": "SU", "end": "2026-12-05T02:00:00"},
    ])
    assert len(autosys.match_job(runs, "LOAD_*")) == 2
    assert len(autosys.match_job(runs, "LOAD_ORDERS")) == 1


# ------------------------------- end-to-end monitor run -------------------------------
COLS = [{"name": "ID", "data_type": "NUMBER", "nullable": False}]


def _monitor_with_runs(client, table, job, runs):
    coords = {"database": "DW", "schema": "GOLD", "tables": {table: {"columns": COLS, "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": f"c-{table}", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": table.lower(),
        "scope": {"database": "DW", "schema": "GOLD", "tables": [table]},
        "alert_policy": {"freshness": {"source": "autosys", "job": job, "runs": runs}},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    return mid


def _freshness(client, mid, ref):
    data = client.get(f"{API}/monitors/{mid}/tables/{ref}/pillars").json()["data"]
    pillar = next(p for p in data["pillars"] if p["pillar"] == "freshness")
    return data, pillar


def test_autosys_freshness_uses_last_successful_run(client):
    mid = _monitor_with_runs(client, "ORDERS", "LOAD_ORDERS", [
        {"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-05T01:00:00", "end": "2026-12-05T01:30:00"},
        {"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:25:00"},
    ])
    data, fresh = _freshness(client, mid, "DW.GOLD.ORDERS")
    assert data["freshness_source_kind"] == "autosys"
    assert fresh["configured"] is True, fresh
    assert (fresh.get("last_load_at") or "").startswith("2026-12-06T01:25")


def test_autosys_failed_latest_run_keeps_prior_success_and_explains(client):
    # Newest run FAILED → freshness stays at the last success (stale), and the upstream-job status
    # is surfaced so the incident explains itself instead of a mystery stale table.
    mid = _monitor_with_runs(client, "CLAIMS", "LOAD_CLAIMS", [
        {"job": "LOAD_CLAIMS", "status": "SU", "start": "2026-12-05T01:00:00", "end": "2026-12-05T01:30:00"},
        {"job": "LOAD_CLAIMS", "status": "FA", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:05:00"},
    ])
    _data, fresh = _freshness(client, mid, "DW.GOLD.CLAIMS")
    # last load is the SUCCESS, not the later failure
    assert (fresh.get("last_load_at") or "").startswith("2026-12-05T01:30")
    # the failed upstream job is surfaced on the freshness card so the incident explains itself
    assert fresh.get("upstream_job", {}).get("status") == "failure", fresh
    assert "load_claims" in (fresh.get("detail") or "").lower(), fresh


def test_autosys_box_and_tasks_watch_all(client):
    # Freshness watches the box AND named tasks; fresh as of the latest success among them, and a
    # failed task is surfaced even though the box itself succeeded later.
    runs = [
        {"job": "LOAD_ORDERS_BOX", "status": "SU", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:40:00"},
        {"job": "EXTRACT_ORDERS", "status": "SU", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:10:00"},
        {"job": "MERGE_ORDERS", "status": "FA", "start": "2026-12-06T01:15:00", "end": "2026-12-06T01:20:00"},
    ]
    coords = {"database": "DW", "schema": "GOLD", "tables": {"ORDERS": {"columns": COLS, "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "c-box", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orders",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORDERS"]},
        "alert_policy": {"freshness": {
            "source": "autosys", "box": "LOAD_ORDERS_BOX",
            "tasks": ["EXTRACT_ORDERS", "MERGE_ORDERS"], "runs": runs,
        }},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    data, fresh = _freshness(client, mid, "DW.GOLD.ORDERS")
    assert data["freshness_source_kind"] == "autosys"
    assert "LOAD_ORDERS_BOX" in (data.get("freshness_column") or "")
    # latest success among box+tasks is the box at 01:40
    assert (fresh.get("last_load_at") or "").startswith("2026-12-06T01:40")
    # the failed MERGE_ORDERS task is surfaced even though the box succeeded later
    assert fresh.get("upstream_job", {}).get("job") == "MERGE_ORDERS", fresh
    assert fresh["upstream_job"]["status"] == "failure"


def test_autosys_dependency_root_cause(client):
    # The dependency DAG lives on the job source (discovered from Autosys). ORDERS's box LOAD_ORDERS
    # last succeeded days ago (stale) and is waiting on RAW_LOAD, which FAILED. The freshness card
    # should point at the real root cause (upstream box RAW_LOAD).
    js = client.post(f"{API}/integrations", json={
        "provider": "autosys", "name": "prod-autosys",
        "values": {
            "base_url": "https://x/ae", "api_token": "t",
            "runs": [{"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-01T01:00:00", "end": "2026-12-01T01:30:00"}],
            "boxes": [
                {"name": "LOAD_ORDERS", "status": "RU", "depends_on": ["RAW_LOAD"]},
                {"name": "RAW_LOAD", "status": "FA", "last_end": "2026-12-06T02:00:00"},
            ],
        },
    }).json()["data"]
    coords = {"database": "DW", "schema": "GOLD", "tables": {"ORDERS": {"columns": COLS, "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "c-rc", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orders",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORDERS"]},
        "alert_policy": {"freshness": {"source": "autosys", "job_source_id": js["id"], "box": "LOAD_ORDERS"}},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    _data, fresh = _freshness(client, mid, "DW.GOLD.ORDERS")
    # stale (last load days ago) AND the root cause is the failed upstream box
    assert fresh["status"] in ("warning", "critical"), fresh
    assert fresh.get("root_cause", {}).get("box") == "RAW_LOAD", fresh
    assert "RAW_LOAD" in (fresh.get("detail") or ""), fresh


def test_autosys_failed_box_opens_incident_even_when_fresh(client):
    # The box's last SUCCESS is recent (table NOT stale), but its latest run FAILED — an incident
    # should still open naming the failed load job (so a failed load pages before the table goes
    # stale), routed through the normal incident path.
    from datetime import UTC, datetime, timedelta
    now = datetime.now(UTC)
    runs = [
        {"job": "LOAD_FRESH", "status": "SU", "end": (now - timedelta(minutes=30)).isoformat()},
        {"job": "LOAD_FRESH", "status": "FA", "end": now.isoformat()},
    ]
    coords = {"database": "DW", "schema": "GOLD", "tables": {"ORDERS": {"columns": COLS, "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "c-fb", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orders",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORDERS"]},
        "alert_policy": {"freshness": {"source": "autosys", "box": "LOAD_FRESH", "runs": runs}},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    _data, fresh = _freshness(client, mid, "DW.GOLD.ORDERS")
    assert fresh["status"] == "healthy"  # not stale — last success was 30 min ago
    inc = client.get(f"{API}/monitors/{mid}/incidents?active_only=true").json()["data"]
    fresh_inc = [i for i in inc if i["kind"] == "freshness"]
    assert fresh_inc, inc
    assert "LOAD_FRESH" in fresh_inc[0]["summary"] and "fail" in fresh_inc[0]["summary"].lower()


def test_autosys_no_successful_run_reports_gap(client):
    mid = _monitor_with_runs(client, "RAW", "LOAD_RAW", [
        {"job": "LOAD_RAW", "status": "FA", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:02:00"},
    ])
    _data, fresh = _freshness(client, mid, "DW.GOLD.RAW")
    assert fresh.get("last_load_at") in (None, "")
    assert "no successful run" in (fresh.get("headline") or "").lower(), fresh
