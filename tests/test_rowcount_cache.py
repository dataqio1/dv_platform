"""Row-count picker performance: counts are cached and fetched in one batch call.

The dataset picker used to fire one synchronous row-count request per table, uncached, with a slow
exact COUNT(*) fallback on warehouses. Now: results are cached (repeat mounts are free) and a batch
endpoint returns many tables' counts at once. Real local SQLite connectors, no mocks.
"""

from __future__ import annotations

API = "/api/v1"


def _cols(*names):
    return [{"name": n, "data_type": "NUMBER", "nullable": True} for n in names]


def _conn(client):
    coords = {
        "database": "DB", "schema": "PUBLIC",
        "tables": {
            "ORDERS": {"columns": _cols("ID"), "rows": [{"ID": i} for i in range(3)]},
            "ITEMS": {"columns": _cols("ID"), "rows": [{"ID": i} for i in range(5)]},
        },
    }
    return client.post(
        f"{API}/connections",
        json={"source_type": "local", "name": "rc", "auth_method": "none", "coordinates": coords},
    ).json()["data"]["id"]


def test_row_count_is_cached(client):
    cid = _conn(client)
    r1 = client.get(f"{API}/connections/{cid}/rowcount", params={"schema": "PUBLIC", "table": "ORDERS", "database": "DB"})
    d1 = r1.json()["data"]
    assert d1["count"] == 3
    assert d1.get("cached") in (False, None)  # first fetch is not cached

    r2 = client.get(f"{API}/connections/{cid}/rowcount", params={"schema": "PUBLIC", "table": "ORDERS", "database": "DB"})
    d2 = r2.json()["data"]
    assert d2["count"] == 3
    assert d2["cached"] is True  # served from cache — no second warehouse hit


def test_row_counts_batch_returns_all_in_one_call(client):
    cid = _conn(client)
    r = client.post(
        f"{API}/connections/{cid}/rowcount:batch",
        json={"items": [
            {"schema": "PUBLIC", "table": "ORDERS", "database": "DB"},
            {"schema": "PUBLIC", "table": "ITEMS", "database": "DB"},
        ]},
    )
    assert r.status_code == 200, r.text
    counts = r.json()["data"]["counts"]
    assert counts["rowcount:DB:PUBLIC:ORDERS"]["count"] == 3
    assert counts["rowcount:DB:PUBLIC:ITEMS"]["count"] == 5

    # Re-running the batch serves every table from cache (no warehouse round-trips).
    r2 = client.post(
        f"{API}/connections/{cid}/rowcount:batch",
        json={"items": [
            {"schema": "PUBLIC", "table": "ORDERS", "database": "DB"},
            {"schema": "PUBLIC", "table": "ITEMS", "database": "DB"},
        ]},
    )
    counts2 = r2.json()["data"]["counts"]
    assert counts2["rowcount:DB:PUBLIC:ORDERS"]["cached"] is True
    assert counts2["rowcount:DB:PUBLIC:ITEMS"]["cached"] is True
