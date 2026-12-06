#!/usr/bin/env python3
"""Seed deliberately-broken cases so the demo shows incidents + Autosys root-cause across load types:

  Monitor 'orders-raw'       → STALE_ORDERS (incremental, stale) whose Autosys box LOAD_STALE_ORDERS
                               is waiting on RAW_INGEST, which FAILED (root cause) + a failing
                               volume-floor rule → incident
  Monitor 'customers-curate' → OVERLAP_CUSTOMERS (SCD type-2) with overlapping versions → a
                               scd2_no_overlap rule fails → incident

Usage:  python scripts/seed_problems.py [BASE_URL]   (default http://127.0.0.1:8099/api/v1)
"""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import UTC, datetime, timedelta

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8099/api/v1"
DB, SCHEMA = "DW", "PUBLIC"
T0 = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)


def _req(method, path, body=None):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode() if body is not None else None,
        headers={"content-type": "application/json"}, method=method)
    with urllib.request.urlopen(req) as r:
        return json.load(r)


def ts(d):
    return (T0 - timedelta(days=d)).replace(microsecond=0).isoformat()


def col(n, dt="NUMBER", nullable=True):
    return {"name": n, "data_type": dt, "nullable": nullable}


def ref(t):
    return f"{DB}.{SCHEMA}.{t}"


def stale_orders():
    return {"columns": [col("ORDER_ID", "NUMBER", False), col("AMOUNT"), col("LOAD_TS", "TIMESTAMP", False)],
            "rows": [{"ORDER_ID": i, "AMOUNT": i * 10, "LOAD_TS": ts(5)} for i in range(1, 21)]}


def overlap_customers():
    rows = [{"CUSTOMER_ID": 1, "SEGMENT": "A", "EFFECTIVE_FROM": ts(25), "EFFECTIVE_TO": ts(10)},
            {"CUSTOMER_ID": 1, "SEGMENT": "B", "EFFECTIVE_FROM": ts(15), "EFFECTIVE_TO": ts(5)}]
    for cid in range(2, 11):
        rows += [{"CUSTOMER_ID": cid, "SEGMENT": "A", "EFFECTIVE_FROM": ts(25), "EFFECTIVE_TO": ts(10)},
                 {"CUSTOMER_ID": cid, "SEGMENT": "B", "EFFECTIVE_FROM": ts(10), "EFFECTIVE_TO": ts(0)}]
    return {"columns": [col("CUSTOMER_ID", "NUMBER", False), col("SEGMENT", "VARCHAR"),
                        col("EFFECTIVE_FROM", "TIMESTAMP", False), col("EFFECTIVE_TO", "TIMESTAMP", False)],
            "rows": rows}


def main():
    cid = _req("POST", "/connections", {"source_type": "local", "name": "dw-problems", "auth_method": "none",
               "coordinates": {"database": DB, "schema": SCHEMA, "tables": {
                   "STALE_ORDERS": stale_orders(), "OVERLAP_CUSTOMERS": overlap_customers()}}})["data"]["id"]
    _req("PUT", "/table-metadata", {"source": "seed", "items": [
        {"table_ref": ref("STALE_ORDERS"), "load_pattern": "append", "watermark_column": "LOAD_TS"},
        {"table_ref": ref("OVERLAP_CUSTOMERS"), "load_pattern": "scd2",
         "effective_from_column": "EFFECTIVE_FROM", "effective_to_column": "EFFECTIVE_TO", "business_key": ["CUSTOMER_ID"]},
    ]})
    js = _req("POST", "/integrations", {"provider": "autosys", "name": "etl",
              "values": {"base_url": "https://x/ae", "api_token": "t",
                         "runs": [{"job": "LOAD_STALE_ORDERS", "status": "SU", "end": ts(5)}],
                         "boxes": [{"name": "LOAD_STALE_ORDERS", "status": "RU", "depends_on": ["RAW_INGEST"]},
                                   {"name": "RAW_INGEST", "status": "FA", "last_end": ts(0)}]}})["data"]

    m1 = _req("POST", "/monitors", {"connection_id": cid, "name": "orders-raw", "layer": "raw",
              "scope": {"database": DB, "schema": SCHEMA, "tables": ["STALE_ORDERS"]}, "lookback_days": 30,
              "alert_policy": {"freshness": {"source": "autosys", "job_source_id": js["id"],
                                             "box": "LOAD_STALE_ORDERS", "warn_after_hours": 24, "severe_after_hours": 48}}})["data"]["id"]
    _req("POST", f"/monitors/{m1}/rules", {"name": "orders volume floor", "type": "row_count",
         "table_ref": ref("STALE_ORDERS"), "severity": "critical", "config": {"min_rows": 1000}})
    _req("POST", f"/monitors/{m1}:run", None)
    # A declining volume + quality trend so the incident is the tail of a visible slide, not a blip.
    for d in range(30, 0, -1):
        idx = 30 - d
        day = T0 - timedelta(days=d)
        _req("POST", f"/monitors/{m1}/tables/{ref('STALE_ORDERS')}/snapshot", {
            "ts": day.replace(hour=6, minute=0, second=0, microsecond=0).isoformat(),
            "row_count": max(1500 - idx * 50, 10), "quality_score": round(max(98 - idx * 0.6, 80), 1),
            "last_load_ts": day.replace(hour=5, minute=15, second=0, microsecond=0).isoformat(),
            "columns": [{"name": "AMOUNT", "null_rate": round(min(0.01 + idx * 0.004, 0.14), 3)}]})

    m2 = _req("POST", "/monitors", {"connection_id": cid, "name": "customers-curate", "layer": "curate",
              "scope": {"database": DB, "schema": SCHEMA, "tables": ["OVERLAP_CUSTOMERS"]}, "lookback_days": 30})["data"]["id"]
    _req("POST", f"/monitors/{m2}/rules", {"name": "no overlapping versions", "type": "scd2_no_overlap",
         "table_ref": ref("OVERLAP_CUSTOMERS"), "severity": "critical",
         "config": {"key_columns": ["CUSTOMER_ID"], "effective_from_column": "EFFECTIVE_FROM", "effective_to_column": "EFFECTIVE_TO"}})
    _req("POST", f"/monitors/{m2}:run", None)

    print("seeded problems:")
    print(f"  orders-raw ({m1})      → STALE_ORDERS stale + Autosys root cause (RAW_INGEST failed) + volume-floor incident")
    print(f"  customers-curate ({m2}) → OVERLAP_CUSTOMERS scd2 overlap incident")
    print("open Data Observability → Incidents to see them.")


if __name__ == "__main__":
    main()
