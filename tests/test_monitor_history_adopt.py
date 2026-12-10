"""Re-creating a monitor over the same tables keeps the prior history.

Monitors are soft-deleted (their scan history is kept). Creating a NEW monitor over the same scope
used to orphan the old 30-day trend under the deleted monitor's id. Now creation adopts that history
onto the new monitor. Real in-memory store, no mocks.
"""

from __future__ import annotations

API = "/api/v1"
SCOPE = {"database": "DW", "schema": "SCH", "tables": ["T1"]}
REF = "DW.SCH.T1"


def _conn(client) -> str:
    return client.post(
        f"{API}/connections",
        json={"source_type": "inline", "name": "c", "auth_method": "none", "coordinates": {}},
    ).json()["data"]["id"]


def _monitor(client, conn_id: str) -> str:
    return client.post(
        f"{API}/monitors", json={"connection_id": conn_id, "name": "m", "scope": SCOPE}
    ).json()["data"]["id"]


def _snapshot(client, mid: str, rc: int, ts: str) -> None:
    r = client.post(
        f"{API}/monitors/{mid}/tables/{REF}/snapshot",
        json={"row_count": rc, "columns": [{"name": "ID", "data_type": "NUMBER"}], "ts": ts},
    )
    assert r.status_code == 200, r.text


def test_recreated_monitor_adopts_prior_history(client):
    conn = _conn(client)
    old = _monitor(client, conn)
    for i, rc in enumerate([4800, 4900, 5000]):
        _snapshot(client, old, rc, f"2026-09-1{i + 1}T00:00:00Z")

    # Old monitor sees its 3 volume points.
    old_hist = client.get(f"{API}/monitors/{old}/tables/{REF}/pillars/volume/history").json()["data"]
    assert [p["value"] for p in old_hist["points"]] == [4800, 4900, 5000]

    # Soft-delete, then re-create over the SAME scope.
    assert client.delete(f"{API}/monitors/{old}").status_code == 200
    new = _monitor(client, conn)
    assert new != old

    # The new monitor inherits the trend (history adopted on create) — not a blank chart.
    new_hist = client.get(f"{API}/monitors/{new}/tables/{REF}/pillars/volume/history").json()["data"]
    assert [p["value"] for p in new_hist["points"]] == [4800, 4900, 5000]
    # And the table shows up with its accrued scans under the new monitor.
    rows = client.get(f"{API}/monitors/{new}/tables").json()["data"]
    t1 = next(t for t in rows if t["table_ref"] == REF)
    assert t1["scan_count"] == 3

    # The old (deleted) monitor no longer owns the points — they moved, not duplicated.
    old_hist2 = client.get(f"{API}/monitors/{old}/tables/{REF}/pillars/volume/history").json()["data"]
    assert old_hist2["points"] == []


def test_adoption_only_takes_from_deleted_monitors(client):
    # A live monitor's history must NOT be stolen by a new monitor over the same table.
    conn = _conn(client)
    live = _monitor(client, conn)
    _snapshot(client, live, 1000, "2026-09-10T00:00:00Z")

    other = _monitor(client, conn)  # same scope, but `live` is still active → no adoption
    other_hist = client.get(f"{API}/monitors/{other}/tables/{REF}/pillars/volume/history").json()["data"]
    assert other_hist["points"] == []
    live_hist = client.get(f"{API}/monitors/{live}/tables/{REF}/pillars/volume/history").json()["data"]
    assert [p["value"] for p in live_hist["points"]] == [1000]  # untouched
