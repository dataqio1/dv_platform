"""End-to-end safety net for auto-generated DQ rules (real local-SQL monitor, no mocks).

Context: auto range rules used to be learned from a SAMPLE min/max with no margin, so normal values
in the full data fell outside the bounds and the rule "failed" on good data — a WRONG DQ rule. The
fix: never auto-create range rules, and calibrate the other learned rules so the observed baseline
PASSES ("treat recent history as good unless a human says otherwise"). These tests prove both halves
on realistic data:

  1. Auto-generation NEVER emits a range rule; not_null only lands on key columns; every other column
     gets a tolerant null_rate ceiling that sits ABOVE the observed null rate.
  2. After persisting the suggested pack and running the monitor for real, EVERY auto rule PASSES on
     the very data it was learned from — zero false failures.
  3. Genuine problems are still caught: a user-defined range rule with a real bound fails when data
     violates it, and a null_rate ceiling tighter than reality fails — so the rules are not toothless,
     the calibration is simply honest about what the data actually looks like.
"""

from __future__ import annotations

API = "/api/v1"
TABLE = "SALES.PUBLIC.TRANSACTIONS"
N = 100  # rows of seed data


def _cols(*specs):
    return [{"name": n, "data_type": t, "nullable": True} for n, t in specs]


TXN_COLS = _cols(
    ("TXN_ID", "NUMBER"),     # unique + non-null  -> key candidate -> strict not_null
    ("AMOUNT", "NUMBER"),     # numeric, repeats, WIDE range        -> no range, no not_null
    ("DISCOUNT", "NUMBER"),   # numeric, non-null, non-key          -> tolerant null_rate only
    ("REGION", "VARCHAR"),    # ~10% null                           -> calibrated null_rate ceiling
    ("NOTE", "VARCHAR"),      # constant, non-null, non-key         -> tolerant null_rate only
)

REGION_NULL_RATE = 0.10  # exactly 10 of 100 rows (i % 10 == 0)
_REGIONS = ["NA", "EU", "APAC", "LATAM"]


def _rows():
    """100 realistic transactions. REGION is NULL in exactly 10% of rows; AMOUNT spans a wide range
    with repeats (so it is NOT a key) and its extremes (1 and 999) only appear in a couple of rows —
    the exact shape that made a sample-derived range rule false-positive on the full table."""
    rows = []
    for i in range(N):
        rows.append({
            "TXN_ID": i + 1,
            "AMOUNT": (1 if i == 3 else 999 if i == 97 else (i % 40) * 10 + 20),
            "DISCOUNT": (i % 5) * 2,
            "REGION": None if i % 10 == 0 else _REGIONS[i % len(_REGIONS)],
            "NOTE": "ok",
        })
    return rows


def _monitor(client) -> str:
    coords = {"database": "SALES", "schema": "PUBLIC",
              "tables": {"TRANSACTIONS": {"columns": TXN_COLS, "rows": _rows()}}}
    conn = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "sales", "auth_method": "none", "coordinates": coords,
    }).json()["data"]["id"]
    return client.post(f"{API}/monitors", json={
        "connection_id": conn, "name": "sales monitor",
        "scope": {"database": "SALES", "schema": "PUBLIC", "tables": ["TRANSACTIONS"]},
    }).json()["data"]["id"]


# --------------------------------------------------------------------------------------------------
# 1. Auto-generation shape: no range, not_null only on keys, calibrated null_rate ceilings
# --------------------------------------------------------------------------------------------------
def test_suggest_from_sample_shape(client):
    mid = _monitor(client)
    d = client.post(f"{API}/monitors/{mid}/rules:suggest-from-sample",
                    json={"level": 2, "sample_size": 1000}).json()["data"]
    assert d["sampled"] == N
    rules = d["rules"]
    by_name = {r["name"]: r for r in rules}

    # (a) NO range rule, for any numeric column — the core fix.
    assert not any(r["type"] == "range" for r in rules)
    assert not any(n.startswith("range__") for n in by_name)

    # (b) strict not_null ONLY on the key column (TXN_ID). AMOUNT/DISCOUNT/NOTE are 0-null in the
    #     sample too, but they are not keys, so we must NOT assert never-null on them.
    not_null_cols = {r["columns"][0] for r in rules if r["type"] == "not_null"}
    assert not_null_cols == {"TXN_ID"}

    # (c) REGION (~10% null) gets a null_rate ceiling calibrated ABOVE the observed rate, so the
    #     observed baseline passes with headroom.
    region = by_name["null_rate__REGION"]
    assert region["type"] == "null_rate"
    assert region["config"]["max_rate"] > REGION_NULL_RATE  # headroom over observed
    assert region["config"]["max_rate"] <= 0.25             # but still meaningfully tight

    # (d) non-key 0-null columns get a tolerant null_rate ceiling, not a strict not_null.
    for col in ("AMOUNT", "DISCOUNT", "NOTE"):
        nr = by_name[f"null_rate__{col}"]
        assert nr["type"] == "null_rate" and 0.0 < nr["config"]["max_rate"] <= 0.05

    # (e) everything proposed is a suggestion (a human accepts before it can alert).
    assert all(r["state"] == "suggested" for r in rules)


