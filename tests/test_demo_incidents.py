"""Deliberately-broken cases across load types, so the demo shows incidents + Autosys root-cause:
  - a STALE incremental table whose loading Autosys box is waiting on a FAILED upstream box,
  - an SCD2 table with overlapping versions (a 'gap' in the timeline).
End to end, real local SQLite, no mocks.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

API = "/api/v1"
DB, SCHEMA = "DW", "PUBLIC"
BASE = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)


def _ts(d):
    return (BASE - timedelta(days=d)).replace(microsecond=0).isoformat()


def _col(n, dt="NUMBER", nullable=True):
    return {"name": n, "data_type": dt, "nullable": nullable}


def _ref(t):
    return f"{DB}.{SCHEMA}.{t}"


def _stale_orders():
    # incremental table whose newest load is 5 days old → stale
    cols = [_col("ORDER_ID", "NUMBER", False), _col("AMOUNT"), _col("LOAD_TS", "TIMESTAMP", False)]
    rows = [{"ORDER_ID": i, "AMOUNT": i * 10, "LOAD_TS": _ts(5)} for i in range(1, 21)]
    return {"columns": cols, "rows": rows}


def _overlap_customers():
    # SCD2 where CUSTOMER_ID 1 has two OVERLAPPING version ranges (a timeline gap/overlap)
    cols = [_col("CUSTOMER_ID", "NUMBER", False), _col("SEGMENT", "VARCHAR"),
            _col("EFFECTIVE_FROM", "TIMESTAMP", False), _col("EFFECTIVE_TO", "TIMESTAMP", False)]
    rows = [
        {"CUSTOMER_ID": 1, "SEGMENT": "A", "EFFECTIVE_FROM": _ts(25), "EFFECTIVE_TO": _ts(10)},
        {"CUSTOMER_ID": 1, "SEGMENT": "B", "EFFECTIVE_FROM": _ts(15), "EFFECTIVE_TO": _ts(5)},  # overlaps A
    ]
    for cid in range(2, 11):  # the rest are clean
        rows += [
            {"CUSTOMER_ID": cid, "SEGMENT": "A", "EFFECTIVE_FROM": _ts(25), "EFFECTIVE_TO": _ts(10)},
            {"CUSTOMER_ID": cid, "SEGMENT": "B", "EFFECTIVE_FROM": _ts(10), "EFFECTIVE_TO": _ts(0)},
        ]
    return {"columns": cols, "rows": rows}


def _setup(client):
    coords = {"database": DB, "schema": SCHEMA, "tables": {
        "STALE_ORDERS": _stale_orders(), "OVERLAP_CUSTOMERS": _overlap_customers()}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "dw-problems", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]

    client.put(f"{API}/table-metadata", json={"source": "seed", "items": [
        {"table_ref": _ref("STALE_ORDERS"), "load_pattern": "append", "watermark_column": "LOAD_TS"},
        {"table_ref": _ref("OVERLAP_CUSTOMERS"), "load_pattern": "scd2",
         "effective_from_column": "EFFECTIVE_FROM", "effective_to_column": "EFFECTIVE_TO",
         "business_key": ["CUSTOMER_ID"]},
    ]})

    # Autosys source: STALE_ORDERS's box is waiting on RAW_INGEST, which FAILED (the root cause).
    js = client.post(f"{API}/integrations", json={
        "provider": "autosys", "name": "etl",
        "values": {"base_url": "https://x/ae", "api_token": "t",
                   "runs": [{"job": "LOAD_STALE_ORDERS", "status": "SU", "end": _ts(5)}],
                   "boxes": [{"name": "LOAD_STALE_ORDERS", "status": "RU", "depends_on": ["RAW_INGEST"]},
                             {"name": "RAW_INGEST", "status": "FA", "last_end": _ts(0)}]}}).json()["data"]

    # Monitor 1: the stale incremental table — freshness from Autosys + a row-count rule that fails.
    m_orders = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orders-raw", "layer": "raw",
        "scope": {"database": DB, "schema": SCHEMA, "tables": ["STALE_ORDERS"]}, "lookback_days": 30,
        "alert_policy": {"freshness": {"source": "autosys", "job_source_id": js["id"], "box": "LOAD_STALE_ORDERS",
                                       "warn_after_hours": 24, "severe_after_hours": 48}},
    }).json()["data"]["id"]
    client.post(f"{API}/monitors/{m_orders}/rules", json={
        "name": "orders volume floor", "type": "row_count", "table_ref": _ref("STALE_ORDERS"),
        "severity": "critical", "config": {"min_rows": 1000}})
    assert client.post(f"{API}/monitors/{m_orders}:run").status_code == 200

    # Monitor 2: the SCD2 table — a no-overlap rule that fails on the overlapping versions.
    m_cust = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "customers-curate", "layer": "curate",
        "scope": {"database": DB, "schema": SCHEMA, "tables": ["OVERLAP_CUSTOMERS"]}, "lookback_days": 30,
    }).json()["data"]["id"]
    client.post(f"{API}/monitors/{m_cust}/rules", json={
        "name": "no overlapping versions", "type": "scd2_no_overlap", "table_ref": _ref("OVERLAP_CUSTOMERS"),
        "severity": "critical", "config": {"key_columns": ["CUSTOMER_ID"],
                                            "effective_from_column": "EFFECTIVE_FROM",
                                            "effective_to_column": "EFFECTIVE_TO"}})
    assert client.post(f"{API}/monitors/{m_cust}:run").status_code == 200
    return m_orders, m_cust


def test_stale_table_shows_autosys_root_cause_and_incident(client):
    m_orders, _ = _setup(client)
    # freshness points at the real upstream failure
    data = client.get(f"{API}/monitors/{m_orders}/tables/{_ref('STALE_ORDERS')}/pillars").json()["data"]
    fresh = next(p for p in data["pillars"] if p["pillar"] == "freshness")
    assert fresh.get("root_cause", {}).get("box") == "RAW_INGEST", fresh
    # the failing volume floor opened an incident
    inc = client.get(f"{API}/monitors/{m_orders}/incidents?active_only=true").json()["data"]
    assert any(i["kind"] == "rule" for i in inc), inc


def test_scd2_overlap_opens_incident(client):
    _, m_cust = _setup(client)
    inc = client.get(f"{API}/monitors/{m_cust}/incidents?active_only=true").json()["data"]
    assert len(inc) >= 1, inc
    assert inc[0]["severity"] == "critical"
