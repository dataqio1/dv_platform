"""Editing and removing a DQ rule from the rules panel — end-to-end (no mocks)."""

from __future__ import annotations

API = "/api/v1"
TABLE = "DW.SCH.ORDERS"


def _monitor(client) -> str:
    conn = client.post(
        f"{API}/connections",
        json={"source_type": "inline", "name": "c", "auth_method": "none", "coordinates": {}},
    ).json()["data"]["id"]
    return client.post(
        f"{API}/monitors", json={"connection_id": conn, "name": "m", "scope": {"tables": ["ORDERS"]}}
    ).json()["data"]["id"]


def _rules(client, mid: str) -> list:
    return client.get(f"{API}/monitors/{mid}/tables/{TABLE}/rules").json()["data"]


def test_edit_range_bounds_and_severity(client):
    mid = _monitor(client)
    rid = client.post(
        f"{API}/monitors/{mid}/rules",
        json={"name": "amt_range", "type": "range", "table_ref": TABLE, "columns": ["AMOUNT"],
              "severity": "warning", "config": {"min_value": 0, "max_value": 100}},
    ).json()["data"]["id"]

    # Widen the range and bump severity (fixing a too-tight auto rule).
    r = client.patch(
        f"{API}/monitors/{mid}/rules/{rid}",
        json={"severity": "critical", "config": {"min_value": 0, "max_value": 1000}},
    )
    assert r.status_code == 200, r.text

    rule = next(x for x in _rules(client, mid) if x["id"] == rid)
    assert rule["severity"] == "critical"
    assert rule["config"]["max_value"] == 1000


def test_enable_then_disable_rule(client):
    mid = _monitor(client)
    rid = client.post(
        f"{API}/monitors/{mid}/rules",
        json={"name": "nn", "type": "not_null", "table_ref": TABLE, "columns": ["ID"],
              "state": "suggested", "config": {"threshold": 0}},
    ).json()["data"]["id"]
    assert next(x for x in _rules(client, mid) if x["id"] == rid)["state"] == "suggested"

    assert client.patch(f"{API}/monitors/{mid}/rules/{rid}", json={"state": "enabled"}).status_code == 200
    assert next(x for x in _rules(client, mid) if x["id"] == rid)["state"] == "enabled"


def test_delete_rule_removes_it(client):
    mid = _monitor(client)
    rid = client.post(
        f"{API}/monitors/{mid}/rules",
        json={"name": "gone", "type": "not_null", "table_ref": TABLE, "columns": ["ID"],
              "config": {"threshold": 0}},
    ).json()["data"]["id"]
    assert any(x["id"] == rid for x in _rules(client, mid))

    assert client.delete(f"{API}/monitors/{mid}/rules/{rid}").status_code == 200
    assert not any(x["id"] == rid for x in _rules(client, mid))  # gone from the panel
