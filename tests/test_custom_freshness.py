"""Custom freshness from a separate control table — end to end, real local SQLite, no mocks.

The monitor watches a *view* CLAIMS_VW; the control table LOAD_CONTROL keys on the base table CLAIMS
(the view name isn't a row there). The monitor-level freshness SQL substitutes <table_name>, which
trims the _VW so the lookup finds CLAIMS, and reads END_TS as the last load.
"""

from __future__ import annotations

API = "/api/v1"

CLAIMS_COLS = [
    {"name": "CLAIM_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "AMOUNT", "data_type": "NUMBER", "nullable": True},
]
CTL_COLS = [
    {"name": "TABLE_NAME", "data_type": "VARCHAR", "nullable": False},
    {"name": "BEGIN_TS", "data_type": "TIMESTAMP", "nullable": False},
    {"name": "END_TS", "data_type": "TIMESTAMP", "nullable": False},
]
FRESHNESS_SQL = (
    "SELECT BEGIN_TS, END_TS FROM LOAD_CONTROL "
    "WHERE TABLE_NAME = '<table_name>' ORDER BY END_TS DESC LIMIT 1"
)


def _coords():
    return {
        "database": "DW",
        "schema": "GOLD",
        "tables": {
            # the monitored object is the VIEW
            "CLAIMS_VW": {
                "columns": CLAIMS_COLS,
                "rows": [{"CLAIM_ID": i, "AMOUNT": i * 10} for i in range(1, 6)],
            },
            # control table keyed by the BASE table name (no _VW row)
            "LOAD_CONTROL": {
                "columns": CTL_COLS,
                "rows": [
                    {"TABLE_NAME": "CLAIMS", "BEGIN_TS": "2026-12-04T01:00:00", "END_TS": "2026-12-04T01:42:00"},
                    {"TABLE_NAME": "CLAIMS", "BEGIN_TS": "2026-12-03T01:00:00", "END_TS": "2026-12-03T01:30:00"},
                    {"TABLE_NAME": "OTHER", "BEGIN_TS": "2026-12-04T09:00:00", "END_TS": "2026-12-04T09:10:00"},
                ],
            },
        },
    }


def test_custom_freshness_from_control_table_trims_vw(client):
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "ctl", "auth_method": "none", "coordinates": _coords(),
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "claims",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["CLAIMS_VW"]},
        "alert_policy": {"freshness": {
            "source": "custom_sql", "sql": FRESHNESS_SQL,
            "begin_column": "BEGIN_TS", "end_column": "END_TS",
        }},
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    data = client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.CLAIMS_VW/pillars").json()["data"]
    assert data["freshness_source_kind"] == "custom_sql"
    assert data["freshness_column"] == "END_TS"
    fresh = next(p for p in data["pillars"] if p["pillar"] == "freshness")
    # Trim worked: the CLAIMS row was found via <table_name> → CLAIMS, so freshness is configured…
    assert fresh["configured"] is True, fresh
    # …and reads the LATEST END_TS (01:42, not 01:30, and not OTHER's row).
    assert (fresh.get("last_load_at") or "").startswith("2026-12-04T01:42")


def test_custom_freshness_missing_control_row_reports_gap(client):
    # Monitor a table with no control row → honest freshness gap, not a silent pass or crash.
    coords = _coords()
    coords["tables"]["ORPHAN_VW"] = {"columns": CLAIMS_COLS, "rows": [{"CLAIM_ID": 1, "AMOUNT": 1}]}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "ctl2", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "orphan",
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["ORPHAN_VW"]},
        "alert_policy": {"freshness": {
            "source": "custom_sql", "sql": FRESHNESS_SQL,
            "begin_column": "BEGIN_TS", "end_column": "END_TS",
        }},
    }).json()["data"]["id"]
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    fresh = next(
        p for p in client.get(f"{API}/monitors/{mid}/tables/DW.GOLD.ORPHAN_VW/pillars").json()["data"]["pillars"]
        if p["pillar"] == "freshness"
    )
    # No row for ORPHAN → no misleading timestamp, and the reason is surfaced (not swallowed).
    assert fresh.get("last_load_at") in (None, "")
    assert "no row" in (fresh.get("headline") or "").lower(), fresh
