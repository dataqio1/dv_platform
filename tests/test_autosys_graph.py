"""Autosys job-graph backend: bidirectional dependency traversal, per-day box status, and daily
history series. Unit (pure fns) + end-to-end through the API with an inline backend (no mocks)."""

from __future__ import annotations

from dvp.jobs import autosys

API = "/api/v1"

# A chain RAW_LOAD → STAGE → LOAD_ORDERS → REPORT (each depends_on the previous).
BOXES = [
    {"name": "RAW_LOAD", "depends_on": []},
    {"name": "STAGE", "depends_on": ["RAW_LOAD"]},
    {"name": "LOAD_ORDERS", "depends_on": ["STAGE"]},
    {"name": "REPORT", "depends_on": ["LOAD_ORDERS"]},
]
RUNS = [
    # 2026-12-05
    {"job": "RAW_LOAD", "status": "SU", "start": "2026-12-05T01:00:00", "end": "2026-12-05T01:10:00"},
    {"job": "STAGE", "status": "SU", "start": "2026-12-05T01:12:00", "end": "2026-12-05T01:20:00"},
    {"job": "LOAD_ORDERS", "status": "FA", "start": "2026-12-05T01:22:00", "end": "2026-12-05T01:25:00"},
    # 2026-12-04 (history)
    {"job": "LOAD_ORDERS", "status": "SU", "start": "2026-12-04T01:00:00", "end": "2026-12-04T01:30:00"},
]


# ------------------------------- unit -------------------------------
def test_box_graph_both_directions_and_depth():
    boxes = autosys.list_boxes({"boxes": BOXES})
    g1 = autosys.box_graph(boxes, "LOAD_ORDERS", depth=1)
    rel = {n["name"]: n["relation"] for n in g1["nodes"]}
    assert rel == {"LOAD_ORDERS": "root", "STAGE": "ancestor", "REPORT": "descendant"}

    g2 = autosys.box_graph(boxes, "LOAD_ORDERS", depth=2)
    names = {n["name"] for n in g2["nodes"]}
    assert names == {"RAW_LOAD", "STAGE", "LOAD_ORDERS", "REPORT"}
    # edges flow upstream → downstream and only include present nodes
    assert {"from": "RAW_LOAD", "to": "STAGE"} in g2["edges"]
    assert {"from": "LOAD_ORDERS", "to": "REPORT"} in g2["edges"]


def test_day_status_picks_that_days_last_run():
    runs = autosys.runs_from_inline(RUNS)
    d = autosys.day_status(runs, "LOAD_ORDERS", "2026-12-05")
    assert d["status"] == "failure" and d["end"].startswith("2026-12-05T01:25")
    assert autosys.day_status(runs, "LOAD_ORDERS", "2026-12-04")["status"] == "success"
    assert autosys.day_status(runs, "LOAD_ORDERS", "2026-12-01") is None


def test_box_history_series_per_day():
    runs = autosys.runs_from_inline(RUNS)
    hist = autosys.box_history(runs, ["LOAD_ORDERS", "STAGE"])
    days = {r["day"]: r["status"] for r in hist["LOAD_ORDERS"]}
    assert days == {"2026-12-04": "success", "2026-12-05": "failure"}
    assert hist["LOAD_ORDERS"][-1]["duration_seconds"] == 180.0  # 01:22 → 01:25


# ------------------------------- API end-to-end -------------------------------
def _source(client):
    return client.post(f"{API}/integrations", json={
        "provider": "autosys", "name": "etl",
        "values": {"base_url": "https://x/ae", "api_token": "t", "boxes": BOXES, "runs": RUNS},
    }).json()["data"]["id"]


def test_graph_endpoint_returns_neighborhood_with_day_status(client):
    sid = _source(client)
    g = client.get(f"{API}/integrations/{sid}/autosys/graph?root=LOAD_ORDERS&day=2026-12-05&depth=2").json()["data"]
    by = {n["name"]: n for n in g["nodes"]}
    assert set(by) == {"RAW_LOAD", "STAGE", "LOAD_ORDERS", "REPORT"}
    assert by["LOAD_ORDERS"]["day"]["status"] == "failure"
    assert by["STAGE"]["day"]["status"] == "success"
    assert by["REPORT"]["day"] is None  # didn't run that day


def test_history_endpoint_returns_series(client):
    sid = _source(client)
    h = client.get(f"{API}/integrations/{sid}/autosys/history?root=LOAD_ORDERS&depth=2").json()["data"]
    series = {b["name"]: b["series"] for b in h["boxes"]}
    lo = {r["day"]: r["status"] for r in series["LOAD_ORDERS"]}
    assert lo == {"2026-12-04": "success", "2026-12-05": "failure"}
