"""Batch-control freshness — end to end, real local SQLite, no mocks.

The data table carries INGEST_BATCH_ID (the incremental key); the load *times* live in a separate
BATCH_CONTROL table keyed by that id. The ETL-tool (convention) YAML declares the whole contract —
SQL, column names, success value 'C', sentinel -2 — so the engine is generic. The run reads the
table's batch ids, looks up the control table, keeps completed (STATUS='C') batches, and derives
last-load (newest end) + cadence (~6h) from history.
"""

from __future__ import annotations

API = "/api/v1"

CLAIMS_COLS = [
    {"name": "CLAIM_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "INGEST_BATCH_ID", "data_type": "NUMBER", "nullable": False},
]
CTL_COLS = [
    {"name": "INGEST_BATCH_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "BATCH_START_TS", "data_type": "TIMESTAMP", "nullable": False},
    {"name": "BATCH_END_TS", "data_type": "TIMESTAMP", "nullable": False},
    {"name": "STATUS", "data_type": "VARCHAR", "nullable": False},
]
FRESHNESS = {
    "source": "batch_control",
    "batch_id_column": "INGEST_BATCH_ID",
    "begin_column": "BATCH_START_TS",
    "end_column": "BATCH_END_TS",
    "status_column": "STATUS",
    "success_value": "C",
    "min_batch_id": 1,  # ignore any id below 1 (covers -2, -1, 0 in one line)
    "sql": (
        "SELECT INGEST_BATCH_ID, BATCH_START_TS, BATCH_END_TS, STATUS "
        "FROM BATCH_CONTROL WHERE INGEST_BATCH_ID IN (<batch_ids>)"
    ),
}


def _coords():
    return {
        "database": "DW", "schema": "GOLD",
        "tables": {
            "CLAIMS": {
                "columns": CLAIMS_COLS,
                "rows": [
                    {"CLAIM_ID": 1, "INGEST_BATCH_ID": 101},
                    {"CLAIM_ID": 2, "INGEST_BATCH_ID": 102},
                    {"CLAIM_ID": 3, "INGEST_BATCH_ID": 103},
                    {"CLAIM_ID": 4, "INGEST_BATCH_ID": -2},  # stale sentinel → must be ignored
                ],
            },
            "BATCH_CONTROL": {
                "columns": CTL_COLS,
                "rows": [
                    {"INGEST_BATCH_ID": 101, "BATCH_START_TS": "2026-12-04T00:00:00", "BATCH_END_TS": "2026-12-04T00:30:00", "STATUS": "C"},
                    {"INGEST_BATCH_ID": 102, "BATCH_START_TS": "2026-12-04T06:00:00", "BATCH_END_TS": "2026-12-04T06:20:00", "STATUS": "F"},   # failed
                    {"INGEST_BATCH_ID": 102, "BATCH_START_TS": "2026-12-04T06:30:00", "BATCH_END_TS": "2026-12-04T06:50:00", "STATUS": "C"},   # rerun ok
                    {"INGEST_BATCH_ID": 103, "BATCH_START_TS": "2026-12-04T12:00:00", "BATCH_END_TS": "2026-12-04T12:40:00", "STATUS": "C"},
                    {"INGEST_BATCH_ID": -2, "BATCH_START_TS": "2026-12-04T23:00:00", "BATCH_END_TS": "2026-12-04T23:59:00", "STATUS": "C"},   # sentinel row
                ],
            },
        },
    }


def test_batch_control_freshness_and_cadence(client):
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "bc", "auth_method": "none", "coordinates": _coords(),
    }).json()["data"]["id"]
    # The ETL tool (convention) declares the whole freshness contract in its YAML/body.
    conv = client.post(f"{API}/metadata-conventions", json={
        "name": "DEF", "roles": {"batch_id": "INGEST_BATCH_ID"}, "freshness": FRESHNESS,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "claims",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["CLAIMS"]},
        "metadata_convention_ids": [conv],
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    data = client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.CLAIMS/pillars").json()["data"]
    assert data["freshness_source_kind"] == "batch_control"
    assert data["freshness_column"] == "BATCH_END_TS"
    fresh = next(p for p in data["pillars"] if p["pillar"] == "freshness")
    assert fresh["configured"] is True, fresh
    # Last load = newest COMPLETED batch end (103 @ 12:40) — not the -2 sentinel (23:59) which the
    # table excludes, and not batch 102's failed attempt.
    assert (fresh.get("last_load_at") or "").startswith("2026-12-04T12:40")
    # Cadence detected from the completed-batch history (~6h) and shown.
    assert "loads every ~6h" in (fresh.get("detail") or ""), fresh
    # Freshness history is seeded from the real completed-load times — not a single point.
    hist = client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.CLAIMS/pillars/freshness/history").json()["data"]
    assert len(hist["points"]) >= 2, hist  # backfilled per-load staleness + the live point
    # Companion load-time series (for the "load time-of-day" chart) carries the completed-load times
    # plus troubleshooting fields (batch id + duration) for the hover tooltip.
    lt = hist["load_times"]
    assert lt and len(lt) >= 2, hist
    assert all("batch_id" in r for r in lt) and lt[-1]["batch_id"] in (103, "103")
    assert any(r.get("duration_seconds") for r in lt)  # begin/end present → duration computed


def test_batch_control_quality_backfilled_per_load_day(client):
    # 5 daily batches; a column's nulls climb each day -> per-load-day Quality history trends down,
    # instead of a single point. Keyed by batch id (the batch's load day), one grouped query.
    days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]
    o_cols = [
        {"name": "ORDER_ID", "data_type": "NUMBER", "nullable": False},
        {"name": "INGEST_BATCH_ID", "data_type": "NUMBER", "nullable": False},
        {"name": "AMOUNT", "data_type": "NUMBER", "nullable": True},
    ]
    orders, control, oid = [], [], 0
    for i, day in enumerate(days):
        bid = 2000 + i
        control.append({"INGEST_BATCH_ID": bid, "BATCH_START_TS": f"{day}T05:00:00",
                        "BATCH_END_TS": f"{day}T05:30:00", "STATUS": "C"})
        for j in range(4):
            oid += 1
            orders.append({"ORDER_ID": oid, "INGEST_BATCH_ID": bid, "AMOUNT": None if j < i else oid})

    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "bq", "auth_method": "none",
        "coordinates": {"database": "DW", "schema": "GOLD", "tables": {
            "ORD": {"columns": o_cols, "rows": orders},
            "BATCH_CONTROL": {"columns": CTL_COLS, "rows": control}}},
    }).json()["data"]["id"]
    conv = client.post(f"{API}/metadata-conventions", json={
        "name": "DEF", "roles": {"batch_id": "INGEST_BATCH_ID"}, "freshness": FRESHNESS,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "q", "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORD"]},
        "metadata_convention_ids": [conv],
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    q = client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.ORD/pillars/quality/history").json()["data"]
    assert len(q["points"]) >= 5, q  # one per load day (not a single point)
    # Nulls climb over the days -> quality declines (first day better than the last backfilled day).
    assert q["points"][0]["value"] > q["points"][4]["value"], q["points"]
