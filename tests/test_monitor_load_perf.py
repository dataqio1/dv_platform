"""Loading a monitor with many tables must not be O(tables) in DB round-trips.

Regression guard for the N+1 that made a 25-table monitor slow: GET /monitors/{id}/tables used to
call per-table assembly (~5 queries each). It now bulk-loads everything in a handful of grouped
queries, so the SQL-statement count is ~constant regardless of table count. Real in-memory SQLite,
no mocks — we count actual statements via a SQLAlchemy engine listener. Also asserts the server now
returns the per-table "notes" inline (so the UI needs no per-table follow-up calls).
"""

from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.engine import Engine

API = "/api/v1"


class _QueryCounter:
    """Count SQL statements executed on any engine while active."""

    def __init__(self) -> None:
        self.n = 0

    def _cb(self, *_a, **_k) -> None:
        self.n += 1

    def __enter__(self) -> _QueryCounter:
        self.n = 0
        event.listen(Engine, "before_cursor_execute", self._cb)
        return self

    def __exit__(self, *_a) -> None:
        event.remove(Engine, "before_cursor_execute", self._cb)


def _monitor_with_tables(client, name: str, n: int) -> str:
    conn = client.post(
        f"{API}/connections",
        json={"source_type": "inline", "name": name, "auth_method": "none", "coordinates": {}},
    ).json()["data"]
    mid = client.post(
        f"{API}/monitors",
        json={"connection_id": conn["id"], "name": name, "scope": {"tables": []}},
    ).json()["data"]["id"]
    for i in range(n):
        ref = f"DW.SCH.T{i:03d}"
        r = client.post(
            f"{API}/monitors/{mid}/tables/{ref}/snapshot",
            json={
                "row_count": 1000 + i,
                "last_load_ts": "2026-09-18T10:45:00Z",
                "columns": [{"name": "ID", "data_type": "NUMBER", "null_rate": 0.0}],
                "quality_score": 97,
            },
        )
        assert r.status_code == 200, r.text
    return mid


def test_list_tables_returns_all_tables_with_pillars(client):
    mid = _monitor_with_tables(client, "big", 25)
    data = client.get(f"{API}/monitors/{mid}/tables").json()["data"]
    assert len(data) == 25
    for t in data:
        assert set(t["pillars"]) == {"freshness", "volume", "schema", "quality"}
        assert t["score"] is not None


def test_list_tables_is_not_n_plus_one(client):
    # Same work for 3 vs 18 tables ⇒ the query count must be ~constant, not ~6× larger.
    small = _monitor_with_tables(client, "small", 3)
    big = _monitor_with_tables(client, "big", 18)

    with _QueryCounter() as c_small:
        client.get(f"{API}/monitors/{small}/tables")
    with _QueryCounter() as c_big:
        client.get(f"{API}/monitors/{big}/tables")

    # Constant-ish: 6× the tables must not mean ~6× the queries. Allow a tiny slack for any
    # incidental per-request variation, but the gap must be far below the table-count delta (15).
    assert c_big.n - c_small.n <= 2, f"N+1 regression: {c_small.n} (3 tables) vs {c_big.n} (18 tables)"
    # And the absolute count stays small (bulk path) — pre-fix an 18-table load was ~90 statements.
    assert c_big.n <= 15, f"too many queries for 18 tables: {c_big.n}"


def test_list_tables_includes_server_computed_notes(client):
    # A quality-less, type-less snapshot should surface notes server-side (no per-table UI call).
    conn = client.post(
        f"{API}/connections",
        json={"source_type": "inline", "name": "notes", "auth_method": "none", "coordinates": {}},
    ).json()["data"]
    mid = client.post(
        f"{API}/monitors",
        json={"connection_id": conn["id"], "name": "notes", "scope": {"tables": []}},
    ).json()["data"]["id"]
    # row_count only (no quality score, no column types) → quality + schema notes should appear.
    client.post(
        f"{API}/monitors/{mid}/tables/DW.SCH.ORDERS/snapshot",
        json={"row_count": 1000, "columns": [{"name": "ID"}]},
    )
    row = next(t for t in client.get(f"{API}/monitors/{mid}/tables").json()["data"]
               if t["table_ref"] == "DW.SCH.ORDERS")
    # quality was never scored → a quality note explains it (served inline, not via a follow-up call)
    assert row.get("quality_note")
    # columns carried no data_type → the schema type-gap note + unknown schema pillar
    assert row.get("schema_note") and row["pillars"]["schema"] == "unknown"
