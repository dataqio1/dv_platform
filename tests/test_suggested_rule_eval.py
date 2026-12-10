"""Suggested DQ rules are evaluated for visibility but don't alert until accepted.

A monitor used to skip suggested rules entirely, so a freshly-suggested rule showed 'No data' in the
panel. Now suggested rules get evaluated and recorded (Pass/Fail shows up), but record_result only
opens an incident for ACCEPTED (enabled/active) rules — a suggestion never pages anyone. Real
in-memory store, no mocks.
"""

from __future__ import annotations

API = "/api/v1"
TABLE = "RAW_SALES.PUBLIC.RAW_ORDERS"


def _monitor(client) -> str:
    conn = client.post(
        f"{API}/connections",
        json={"source_type": "inline", "name": "raw", "auth_method": "none", "coordinates": {}},
    ).json()["data"]
    return client.post(
        f"{API}/monitors",
        json={"connection_id": conn["id"], "name": "m", "scope": {"tables": ["RAW_ORDERS"]}},
    ).json()["data"]["id"]


def _rule(client, mid: str, state: str) -> str:
    return client.post(
        f"{API}/monitors/{mid}/rules",
        json={"name": f"neg_{state}", "type": "custom_sql", "table_ref": TABLE,
              "state": state, "severity": "critical", "config": {"threshold": 0}},
    ).json()["data"]["id"]


def _mon_incidents(client, mid: str, rid: str) -> list:
    data = client.get(f"{API}/monitors/{mid}/incidents").json()["data"]
    return [i for i in data if i.get("dq_rule_id") == rid or (i.get("evidence") or {}).get("rule_id") == rid]


def test_suggested_rule_records_result_but_does_not_alert(client):
    mid = _monitor(client)
    rid = _rule(client, mid, "suggested")

    # A failing evaluation is recorded (so the panel shows Fail, not "No data")…
    r = client.post(f"{API}/monitors/{mid}/rules/{rid}:record",
                    json={"table_ref": TABLE, "metric_value": 5, "ts": "2026-11-01T00:00:00Z"})
    assert r.status_code == 200 and r.json()["data"]["passed"] is False

    hist = client.get(f"{API}/monitors/{mid}/rules/{rid}/history").json()["data"]
    assert hist["points"] and hist["points"][-1]["passed"] is False  # result present, not "No data"

    # …but a suggestion must NOT open an incident.
    assert _mon_incidents(client, mid, rid) == []


def test_accepted_rule_still_opens_an_incident(client):
    mid = _monitor(client)
    rid = _rule(client, mid, "enabled")

    client.post(f"{API}/monitors/{mid}/rules/{rid}:record",
                json={"table_ref": TABLE, "metric_value": 5, "ts": "2026-11-01T00:00:00Z"})

    # An accepted (enabled) rule still alerts on failure — the gate only suppresses suggestions.
    assert len(_mon_incidents(client, mid, rid)) >= 1
