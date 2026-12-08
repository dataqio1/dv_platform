"""Batch table auto-match across two schemas (no mocks, real local SQLite connectors).

The motivating case is an asymmetric set: an Oracle source with MANY tables vs a Snowflake target
with only the subset that was copied. The match endpoint pairs tables by name (exact + fuzzy +
explicit overrides) and returns the leftovers as source_only/target_only, so a batch compares only
the intersection — you never enumerate the big side. The chosen pairs then run via /compares/batch.
"""

from __future__ import annotations

API = "/api/v1"


def _cols(*specs):
    return [{"name": n, "data_type": t, "nullable": True} for n, t in specs]


def _tbl(n_rows):
    return {"columns": _cols(("ID", "NUMBER")), "rows": [{"ID": i} for i in range(n_rows)]}


def _conn(client, name, tables: dict):
    coords = {"database": "DB", "schema": "PUBLIC", "tables": tables}
    return client.post(
        f"{API}/connections",
        json={"source_type": "local", "name": name, "auth_method": "none", "coordinates": coords},
    ).json()["data"]["id"]


def test_match_tables_is_intersection_and_lists_leftovers(client):
    # Oracle-like source: 5 tables. Snowflake-like target: only 3 of them were copied.
    src = _conn(client, "ora", {
        "ORDERS": _tbl(3), "CUSTOMERS": _tbl(2), "ITEMS": _tbl(4),
        "AUDIT_LOG": _tbl(9), "STAGING_TMP": _tbl(1),  # source-only (not copied)
    })
    tgt = _conn(client, "sf", {"ORDERS": _tbl(3), "CUSTOMERS": _tbl(2), "ITEMS": _tbl(4)})

    r = client.post(f"{API}/compares/batch:match-tables", json={
        "source": {"connection_id": src, "schema": "PUBLIC"},
        "target": {"connection_id": tgt, "schema": "PUBLIC"},
    })
    assert r.status_code == 200, r.text
    d = r.json()["data"]

    assert d["source_count"] == 5 and d["target_count"] == 3
    assert d["matched"] == 3
    pairs = {(p["source_table"], p["target_table"]) for p in d["pairs"]}
    assert pairs == {("ORDERS", "ORDERS"), ("CUSTOMERS", "CUSTOMERS"), ("ITEMS", "ITEMS")}
    # Every exact-name pair is full confidence.
    assert all(p["confidence"] == 1.0 and p["method"] == "EXACT_MATCH" for p in d["pairs"])
    # The 900-table problem in miniature: the uncopied source tables are surfaced, not compared.
    assert d["source_only"] == ["AUDIT_LOG", "STAGING_TMP"]
    assert d["target_only"] == []

    # The chosen pairs feed the normal batch path → one compare per matched table only.
    pairs_body = [{"source_table": p["source_table"], "target_table": p["target_table"]} for p in d["pairs"]]
    rb = client.post(f"{API}/compares/batch", json={
        "kind": "count", "name": "ora→sf parity",
        "source": {"connection_id": src, "schema": "PUBLIC"},
        "target": {"connection_id": tgt, "schema": "PUBLIC"},
        "table_pairs": pairs_body,
    })
    assert rb.status_code == 201, rb.text
    assert rb.json()["data"]["total"] == 3  # only the 3 matched, never the 5


def test_match_tables_fuzzy_and_override(client):
    # Names differ across the copy: ORDER (vs ORDERS) is a near-match the fuzzy cascade should pair;
    # CUST_MASTER ↔ DIM_CUSTOMER won't fuzzy-match, so an explicit override forces it.
    src = _conn(client, "ora2", {"ORDER": _tbl(3), "CUST_MASTER": _tbl(2), "LEGACY_X": _tbl(1)})
    tgt = _conn(client, "sf2", {"ORDERS": _tbl(3), "DIM_CUSTOMER": _tbl(2)})

    # Without an override: ORDER↔ORDERS matches by name; CUST_MASTER has no counterpart.
    d = client.post(f"{API}/compares/batch:match-tables", json={
        "source": {"connection_id": src, "schema": "PUBLIC"},
        "target": {"connection_id": tgt, "schema": "PUBLIC"},
    }).json()["data"]
    by_src = {p["source_table"]: p for p in d["pairs"]}
    assert by_src["ORDER"]["target_table"] == "ORDERS"  # fuzzy (suffix/containment)
    assert 0 < by_src["ORDER"]["confidence"] <= 1.0
    assert "CUST_MASTER" in d["source_only"] and "DIM_CUSTOMER" in d["target_only"]

    # With an explicit override, the straggler is paired and removed from the leftovers.
    d2 = client.post(f"{API}/compares/batch:match-tables", json={
        "source": {"connection_id": src, "schema": "PUBLIC"},
        "target": {"connection_id": tgt, "schema": "PUBLIC"},
        "overrides": {"CUST_MASTER": "DIM_CUSTOMER"},
    }).json()["data"]
    by_src2 = {p["source_table"]: p for p in d2["pairs"]}
    assert by_src2["CUST_MASTER"]["target_table"] == "DIM_CUSTOMER"
    assert by_src2["CUST_MASTER"]["confidence"] == 1.0  # user-provided wins
    assert "CUST_MASTER" not in d2["source_only"] and "DIM_CUSTOMER" not in d2["target_only"]
    assert "LEGACY_X" in d2["source_only"]  # genuinely unmatched, still reported


def test_match_tables_min_confidence_drops_weak_pairs(client):
    # A high min_confidence keeps only exact/near-exact; weaker fuzzy pairs drop back to "only".
    src = _conn(client, "ora3", {"ORDERS": _tbl(3), "ORDER_LINE": _tbl(2)})
    tgt = _conn(client, "sf3", {"ORDERS": _tbl(3), "ORDR_LN": _tbl(2)})

    d = client.post(f"{API}/compares/batch:match-tables", json={
        "source": {"connection_id": src, "schema": "PUBLIC"},
        "target": {"connection_id": tgt, "schema": "PUBLIC"},
        "min_confidence": 1.0,  # exact only
    }).json()["data"]
    assert {p["source_table"] for p in d["pairs"]} == {"ORDERS"}
    assert all(p["confidence"] == 1.0 for p in d["pairs"])
    # ORDER_LINE's weak match was dropped — surfaced as unmatched, not silently lost.
    assert "ORDER_LINE" in d["source_only"]


def test_match_tables_validates_input(client):
    src = _conn(client, "ora4", {"ORDERS": _tbl(1)})
    r = client.post(f"{API}/compares/batch:match-tables", json={
        "source": {"connection_id": src},  # missing schema
        "target": {"connection_id": src, "schema": "PUBLIC"},
    })
    assert r.status_code == 422, r.text  # ValidationError → 422 in this platform
