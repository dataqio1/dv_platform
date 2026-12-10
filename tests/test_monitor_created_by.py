"""A monitor records WHEN and BY WHOM it was created, and the API surfaces both (no mocks)."""

from __future__ import annotations

API = "/api/v1"


def test_monitor_exposes_created_at_and_creator(client):
    coords = {"database": "DW", "schema": "GOLD", "tables": {"T": {
        "columns": [{"name": "ID", "data_type": "NUMBER", "nullable": False}], "rows": [{"ID": 1}]}}}
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "c", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    created = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": "m", "scope": {"database": "DW", "schema": "GOLD", "tables": ["T"]},
    }).json()["data"]

    assert created["created_at"]           # creation time stamped
    assert created["created_by"]           # creator id recorded

    # list + get both resolve the creator to a human name
    listed = next(m for m in client.get(f"{API}/monitors").json()["data"] if m["id"] == created["id"])
    assert listed["created_at"][:19] == created["created_at"][:19]  # same instant (tz serialization aside)
    assert listed["created_by"] == created["created_by"]
    assert listed["created_by_name"], listed      # resolved to a display name (not blank)
    got = client.get(f"{API}/monitors/{created['id']}").json()["data"]
    assert got["created_by_name"] == listed["created_by_name"]
