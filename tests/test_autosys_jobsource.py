"""Autosys as a per-team job source configured once in Integrations: discover boxes + runs, and
drive a monitor's freshness by referencing the source (no per-monitor URL/token). End-to-end
through the real API with an inline backend (no mocks, no live Autosys).
"""

from __future__ import annotations

from dvp.jobs import autosys

API = "/api/v1"

RUNS = [
    {"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-05T01:00:00", "end": "2026-12-05T01:30:00"},
    {"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-06T01:00:00", "end": "2026-12-06T01:25:00"},
    {"job": "LOAD_CUSTOMERS", "status": "FA", "start": "2026-12-06T02:00:00", "end": "2026-12-06T02:05:00"},
]


# ------------------------------- unit -------------------------------
def test_list_boxes_derived_from_runs():
    boxes = autosys.list_boxes({"runs": RUNS})
    by = {b.name: b for b in boxes}
    assert set(by) == {"LOAD_ORDERS", "LOAD_CUSTOMERS"}
    assert by["LOAD_ORDERS"].status == "success"
    assert by["LOAD_ORDERS"].last_end.startswith("2026-12-06T01:25")  # latest run per box
    assert by["LOAD_CUSTOMERS"].status == "failure"


def test_root_cause_walks_to_nearest_failed_upstream():
    boxes = autosys.list_boxes({"boxes": [
        {"name": "LOAD_ORDERS", "status": "RU", "depends_on": ["STAGE_ORDERS"]},
        {"name": "STAGE_ORDERS", "status": "SU", "depends_on": ["RAW_LOAD"]},  # fine
        {"name": "RAW_LOAD", "status": "FA", "depends_on": []},                # the real cause
    ]})
    rc = autosys.root_cause(boxes, ["LOAD_ORDERS"])
    assert rc is not None and rc.name == "RAW_LOAD"
    # nothing upstream failed → None
    ok = autosys.list_boxes({"boxes": [
        {"name": "A", "status": "SU", "depends_on": ["B"]},
        {"name": "B", "status": "SU", "depends_on": []},
    ]})
    assert autosys.root_cause(ok, ["A"]) is None


def test_suggest_box_matches_table_name():
    names = ["LOAD_ORDERS", "LOAD_CUSTOMERS", "RAW_STG"]
    assert autosys.suggest_box(names, "DW.GOLD.ORDERS") == "LOAD_ORDERS"
    assert autosys.suggest_box(names, "DW.GOLD.CUSTOMERS") == "LOAD_CUSTOMERS"
    assert autosys.suggest_box(names, "DW.GOLD.NOWHERE") is None


# ------------------------------- job source in Integrations setup -------------------------------
def _job_source(client, name="prod-autosys", runs=RUNS):
    return client.post(f"{API}/integrations", json={
        "provider": "autosys", "name": name,
        "values": {"base_url": "https://autosys.example/ae", "api_token": "sekret", "runs": runs},
    }).json()["data"]


def test_autosys_is_a_job_source_integration_not_a_channel(client):
    js = _job_source(client)
    assert js["category"] == "job_source"
    assert js["has_secret"] is True
    assert "api_token" not in js["config"]            # token went to the SecretStore
    assert js["config"].get("base_url")                # non-secret config echoed
    # filtered views: job sources are separate from notification channels
    assert any(i["id"] == js["id"] for i in client.get(f"{API}/integrations?category=job_source").json()["data"])
    assert all(i["id"] != js["id"] for i in client.get(f"{API}/integrations?category=channel").json()["data"])


def test_job_source_test_button_reports_discovered_boxes(client):
    js = _job_source(client)
    res = client.post(f"{API}/integrations/{js['id']}:test").json()["data"]
    assert res["ok"] is True
    assert "box" in res["detail"].lower()  # "discovered 2 box(es)"


def test_discover_boxes_and_automatch(client):
    js = _job_source(client)
    out = client.get(f"{API}/integrations/{js['id']}/boxes?table_ref=DW.GOLD.ORDERS").json()["data"]
    assert {b["name"] for b in out["boxes"]} == {"LOAD_ORDERS", "LOAD_CUSTOMERS"}
    assert out["suggested"] == "LOAD_ORDERS"           # auto-matched to the table


# ------------------------------- freshness references the job source -------------------------------
def test_monitor_freshness_references_job_source(client):
    js = _job_source(client)
    coords = {"database": "DW", "schema": "GOLD", "tables": {"ORDERS": {
        "columns": [{"name": "ID", "data_type": "NUMBER", "nullable": False}], "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "orders-src", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orders",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORDERS"]},
        # no URL/token here — just a reference to the team's Autosys source + the box
        "alert_policy": {"freshness": {"source": "autosys", "job_source_id": js["id"], "job": "LOAD_ORDERS"}},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    data = client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.ORDERS/pillars").json()["data"]
    assert data["freshness_source_kind"] == "autosys"
    fresh = next(p for p in data["pillars"] if p["pillar"] == "freshness")
    assert (fresh.get("last_load_at") or "").startswith("2026-12-06T01:25"), fresh
