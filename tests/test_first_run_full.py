"""A monitor's FIRST run is a full column profile (scores Quality), so a new monitor shows real
health immediately instead of sitting in "Learning"; later runs within the day are cheap checks."""

from __future__ import annotations

API = "/api/v1"

COLS = [
    {"name": "ID", "data_type": "NUMBER", "nullable": False},
    {"name": "AMOUNT", "data_type": "NUMBER", "nullable": True},
]


def _pillars(client, mid, tref):
    return client.get(f"{API}/monitors/{mid}/tables/{tref}/pillars").json()["data"]


def test_first_run_is_full_profile_then_checks(client):
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "fr", "auth_method": "none",
        "coordinates": {"database": "DW", "schema": "GOLD", "tables": {
            "T": {"columns": COLS, "rows": [{"ID": i, "AMOUNT": i * 2} for i in range(1, 20)]}}},
    }).json()["data"]["id"]
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "t", "scope": {"database": "DW", "schema": "GOLD", "tables": ["T"]},
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    d = _pillars(client, mid, "DW.GOLD.T")
    # First run scored columns → Quality is real (not "unknown / not configured"), so the monitor
    # isn't stuck in Learning.
    assert d["query_shape"] == "full_profile", d
    quality = next(p for p in d["pillars"] if p["pillar"] == "quality")
    assert quality["status"] != "unknown", quality

    # A second run right away is a cheap check (no second full profile within the day).
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    assert _pillars(client, mid, "DW.GOLD.T")["query_shape"] == "check"
