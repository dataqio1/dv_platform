"""All load types in one place: a 'raw' monitor with three tables (truncate-and-load, incremental,
SCD type-2) and a 'curate' monitor with two (truncate-and-load, incremental). Proves the platform
classifies each pattern, resolves freshness, and backfills SCD2 history — end to end, real local
SQLite connector, no mocks.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

API = "/api/v1"
DB, SCHEMA = "DW", "PUBLIC"
BASE = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)


def _ts(days_ago: int) -> str:
    return (BASE - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _col(name, dt="NUMBER", nullable=True):
    return {"name": name, "data_type": dt, "nullable": nullable}


# --- truncate-and-load (full_snapshot): a fresh full copy each load; LOAD_TS is the load time ---
def _accounts():
    cols = [_col("ACCOUNT_ID", "NUMBER", False), _col("BALANCE"), _col("LOAD_TS", "TIMESTAMP", False)]
    rows = [{"ACCOUNT_ID": i, "BALANCE": i * 100, "LOAD_TS": _ts(0)} for i in range(1, 51)]
    return {"columns": cols, "rows": rows}


# --- incremental (append): new rows land each day, keyed by a watermark (LOAD_TS) ---
def _transactions():
    cols = [_col("TXN_ID", "NUMBER", False), _col("ACCOUNT_ID"), _col("AMOUNT"), _col("LOAD_TS", "TIMESTAMP", False)]
    rows, tid = [], 1
    for d in range(29, -1, -1):
        for _ in range(8):
            rows.append({"TXN_ID": tid, "ACCOUNT_ID": (tid % 50) + 1, "AMOUNT": tid % 500, "LOAD_TS": _ts(d)})
            tid += 1
    return {"columns": cols, "rows": rows}


# --- SCD type-2: versioned rows with effective_from/to + current flag, keyed by CUSTOMER_ID ---
def _customers():
    cols = [_col("CUSTOMER_ID", "NUMBER", False), _col("NAME", "VARCHAR"), _col("SEGMENT", "VARCHAR"),
            _col("EFFECTIVE_FROM", "TIMESTAMP", False), _col("EFFECTIVE_TO", "TIMESTAMP"),
            _col("IS_CURRENT", "VARCHAR", False), _col("LOAD_TS", "TIMESTAMP", False)]
    rows = []
    for cid in range(1, 21):
        # three versions across the window → three load days of history
        rows.append({"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "A",
                     "EFFECTIVE_FROM": _ts(25), "EFFECTIVE_TO": _ts(15), "IS_CURRENT": "N", "LOAD_TS": _ts(25)})
        rows.append({"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "B",
                     "EFFECTIVE_FROM": _ts(15), "EFFECTIVE_TO": _ts(5), "IS_CURRENT": "N", "LOAD_TS": _ts(15)})
        rows.append({"CUSTOMER_ID": cid, "NAME": f"C{cid}", "SEGMENT": "C",
                     "EFFECTIVE_FROM": _ts(5), "EFFECTIVE_TO": "9999-12-31T00:00:00", "IS_CURRENT": "Y", "LOAD_TS": _ts(5)})
    return {"columns": cols, "rows": rows}


def _acct_summary():
    cols = [_col("ACCOUNT_ID", "NUMBER", False), _col("TOTAL_BALANCE"), _col("LOAD_TS", "TIMESTAMP", False)]
    return {"columns": cols, "rows": [{"ACCOUNT_ID": i, "TOTAL_BALANCE": i * 250, "LOAD_TS": _ts(0)} for i in range(1, 31)]}


def _txn_daily():
    cols = [_col("TXN_DATE", "TIMESTAMP", False), _col("ACCOUNT_ID"), _col("DAILY_TOTAL"), _col("LOAD_TS", "TIMESTAMP", False)]
    rows = [{"TXN_DATE": _ts(d), "ACCOUNT_ID": (d % 30) + 1, "DAILY_TOTAL": d * 11, "LOAD_TS": _ts(d)} for d in range(29, -1, -1)]
    return {"columns": cols, "rows": rows}


TABLES = {
    "RAW_ACCOUNTS": _accounts(), "RAW_TRANSACTIONS": _transactions(), "RAW_CUSTOMERS": _customers(),
    "CURATE_ACCT_SUMMARY": _acct_summary(), "CURATE_TXN_DAILY": _txn_daily(),
}
PATTERNS = {
    "RAW_ACCOUNTS": "full_snapshot", "RAW_TRANSACTIONS": "append", "RAW_CUSTOMERS": "scd2",
    "CURATE_ACCT_SUMMARY": "full_snapshot", "CURATE_TXN_DAILY": "append",
}


def _ref(t):
    return f"{DB}.{SCHEMA}.{t}"


def _setup(client):
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "dw", "auth_method": "none",
        "coordinates": {"database": DB, "schema": SCHEMA, "tables": TABLES},
    }).json()["data"]["id"]

    # Inject each table's load pattern (+ SCD2 roles) — the integration surface an ETL tool uses.
    items = []
    for t, pat in PATTERNS.items():
        item = {"table_ref": _ref(t), "load_pattern": pat, "watermark_column": "LOAD_TS"}
        if pat == "scd2":
            item.update({"effective_from_column": "EFFECTIVE_FROM", "effective_to_column": "EFFECTIVE_TO",
                         "current_flag_column": "IS_CURRENT", "current_flag_value": "Y",
                         "high_date_value": "9999-12-31", "business_key": ["CUSTOMER_ID"]})
        items.append(item)
    assert client.put(f"{API}/table-metadata", json={"source": "seed", "items": items}).status_code == 200

    def monitor(name, layer, tbls):
        mid = client.post(f"{API}/monitors", json={
            "connection_id": cid, "name": name, "layer": layer,
            "scope": {"database": DB, "schema": SCHEMA, "tables": tbls}, "lookback_days": 30,
        }).json()["data"]["id"]
        client.post(f"{API}/monitors/{mid}:watermark", json={"watermark_column": "LOAD_TS", "watermark_type": "timestamp"})
        assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
        return mid

    raw = monitor("raw", "raw", ["RAW_ACCOUNTS", "RAW_TRANSACTIONS", "RAW_CUSTOMERS"])
    curate = monitor("curate", "curate", ["CURATE_ACCT_SUMMARY", "CURATE_TXN_DAILY"])
    return raw, curate


def test_all_load_types_classified_and_fresh(client):
    raw, curate = _setup(client)
    checks = [(raw, "RAW_ACCOUNTS"), (raw, "RAW_TRANSACTIONS"), (raw, "RAW_CUSTOMERS"),
              (curate, "CURATE_ACCT_SUMMARY"), (curate, "CURATE_TXN_DAILY")]
    for mid, t in checks:
        data = client.get(f"{API}/monitors/{mid}/tables/{_ref(t)}/pillars").json()["data"]
        assert data["load_pattern"] == PATTERNS[t], (t, data["load_pattern"])
        fresh = next(p for p in data["pillars"] if p["pillar"] == "freshness")
        assert fresh.get("last_load_at"), (t, fresh)  # every type resolves a load time


def test_scd2_table_gets_backfilled_volume_history(client):
    raw, _ = _setup(client)
    hist = client.get(f"{API}/monitors/{raw}/tables/{_ref('RAW_CUSTOMERS')}/pillars/volume/history").json()["data"]
    pts = hist.get("points") if isinstance(hist, dict) else hist
    assert len(pts) > 1, hist  # SCD2 history is reconstructed per load day, not a single point


def test_historical_snapshots_build_trends_for_incremental(client):
    # An incremental/append table has a single point from one run; recording dated snapshots gives
    # it a real Volume + Quality trend (the seed script does this for every non-SCD2 table).
    raw, _ = _setup(client)
    ref = _ref("RAW_TRANSACTIONS")
    for d in range(10, 0, -1):
        day = BASE - timedelta(days=d)
        client.post(f"{API}/monitors/{raw}/tables/{ref}/snapshot", json={
            "ts": day.replace(hour=6).isoformat(),
            "row_count": 1000 + (10 - d) * 25,
            "quality_score": 82.0 if d == 4 else 97.0,
            "last_load_ts": day.replace(hour=5, minute=15).isoformat(),
            "columns": [{"name": "AMOUNT", "null_rate": 0.15 if d == 4 else 0.01}],
        })
    vol = client.get(f"{API}/monitors/{raw}/tables/{ref}/pillars/volume/history").json()["data"]
    qual = client.get(f"{API}/monitors/{raw}/tables/{ref}/pillars/quality/history").json()["data"]
    vpts = vol.get("points") if isinstance(vol, dict) else vol
    qpts = qual.get("points") if isinstance(qual, dict) else qual
    assert len(vpts) > 5 and len(qpts) > 5, (len(vpts), len(qpts))