# --------------------------------------------------------------------------------------------------
# 2. Treat history as good: persist the pack, run for real, every auto rule PASSES (no false fails)
# --------------------------------------------------------------------------------------------------
def test_persisted_auto_rules_all_pass_on_the_data_they_learned_from(client):
    mid = _monitor(client)
    pack = client.post(f"{API}/monitors/{mid}/rules:suggest-pack",
                       json={"level": 2, "sample_size": 1000, "persist": True}).json()["data"]
    created = pack["created"]
    assert created, "expected a non-empty suggested pack"
    assert not any(r["type"] == "range" for r in created)  # nothing of type range was persisted

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    # Every auto-generated rule must show a real result AND pass — history is "good" by construction.
    failures = []
    for r in created:
        hist = client.get(f"{API}/monitors/{mid}/rules/{r['id']}/history").json()["data"]
        pts = hist["points"]
        assert pts, f"rule {r['name']} should have a live result, not 'No data'"
        if pts[-1]["passed"] is not True:
            failures.append((r["name"], r["type"], r.get("config"), pts[-1]))
    assert not failures, f"auto rules must not false-positive on their own baseline: {failures}"

    # And no incident was opened (suggestions never alert, and nothing actually failed anyway).
    incs = client.get(f"{API}/monitors/{mid}/incidents").json()["data"]
    created_ids = {r["id"] for r in created}
    assert not any(i.get("dq_rule_id") in created_ids for i in incs)


# --------------------------------------------------------------------------------------------------
# 3. Genuine problems are still caught (the calibration is honest, not toothless)
# --------------------------------------------------------------------------------------------------
def test_user_defined_range_rule_still_catches_real_violations(client):
    """We stopped AUTO-creating range rules, but the range rule TYPE still works: a user who sets a
    real bound gets a real failure when the data violates it."""
    mid = _monitor(client)
    rid = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "amount_0_to_50", "type": "range", "table_ref": TABLE, "columns": ["AMOUNT"],
        "state": "enabled", "severity": "critical", "config": {"min_value": 0, "max_value": 50},
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    hist = client.get(f"{API}/monitors/{mid}/rules/{rid}/history").json()["data"]
    assert hist["points"] and hist["points"][-1]["passed"] is False  # AMOUNT far exceeds 50

    # an enabled failing rule opens an incident
    incs = client.get(f"{API}/monitors/{mid}/incidents").json()["data"]
    assert any(i.get("dq_rule_id") == rid for i in incs)


def test_calibrated_ceiling_passes_but_a_too_tight_one_fails(client):
    """REGION really is ~10% null. The AUTO-calibrated ceiling (>10%) passes; a hand-set ceiling
    below reality (5%) fails. Proves the auto rule passes because the bound is honest, not because
    null_rate can't fail."""
    mid = _monitor(client)
    tight = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "region_nulls_max_5pct", "type": "null_rate", "table_ref": TABLE,
        "columns": ["REGION"], "state": "enabled", "severity": "warning",
        "config": {"max_rate": 0.05},
    }).json()["data"]["id"]
    generous = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "region_nulls_max_15pct", "type": "null_rate", "table_ref": TABLE,
        "columns": ["REGION"], "state": "enabled", "severity": "warning",
        "config": {"max_rate": 0.15},
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    def passed(rid):
        pts = client.get(f"{API}/monitors/{mid}/rules/{rid}/history").json()["data"]["points"]
        assert pts
        return pts[-1]["passed"]

    assert passed(tight) is False      # 10% actual > 5% ceiling -> real failure
    assert passed(generous) is True    # 10% actual <= 15% ceiling -> the calibrated shape passes
