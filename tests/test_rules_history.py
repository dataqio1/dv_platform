"""Per-day DQ-rule pass-rate series — the 'DQ rules — passing %' quality chart (no mocks)."""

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


def _rule(client, mid: str, name: str) -> str:
    return client.post(
        f"{API}/monitors/{mid}/rules",
        json={"name": name, "type": "not_null", "table_ref": TABLE, "columns": ["ID"],
              "config": {"threshold": 0}},
    ).json()["data"]["id"]


def test_rules_history_pass_rate_per_day(client):
    mid = _monitor(client)
    r1, r2 = _rule(client, mid, "a"), _rule(client, mid, "b")

    # Day 1: both pass → 100%. Day 2: one passes, one fails → 50%.
    for rid, v in [(r1, 0), (r2, 0)]:
        client.post(f"{API}/monitors/{mid}/rules/{rid}:record",
                    json={"table_ref": TABLE, "metric_value": v, "ts": "2026-11-01T00:00:00Z"})
    for rid, v in [(r1, 0), (r2, 3)]:  # r2 fails (3 > threshold 0)
        client.post(f"{API}/monitors/{mid}/rules/{rid}:record",
                    json={"table_ref": TABLE, "metric_value": v, "ts": "2026-11-02T00:00:00Z"})

    h = client.get(f"{API}/monitors/{mid}/tables/{TABLE}/rules/history").json()["data"]
    assert h["rule_count"] == 2
    by_day = {p["ts"][:10]: p for p in h["points"]}
    assert by_day["2026-11-01"]["value"] == 100.0 and by_day["2026-11-01"]["passed"] == 2
    assert by_day["2026-11-02"]["value"] == 50.0 and by_day["2026-11-02"]["failed"] == 1


def test_rules_history_empty_when_no_rules(client):
    mid = _monitor(client)
    h = client.get(f"{API}/monitors/{mid}/tables/{TABLE}/rules/history").json()["data"]
    assert h["points"] == [] and h["rule_count"] == 0
