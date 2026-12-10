"""A truncate-&-reload table that REUSES SCD2 columns must not be misclassified as SCD2.

Real-world case (custom ETL tool): a dimension and a lookup table both carry SRC_EFF_START_DATE /
SRC_EFF_END_DATE, but the lookup is truncated and reloaded each run, so every row shares ONE
effective-from value and nothing is ever superseded. Schema alone can't tell them apart — both have
the SCD2 columns — so the detector now runs a cheap data probe (one aggregate per SCD2-looking
table) and corrects the verdict. Real local SQLite connector + metadata DB, no mocks.
"""

from __future__ import annotations

from dvp.observability.service import MonitorService
from dvp.services.connections import ConnectionService
from dvp.services.load_type_detector import LoadTypeDetectorService
from dvp.services.table_metadata import build_scd2_probe_sql, scd2_probe_verdict

ACTIVE = "9999-12-31"

# Two tables, identical SCD2-shaped columns, loaded very differently.
SCD2_COLS = [
    {"name": "ID", "data_type": "NUMBER", "nullable": False},
    {"name": "NAME", "data_type": "VARCHAR", "nullable": True},
    {"name": "SRC_EFF_START_DATE", "data_type": "DATE", "nullable": False},
    {"name": "SRC_EFF_END_DATE", "data_type": "DATE", "nullable": False},
]

# Genuine SCD2: many distinct start dates AND superseded (closed) rows.
CUSTOMER_ROWS = [
    {"ID": 1, "NAME": "ACME v1", "SRC_EFF_START_DATE": "2026-01-01", "SRC_EFF_END_DATE": "2026-06-01"},
    {"ID": 1, "NAME": "ACME v2", "SRC_EFF_START_DATE": "2026-06-01", "SRC_EFF_END_DATE": ACTIVE},
    {"ID": 2, "NAME": "Globex", "SRC_EFF_START_DATE": "2026-02-01", "SRC_EFF_END_DATE": "2026-09-01"},
    {"ID": 2, "NAME": "Globex 2", "SRC_EFF_START_DATE": "2026-09-01", "SRC_EFF_END_DATE": ACTIVE},
    {"ID": 3, "NAME": "Initech", "SRC_EFF_START_DATE": "2026-03-01", "SRC_EFF_END_DATE": ACTIVE},
]

# Truncate & reload wearing SCD2 columns: ALL rows carry the one load's start date, all open.
PRODUCT_ROWS = [
    {"ID": i, "NAME": f"p{i}", "SRC_EFF_START_DATE": "2026-12-01", "SRC_EFF_END_DATE": ACTIVE}
    for i in range(1, 9)
]

COORDS = {
    "database": "DW", "schema": "GOLD",
    "tables": {
        "CUSTOMER_DIM": {"columns": SCD2_COLS, "rows": CUSTOMER_ROWS},
        "PRODUCT_LOOKUP": {"columns": SCD2_COLS, "rows": PRODUCT_ROWS},
    },
}


# ----------------------------- pure: SQL builder + decision -----------------------------
def test_build_probe_sql_counts_distinct_from_and_superseded():
    sm = {"effective_from_column": "SRC_EFF_START_DATE", "effective_to_column": "SRC_EFF_END_DATE",
          "active_mode": "end_date", "high_date_value": ACTIVE, "open_end_is_null": True}
    sql = build_scd2_probe_sql('"CUSTOMER_DIM"', sm)
    assert "COUNT(*)" in sql
    assert 'COUNT(DISTINCT "SRC_EFF_START_DATE")' in sql
    assert "SUM(CASE WHEN NOT" in sql and "SRC_EFF_END_DATE" in sql  # superseded count
    assert sql.endswith('FROM "CUSTOMER_DIM"')


def test_build_probe_sql_needs_an_effective_from_column():
    assert build_scd2_probe_sql('"T"', {"effective_to_column": "X"}) is None


def test_verdict_single_load_is_full_snapshot():
    # 8 rows, one distinct start date, nothing superseded -> truncate & reload.
    pattern, reason = scd2_probe_verdict(8, 1, 0)
    assert pattern == "full_snapshot" and "single" in reason


def test_verdict_versioned_history_is_scd2():
    pattern, _ = scd2_probe_verdict(5, 4, 2)   # many dates, some closed
    assert pattern == "scd2"
    pattern2, _ = scd2_probe_verdict(5, 1, 3)  # one date BUT rows were superseded -> still history
    assert pattern2 == "scd2"


def test_verdict_too_few_rows_keeps_schema_verdict():
    assert scd2_probe_verdict(1, 1, 0)[0] == "scd2"   # a single row proves nothing
    assert scd2_probe_verdict(0, 0, None)[0] == "scd2"  # empty table (e.g. schema-only detection)


def test_verdict_single_date_no_end_column_still_full_snapshot():
    # No effective-to column -> superseded unknown (None); a single start date alone is enough.
    assert scd2_probe_verdict(50, 1, None)[0] == "full_snapshot"


# ----------------------------- end-to-end: detection corrects the verdict -----------------------------
def _setup(container, ctx):
    cid = ConnectionService(container.metadata, container.secrets).create(
        ctx, source_type="local", name="dw", coordinates=COORDS, auth_method="none",
    )["id"]
    mon = MonitorService(container.metadata).create(
        ctx, connection_id=cid, name="dims",
        scope={"database": "DW", "schema": "GOLD", "tables": ["CUSTOMER_DIM", "PRODUCT_LOOKUP"]},
    )
    return LoadTypeDetectorService(container.metadata, container.secrets), mon["id"]


def _by_table(results):
    return {r["table_ref"]: r for r in results}


def test_sync_detect_corrects_truncate_reload_but_keeps_real_scd2(container, ctx):
    svc, mid = _setup(container, ctx)
    out = svc.detect(ctx, mid)
    tbl = _by_table(out["results"])

    # Genuine SCD2 stays SCD2 — the data confirms it (many start dates, some superseded).
    cust = tbl["CUSTOMER_DIM"]
    assert cust["load_type"] == "scd2" and cust["load_pattern"] == "scd2"
    assert cust["data_probe"]["distinct_effective_from"] >= 2
    assert cust["data_probe"]["superseded_rows"] >= 1
    assert cust["data_probe"]["load_pattern"] == "scd2"

    # Truncate & reload is CORRECTED to full_reload despite identical SCD2 columns.
    prod = tbl["PRODUCT_LOOKUP"]
    assert prod["load_type"] == "full_reload" and prod["load_pattern"] == "full_snapshot"
    assert prod["data_probe"]["distinct_effective_from"] == 1
    assert prod["data_probe"]["superseded_rows"] == 0
    assert "single load" in prod["reason"]
    # SCD2 remains the top alternative (advisory — the user can override).
    assert prod["alternatives"][0]["load_type"] == "scd2"


def test_streaming_run_detection_also_corrects_the_verdict(container, ctx):
    svc, mid = _setup(container, ctx)
    run = svc.start_for_monitor(ctx, mid)
    svc.run_detection(ctx, run["id"])
    done = svc.get(ctx, run["id"])

    assert done["status"] == "done"
    tbl = _by_table(done["results"])
    assert tbl["CUSTOMER_DIM"]["load_type"] == "scd2"
    assert tbl["PRODUCT_LOOKUP"]["load_type"] == "full_reload"
    # no probe failures were swallowed
    assert not any(w["code"] == "scd2_probe_failed" for w in done["warnings"])
