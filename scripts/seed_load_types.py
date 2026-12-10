#!/usr/bin/env python3
"""Seed a demo with every load type so the UI shows them side by side:

  Monitor 'raw'    → RAW_ACCOUNTS (truncate-and-load), RAW_TRANSACTIONS (incremental),
                     RAW_CUSTOMERS (SCD type-2)
  Monitor 'curate' → CURATE_ACCT_SUMMARY (truncate-and-load), CURATE_TXN_DAILY (incremental)

Usage:  python scripts/seed_load_types.py [BASE_URL]   (default http://127.0.0.1:8099/api/v1)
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


def col(name, dt="NUMBER", nullable=True):
    return {"name": name, "data_type": dt, "nullable": nullable}


def accounts():
    return {"columns": [col("ACCOUNT_ID", "NUMBER", False), col("BALANCE"), col("LOAD_TS", "TIMESTAMP", False)],
            "rows": [{"ACCOUNT_ID": i, "BALANCE": i * 100, "LOAD_TS": ts(0)} for i in range(1, 51)]}


def transactions():
    rows, tid = [], 1
    for d in range(29, -1, -1):
        for _ in range(8):
            rows.append({"TXN_ID": tid, "ACCOUNT_ID": (tid % 50) + 1, "AMOUNT": tid % 500, "LOAD_TS": ts(d)})
            tid += 1
    return {"columns": [col("TXN_ID", "NUMBER", False), col("ACCOUNT_ID"), col("AMOUNT"), col("LOAD_TS", "TIMESTAMP", False)],
            "rows": rows}


def customers():
    rows = []
    for cid in range(1, 21):
        rows += [
            {"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "A", "EFFECTIVE_FROM": ts(25), "EFFECTIVE_TO": ts(15), "IS_CURRENT": "N", "LOAD_TS": ts(25)},
            {"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "B", "EFFECTIVE_FROM": ts(15), "EFFECTIVE_TO": ts(5), "IS_CURRENT": "N", "LOAD_TS": ts(15)},
            {"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "C", "EFFECTIVE_FROM": ts(5), "EFFECTIVE_TO": "9999-12-31T00:00:00", "IS_CURRENT": "Y", "LOAD_TS": ts(5)},
        ]
    return {"columns": [col("CUSTOMER_ID", "NUMBER", False), col("NAME", "VARCHAR"), col("SEGMENT", "VARCHAR"),
                        col("EFFECTIVE_FROM", "TIMESTAMP", False), col("EFFECTIVE_TO", "TIMESTAMP"),
                        col("IS_CURRENT", "VARCHAR", False), col("LOAD_TS", "TIMESTAMP", False)], "rows": rows}


def acct_summary():
    return {"columns": [col("ACCOUNT_ID", "NUMBER", False), col("TOTAL_BALANCE"), col("LOAD_TS", "TIMESTAMP", False)],
            "rows": [{"ACCOUNT_ID": i, "TOTAL_BALANCE": i * 250, "LOAD_TS": ts(0)} for i in range(1, 31)]}


def txn_daily():
    return {"columns": [col("TXN_DATE", "TIMESTAMP", False), col("ACCOUNT_ID"), col("DAILY_TOTAL"), col("LOAD_TS", "TIMESTAMP", False)],
            "rows": [{"TXN_DATE": ts(d), "ACCOUNT_ID": (d % 30) + 1, "DAILY_TOTAL": d * 11, "LOAD_TS": ts(d)} for d in range(29, -1, -1)]}


TABLES = {"RAW_ACCOUNTS": accounts(), "RAW_TRANSACTIONS": transactions(), "RAW_CUSTOMERS": customers(),
          "CURATE_ACCT_SUMMARY": acct_summary(), "CURATE_TXN_DAILY": txn_daily()}
PATTERNS = {"RAW_ACCOUNTS": "full_snapshot", "RAW_TRANSACTIONS": "append", "RAW_CUSTOMERS": "scd2",
            "CURATE_ACCT_SUMMARY": "full_snapshot", "CURATE_TXN_DAILY": "append"}


def ref(t):
    return f"{DB}.{SCHEMA}.{t}"


# Per-table trend shape: (base rows, growth/day, [dip day-indices]) + the column whose null-rate
# we vary. SCD2 already gets a backfilled trend, so we only seed history for the other patterns.
TREND = {
    "RAW_ACCOUNTS": (50, 0, [12], "BALANCE"),            # truncate-load: stable size
    "RAW_TRANSACTIONS": (240, 9, [20], "AMOUNT"),         # incremental: growing
    "CURATE_ACCT_SUMMARY": (30, 0, [], "TOTAL_BALANCE"),
    "CURATE_TXN_DAILY": (30, 1, [8], "DAILY_TOTAL"),
}


def backfill_history(table, mid):
    """Record ~30 daily snapshots so Volume/Quality/Freshness/Distribution show a trend (a couple
    of deliberate dips make the charts interesting), plus a steady ~05:15 daily load time."""
    base, growth, dips, col = TREND[table]
    for d in range(30, 0, -1):                 # 30 days ago → yesterday (today comes from the live run)
        idx = 30 - d                            # 0 (oldest) → 29 (newest)
        dip = idx in dips
        rc = int(base + growth * idx + ((idx * 13) % 7 - 3))
        q = 82.0 if dip else round(96 + (idx % 3) * 0.5, 1)
        null_rate = 0.16 if dip else round(0.01 + (idx % 4) * 0.004, 3)
        day = T0 - timedelta(days=d)
        _req("POST", f"/monitors/{mid}/tables/{ref(table)}/snapshot", {
            "ts": day.replace(hour=6, minute=0, second=0, microsecond=0).isoformat(),
            "row_count": max(rc, 0),
            "quality_score": q,
            "last_load_ts": day.replace(hour=5, minute=15, second=0, microsecond=0).isoformat(),
            "columns": [{"name": col, "null_rate": null_rate}],
        })


def main():
    cid = _req("POST", "/connections", {"source_type": "local", "name": "dw", "auth_method": "none",
               "coordinates": {"database": DB, "schema": SCHEMA, "tables": TABLES}})["data"]["id"]
    print(f"connection {cid}")

    items = []
    for t, pat in PATTERNS.items():
        item = {"table_ref": ref(t), "load_pattern": pat, "watermark_column": "LOAD_TS"}
        if pat == "scd2":
            item.update({"effective_from_column": "EFFECTIVE_FROM", "effective_to_column": "EFFECTIVE_TO",
                         "current_flag_column": "IS_CURRENT", "current_flag_value": "Y",
                         "high_date_value": "9999-12-31", "business_key": ["CUSTOMER_ID"]})
        items.append(item)
    _req("PUT", "/table-metadata", {"source": "seed", "items": items})
    print("injected load patterns:", {t: p for t, p in PATTERNS.items()})

    for name, layer, tbls in [("raw", "raw", ["RAW_ACCOUNTS", "RAW_TRANSACTIONS", "RAW_CUSTOMERS"]),
                              ("curate", "curate", ["CURATE_ACCT_SUMMARY", "CURATE_TXN_DAILY"])]:
        mid = _req("POST", "/monitors", {"connection_id": cid, "name": name, "layer": layer,
                   "scope": {"database": DB, "schema": SCHEMA, "tables": tbls}, "lookback_days": 30})["data"]["id"]
        _req("POST", f"/monitors/{mid}:watermark", {"watermark_column": "LOAD_TS", "watermark_type": "timestamp"})
        _req("POST", f"/monitors/{mid}:run", None)
        # 30 days of history so every load type shows a trend (SCD2 is already backfilled).
        for t in tbls:
            if t in TREND:
                backfill_history(t, mid)
        print(f"monitor '{name}' ({mid}) → {tbls}  (+30d history)")

    print("done — open Data Observability to see all load types with trends.")


if __name__ == "__main__":
    main()
