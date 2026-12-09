"""SCD2 volume history backfill — the first monitor run seeds ~lookback_days of daily VOLUME points
(two series: `rows/day` = versions effective each day, and `active rows` = rows effective as-of each
day) from the SCD2 effective_from/to columns, so the baseline DQ rules have history and skip the
Learning phase instead of showing ~2 points. Real local SQLite connector, no mocks.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

API = "/api/v1"
LOOKBACK = 30
ACTIVE = "9999-12-31"  # the future sentinel marking an open/active SCD2 row

COLS = [
    {"name": "CUSTOMER_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "NAME", "data_type": "VARCHAR", "nullable": True},
    {"name": "SRC_EFF_START_TMSP", "data_type": "DATE", "nullable": False},
    {"name": "SRC_EFF_END_TMSP", "data_type": "DATE", "nullable": False},
]


def _build_rows():
    """10 baseline rows active since before the window + 2 new active rows per day across the window.
    → new/day = 2 every day; active as-of day D = 10 + 2*(days elapsed) (no closures in-window)."""
    today = datetime.now(UTC).date()
    window_start = today - timedelta(days=LOOKBACK - 1)
    rows, cid = [], 0
    base_day = (window_start - timedelta(days=10)).isoformat()
    for _ in range(10):
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "NAME": f"base{cid}",
                     "SRC_EFF_START_TMSP": base_day, "SRC_EFF_END_TMSP": ACTIVE})
    for i in range(LOOKBACK):
        d = (window_start + timedelta(days=i)).isoformat()
        for _ in range(2):
            cid += 1
            rows.append({"CUSTOMER_ID": cid, "NAME": f"c{cid}",
                         "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})
    return rows, today, window_start


def _coords(rows):
    return {"database": "DW", "schema": "GOLD",
            "tables": {"CUSTOMER_DIM": {"columns": COLS, "rows": rows}}}


def _setup(client, name):
    rows, today, window_start = _build_rows()
    cid = client.post(f"{API}/connections", json={
        "source_type": "local", "name": name, "auth_method": "none", "coordinates": _coords(rows),
    }).json()["data"]["id"]
    table_ref = "DW.GOLD.CUSTOMER_DIM"
    client.put(f"{API}/table-metadata/{table_ref}", json={
        "load_pattern": "scd2",
        "effective_from_column": "SRC_EFF_START_TMSP",
        "effective_to_column": "SRC_EFF_END_TMSP",
        "business_key": ["CUSTOMER_ID"],
        "active_mode": "end_date", "high_date_value": ACTIVE, "open_end_is_null": False,
    })
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cid, "name": name,
        "scope": {"database": "DW", "schema": "GOLD", "tables": ["CUSTOMER_DIM"]},
        "lookback_days": LOOKBACK,
    }).json()["data"]["id"]
    return mid, table_ref, today, window_start


def _metrics(client, mid):
    return {m["name"]: m for m in client.get(f"{API}/metrics?monitor_id={mid}").json()["data"]}


def _by_day(client, metric_id):
    data = client.get(f"{API}/metrics/{metric_id}/observations?limit=500").json()["data"]
    return {o["business_date"]: o["value"] for o in data if o.get("business_date")}


def test_scd2_backfill_seeds_both_volume_series(client):
    mid, table_ref, today, window_start = _setup(client, "dw")

    # First run (profile) seeds the two series from history.
    r = client.post(f"{API}/monitors/{mid}/tables/{table_ref}:profile")
    assert r.status_code == 200, r.text

    metrics = _metrics(client, mid)
    assert "CUSTOMER_DIM rows/day" in metrics
    assert "CUSTOMER_DIM active rows" in metrics

    new_by_day = _by_day(client, metrics["CUSTOMER_DIM rows/day"]["id"])
    act_by_day = _by_day(client, metrics["CUSTOMER_DIM active rows"]["id"])

    # ~30 daily points, not ~2.
    assert len(new_by_day) == LOOKBACK
    assert len(act_by_day) == LOOKBACK
    # "records that came in that day" — exactly 2 every day.
    assert set(new_by_day.values()) == {2.0}
    # "total rows effective on that day" — 10 baseline + 2*(i+1); first day = 12, last day = 70.
    assert act_by_day[window_start.isoformat()] == 12.0
    assert act_by_day[today.isoformat()] == 70.0
    # strictly increasing (full active set only grows here)
    series = [act_by_day[(window_start + timedelta(days=i)).isoformat()] for i in range(LOOKBACK)]
    assert series == sorted(series) and series[0] < series[-1]

    # Baseline is seeded → a fresh run is NOT in the Learning phase.
    run = client.post(f"{API}/metrics/{metrics['CUSTOMER_DIM rows/day']['id']}:run").json()["data"]
    assert run["observations"], run
    assert "learning" not in {o["status"] for o in run["observations"]}

    # The VOLUME *pillar* chart (what the table page shows) now reflects the backfilled history —
    # ~30 days, not 1. (Regression: the backfill used to seed only the metrics engine.) Freshness is
    # intentionally NOT backfilled (a reconstructed lag is misleading without a real load time).
    vol = client.get(f"{API}/monitors/{mid}/tables/{table_ref}/pillars/volume/history").json()["data"]
    assert len(vol["points"]) >= LOOKBACK - 1
    # Volume pillar = total rows as-of the day (all versions), continuous with the live COUNT(*).
    assert vol["points"][-1]["value"] == 70.0
    # The companion "daily load" series (rows/day) is returned first-class on the volume pillar —
    # the frontend charts it as the second volume chart (no fragile metric-name matching).
    assert vol["daily"] is not None and len(vol["daily"]) >= LOOKBACK  # 30 backfilled (+ live runs)
    assert {p["value"] for p in vol["daily"]} == {2.0}  # 2 new rows every day


QCOLS = [
    {"name": "CUSTOMER_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "EMAIL", "data_type": "VARCHAR", "nullable": True},
    {"name": "SRC_EFF_START_TMSP", "data_type": "DATE", "nullable": False},
    {"name": "SRC_EFF_END_TMSP", "data_type": "DATE", "nullable": False},
]


def test_scd2_backfill_quality_and_rules(client):
    # SCD2 table where EMAIL is NULL in exactly 1 of each day's 2 new rows → null_rate(EMAIL)=0.5/day
    # and a not_null(EMAIL) rule violates once/day. Backfill should seed ~30 days of quality + column
    # distribution + rule history in one grouped query each.
    today = datetime.now(UTC).date()
    window_start = today - timedelta(days=LOOKBACK - 1)
    rows, cid = [], 0
    for i in range(LOOKBACK):
        d = (window_start + timedelta(days=i)).isoformat()
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "EMAIL": f"u{cid}@x.com", "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "EMAIL": None, "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})

    cidn = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "qdw", "auth_method": "none",
        "coordinates": {"database": "DW", "schema": "GOLD", "tables": {"CUSTOMER_DIM": {"columns": QCOLS, "rows": rows}}},
    }).json()["data"]["id"]
    table_ref = "DW.GOLD.CUSTOMER_DIM"
    client.put(f"{API}/table-metadata/{table_ref}", json={
        "load_pattern": "scd2", "effective_from_column": "SRC_EFF_START_TMSP",
        "effective_to_column": "SRC_EFF_END_TMSP", "active_mode": "end_date",
        "high_date_value": ACTIVE, "open_end_is_null": False,
    })
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cidn, "name": "q", "scope": {"database": "DW", "schema": "GOLD", "tables": ["CUSTOMER_DIM"]},
        "lookback_days": LOOKBACK,
    }).json()["data"]["id"]
    # A per-row DQ rule (groupable) BEFORE the run, so the backfill picks it up.
    rid = client.post(f"{API}/monitors/{mid}/rules", json={
        "name": "email_not_null", "type": "not_null", "table_ref": table_ref,
        "columns": ["EMAIL"], "config": {"threshold": 0}, "severity": "warning",
    }).json()["data"]["id"]

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    # Quality pillar: ~30 days, not 1.
    q = client.get(f"{API}/monitors/{mid}/tables/{table_ref}/pillars/quality/history").json()["data"]
    assert len(q["points"]) >= LOOKBACK - 1
    assert q["points"][0]["value"] == 87.5  # 4 cols, only EMAIL 50% null → 100*(1-0.5/4)

    # Column distribution: EMAIL null-rate + distinct series over ~30 days.
    ch = client.get(f"{API}/monitors/{mid}/tables/{table_ref}/columns/EMAIL/history").json()["data"]
    nulls = ch["metrics"].get("quality.null_rate", [])
    assert len(nulls) >= LOOKBACK and {round(p["value"], 1) for p in nulls} == {0.5}
    assert len(ch["metrics"].get("quality.distinct_ratio", [])) >= LOOKBACK

    # DQ-rule pass/fail is NOT backfilled: applying a rule to reconstructed history fabricates
    # anachronistic failures (a brand-new monitor must not look broken). The rule gets its result
    # from the live run only — the metric trends above carry the history, not the rule.
    rh = client.get(f"{API}/monitors/{mid}/rules/{rid}/history").json()["data"]
    assert len(rh["points"]) <= 1  # just the live run, not ~30 fabricated daily points
    if rh["points"]:
        assert rh["points"][-1]["passed"] is False  # current data has a null → the live check fails


LOBCOLS = [
    {"name": "CUSTOMER_ID", "data_type": "NUMBER", "nullable": False},
    {"name": "EMAIL", "data_type": "VARCHAR", "nullable": True},           # normal → distinct computed
    {"name": "NOTES", "data_type": "CLOB", "nullable": True},              # type-flagged → distinct skipped
    {"name": "PAYLOAD", "data_type": "VARCHAR", "nullable": True},         # declared small but holds big text
    {"name": "SRC_EFF_START_TMSP", "data_type": "DATE", "nullable": False},
    {"name": "SRC_EFF_END_TMSP", "data_type": "DATE", "nullable": False},
]


def test_scd2_backfill_skips_distinct_on_large_and_binary_columns(client):
    # Golden-rule note: Snowflake VARCHARs are declared at max width regardless of content, so a huge
    # column can look like a plain VARCHAR. COUNT(DISTINCT) on such columns (and on CLOB/BLOB types)
    # is meaningless + costly + unsupported on some engines, so the backfill must skip it — detected
    # by BOTH declared type (NOTES=CLOB) and by sampling the data (PAYLOAD holds >2000-char text).
    today = datetime.now(UTC).date()
    window_start = today - timedelta(days=LOOKBACK - 1)
    big = "x" * 5000  # a document-sized value — over the 2000-char profiler cap
    rows, cid = [], 0
    for i in range(LOOKBACK):
        d = (window_start + timedelta(days=i)).isoformat()
        cid += 1
        rows.append({"CUSTOMER_ID": cid, "EMAIL": f"u{cid}@x.com", "NOTES": big, "PAYLOAD": big,
                     "SRC_EFF_START_TMSP": d, "SRC_EFF_END_TMSP": ACTIVE})

    cidn = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "lobdw", "auth_method": "none",
        "coordinates": {"database": "DW", "schema": "GOLD",
                        "tables": {"CUSTOMER_DIM": {"columns": LOBCOLS, "rows": rows}}},
    }).json()["data"]["id"]
    table_ref = "DW.GOLD.CUSTOMER_DIM"
    client.put(f"{API}/table-metadata/{table_ref}", json={
        "load_pattern": "scd2", "effective_from_column": "SRC_EFF_START_TMSP",
        "effective_to_column": "SRC_EFF_END_TMSP", "active_mode": "end_date",
        "high_date_value": ACTIVE, "open_end_is_null": False,
    })
    mid = client.post(f"{API}/monitors", json={
        "connection_id": cidn, "name": "lob", "scope": {"database": "DW", "schema": "GOLD", "tables": ["CUSTOMER_DIM"]},
        "lookback_days": LOOKBACK,
    }).json()["data"]["id"]

    # Backfill must succeed (not blow up on the large columns) and still seed ~30 quality points.
    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200
    q = client.get(f"{API}/monitors/{mid}/tables/{table_ref}/pillars/quality/history").json()["data"]
    assert len(q["points"]) >= LOOKBACK - 1

    def dist(col):
        ch = client.get(f"{API}/monitors/{mid}/tables/{table_ref}/columns/{col}/history").json()["data"]
        return ch["metrics"].get("quality.null_rate", []), ch["metrics"].get("quality.distinct_ratio", [])

    # Normal column: both null-rate AND distinct-ratio history.
    email_nulls, email_dist = dist("EMAIL")
    assert len(email_nulls) >= LOOKBACK and len(email_dist) >= LOOKBACK
    # CLOB-typed column: null-rate kept, distinct SKIPPED.
    notes_nulls, notes_dist = dist("NOTES")
    assert len(notes_nulls) >= LOOKBACK and notes_dist == []
    # Declared VARCHAR but sampled values are huge: distinct SKIPPED by the data signal.
    payload_nulls, payload_dist = dist("PAYLOAD")
    assert len(payload_nulls) >= LOOKBACK and payload_dist == []


def test_scd2_backfill_runs_on_monitor_run(client):
    # The create flow kicks off a full monitor run (:run), NOT the :profile endpoint — assert the
    # backfill fires on that path too (regression: the hook used to only be on :profile).
    mid, _table_ref, today, _ws = _setup(client, "dw-run")
    r = client.post(f"{API}/monitors/{mid}:run")
    assert r.status_code == 200, r.text
    metrics = _metrics(client, mid)
    assert "CUSTOMER_DIM rows/day" in metrics and "CUSTOMER_DIM active rows" in metrics
    new_by_day = _by_day(client, metrics["CUSTOMER_DIM rows/day"]["id"])
    act_by_day = _by_day(client, metrics["CUSTOMER_DIM active rows"]["id"])
    assert len(new_by_day) == LOOKBACK and len(act_by_day) == LOOKBACK
    assert act_by_day[today.isoformat()] == 70.0


def test_scd2_auto_freshness_from_effective_from(client):
    # No watermark is configured on the monitor, but the table is SCD2 — its effective_from column
    # IS the load timestamp, so freshness should auto-resolve to MAX(effective_from) instead of
    # sitting at "Not configured yet". Real local connector, no mocks.
    mid, table_ref, today, _ws = _setup(client, "dw-fresh")
    # Precondition: the monitor genuinely has no watermark set.
    assert client.get(f"{API}/monitors/{mid}").json()["data"].get("watermark_column") in (None, "")

    assert client.post(f"{API}/monitors/{mid}:run").status_code == 200

    fresh = next(
        p for p in client.get(f"{API}/monitors/{mid}/tables/{table_ref}/pillars").json()["data"]["pillars"]
        if p["pillar"] == "freshness"
    )
    assert fresh["configured"] is True, fresh  # no longer "Not configured yet"
    assert fresh["headline"] != "Not configured yet"
    # Last load = newest effective_from = today (the window ends today). watermark stays unset
    # (auto is per-run, not persisted).
    assert (fresh.get("last_load_at") or "").startswith(today.isoformat())
    assert client.get(f"{API}/monitors/{mid}").json()["data"].get("watermark_column") in (None, "")


def test_scd2_backfill_is_idempotent(client):
    mid, table_ref, _today, _ws = _setup(client, "dw2")
    client.post(f"{API}/monitors/{mid}/tables/{table_ref}:profile")
    client.post(f"{API}/monitors/{mid}/tables/{table_ref}:profile")  # must not double-seed
    metrics = _metrics(client, mid)
    new_by_day = _by_day(client, metrics["CUSTOMER_DIM rows/day"]["id"])
    assert len(new_by_day) == LOOKBACK  # still exactly one point per day
