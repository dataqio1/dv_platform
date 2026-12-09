"""End-to-end: solid test data -> create a monitor -> run it -> validate every result surface.

Real local tables (no mocks). One SCD2 dimension (30 daily loads, EMAIL null in exactly half the
rows) plus a clean incremental fact. After one monitor run this asserts the full observability
contract AND this session's fixes:
  * table list: both tables, all four pillars, a scan count
  * SCD2 volume + quality history backfilled ~30 days (facts), quality reflects the 50% EMAIL nulls
  * per-column null-rate history for EMAIL
  * DQ rules are NOT backfilled (no fabricated historical failures)
  * a SUGGESTED rule is evaluated (shows a real result, not "No data") but opens NO incident
  * an ENABLED failing rule DOES open an incident
  * the DQ-rules pass-rate series is served
  * a rule can be edited and deleted
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

API = "/api/v1"
LOOKBACK = 30
ACTIVE = "9999-12-31"  # SCD2 open-row sentinel
DIM = "DW.GOLD.CUSTOMER_DIM"
FACT = "DW.GOLD.ORDERS"


def _cols(*specs):
    return [{"name": n, "data_type": t, "nullable": True} for n, t in specs]


SCD2_COLS = _cols(
    ("CUSTOMER_ID", "NUMBER"), ("EMAIL", "VARCHAR"), ("NAME", "VARCHAR"),
    ("SRC_EFF_START_TMSP", "DATE"), ("SRC_EFF_END_TMSP", "DATE"),
)
FACT_COLS = _cols(("ORDER_ID", "NUMBER"), ("AMOUNT", "NUMBER"), ("LOAD_TS", "TIMESTAMP"))


def _scd2_rows():
    """30 daily loads, 2 active rows/day; EMAIL is NULL in exactly one of each day's two rows
    -> a steady 50% null rate per day and overall."""
    today = datetime.now(UTC).date()
    start = today - timedelta(days=LOOKBACK - 1)
    rows, cid = [], 0
    for i in range(LOOKBACK):
        d = (start + timedelta(days=i)).isoformat()
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "EMAIL": f"u{cid}@x.com", "NAME": f"c{cid}",
                     "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "EMAIL": None, "NAME": f"c{cid}",
                     "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})
    return rows


def _fact_rows():
    return [{"ORDER_ID": i, "AMOUNT": 10 + i, "LOAD_TS": "2026-11-20T10:00:00"} for i in range(50)]


def _setup(client):
    """Seed the connection + SCD2 metadata + monitor + two rules (one enabled, one suggested),
    then run the monitor once. Returns (monitor_id, enabled_rule_id, suggested_rule_id)."""
    coords = {"database": "DW", "schema": "GOLD", "tables": {
        "CUSTOMER_DIM": {"columns": SCD2_COLS, "rows": _scd2_rows()},
        "ORDERS": {"columns": FACT_COLS, "rows": _fact_rows()},
    }}
    conn = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "dwh", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    client.put(f"{API}/table-metadata/{DIM}", json={
        "load_pattern": "scd2", "effective_from_column": "SRC_EFF_START_TMSP",
        "effective_to_column": "SRC_EFF_END_TMSP", "business_key": ["CUSTOMER_ID"],
        "active_mode": "end_date", "high_date_value": ACTIVE, "open_end_is_null": False,
    })
    mid = client.post(f"{API}/monitors", json={
        "connection_id": conn, "name": "DWH gold",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["CUSTOMER_DIM", "ORDERS"]},
        "lookback_days": LOOKBACK,
    }).json()["data"]["id"]
    # EMAIL has nulls -> both these not_null rules will FAIL on current data.
    enabled = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "email_not_null", "type": "not_null", "table_ref": DIM, "columns": ["EMAIL"],
        "state": "enabled", "severity": "critical", "config": {"threshold": 0},
    }).json()["data"]["id"]
    suggested = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "email_not_null_suggested", "type": "not_null", "table_ref": DIM, "columns": ["EMAIL"],
        "state": "suggested", "severity": "warning", "config": {"threshold": 0},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    return mid, enabled, suggested


def test_table_list_has_both_tables_with_pillars_and_scans(client):
    mid, _e, _s = _setup(client)
    tables = {t["table_ref"]: t for t in client.get(f"{API}/monitors/{mid}/tables").json()["data"]}
    assert DIM in tables and FACT in tables
    for t in tables.values():
        assert set(t["pillars"]) == {"freshness", "volume", "schema", "quality"}
        assert t["scan_count"] >= 1
    assert tables[DIM]["load_pattern"] == "scd2"


def test_scd2_volume_and_quality_history_backfilled(client):
    mid, _e, _s = _setup(client)
    vol = client.get(f"{API}/monitors/{mid}/tables/{DIM}/pillars/volume/history").json()["data"]
    assert len(vol["points"]) >= LOOKBACK - 1  # ~30 days of facts, not a single point
    assert vol["daily"] and {p["value"] for p in vol["daily"]} == {2.0}  # 2 new rows/day

    q = client.get(f"{API}/monitors/{mid}/tables/{DIM}/pillars/quality/history").json()["data"]
    assert len(q["points"]) >= LOOKBACK - 1
    # 5 cols, only EMAIL 50% null -> score 100*(1 - 0.5/5) = 90
    assert {round(p["value"], 1) for p in q["points"] if p["value"] is not None} == {90.0}


def test_column_null_rate_history(client):
    mid, _e, _s = _setup(client)
    ch = client.get(f"{API}/monitors/{mid}/tables/{DIM}/columns/EMAIL/history").json()["data"]
    nulls = ch["metrics"].get("quality.null_rate", [])
    assert len(nulls) >= LOOKBACK and {round(p["value"], 1) for p in nulls} == {0.5}


def test_rules_are_not_backfilled_only_the_live_result(client):
    mid, enabled, _s = _setup(client)
    rh = client.get(f"{API}/monitors/{mid}/rules/{enabled}/history").json()["data"]
    assert len(rh["points"]) <= 1  # the live run only — history is NOT fabricated from the past
    assert rh["points"][-1]["passed"] is False  # EMAIL has nulls -> the live check fails


def test_suggested_rule_evaluated_but_silent_enabled_rule_alerts(client):
    mid, enabled, suggested = _setup(client)
    # Suggested rule: evaluated (real Fail result shown), but NO incident.
    srh = client.get(f"{API}/monitors/{mid}/rules/{suggested}/history").json()["data"]
    assert srh["points"] and srh["points"][-1]["passed"] is False
    incs = client.get(f"{API}/monitors/{mid}/incidents").json()["data"]
    assert not any(i.get("dq_rule_id") == suggested for i in incs)
    # Enabled rule: the same failure DOES open an incident.
    assert any(i.get("dq_rule_id") == enabled for i in incs)


def test_dq_rules_pass_rate_series(client):
    mid, _e, _s = _setup(client)
    h = client.get(f"{API}/monitors/{mid}/tables/{DIM}/rules/history").json()["data"]
    assert h["rule_count"] >= 2 and h["points"]
    # both EMAIL rules fail on current data -> 0% passing on the run day
    assert h["points"][-1]["value"] == 0.0


def test_edit_and_delete_rule(client):
    mid, enabled, suggested = _setup(client)
    assert client.patch(f"{API}/monitors/{mid}/rules/{enabled}",
                        json={"severity": "warning"}).status_code == 200
    rules = {r["id"]: r for r in client.get(f"{API}/monitors/{mid}/tables/{DIM}/rules").json()["data"]}
    assert rules[enabled]["severity"] == "warning"

    assert client.delete(f"{API}/monitors/{mid}/rules/{suggested}").status_code == 200
    left = {r["id"] for r in client.get(f"{API}/monitors/{mid}/tables/{DIM}/rules").json()["data"]}
    assert suggested not in left and enabled in left
