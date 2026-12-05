"""Custom freshness SQL: table-name substitution (with _VW trim) + begin/end column reading."""

from datetime import datetime, timedelta

from dvp.observability.freshness_sql import (
    base_table_name,
    cadence_label,
    completed_loads,
    infer_cadence_seconds,
    pick_freshness_value,
    render_batch_ids,
    render_freshness_sql,
)


def test_vw_suffix_is_trimmed_to_base_table():
    assert base_table_name("CLAIMS_VW") == "CLAIMS"
    assert base_table_name("claims_vw") == "claims"  # case-insensitive
    assert base_table_name("CLAIMS") == "CLAIMS"  # no suffix → unchanged
    assert base_table_name("POLICY_VW_DETAIL") == "POLICY_VW_DETAIL"  # only a *trailing* _VW


def test_render_substitutes_table_token_with_base_name():
    sql = "SELECT BEGIN_TS, END_TS FROM META.LOAD_CTL WHERE TABLE_NAME = '<table_name>'"
    out = render_freshness_sql(sql, object_name="CLAIMS_VW", schema="GOLD", database="DW")
    assert out == "SELECT BEGIN_TS, END_TS FROM META.LOAD_CTL WHERE TABLE_NAME = 'CLAIMS'"


def test_render_supports_object_and_brace_forms_and_qualifiers():
    sql = "x <object> {table} {schema} <database>"
    out = render_freshness_sql(sql, object_name="CLAIMS_VW", schema="GOLD", database="DW")
    assert out == "x CLAIMS_VW CLAIMS GOLD DW"  # object keeps _VW; table trims it


def test_render_escapes_quotes_and_leaves_unknown_tokens():
    out = render_freshness_sql("'<table_name>' <unknown>", object_name="O'HARA")
    assert out == "'O''HARA' <unknown>"  # single quote escaped; unknown token untouched


def test_pick_reads_end_as_last_load_and_keeps_begin():
    cols = ["BEGIN_TS", "END_TS"]
    row = ["2026-12-04 01:00", "2026-12-04 01:42"]
    last, begin = pick_freshness_value(cols, row, begin_column="BEGIN_TS", end_column="END_TS")
    assert last == "2026-12-04 01:42"  # end = last load
    assert begin == "2026-12-04 01:00"


def test_pick_falls_back_when_end_missing_or_scalar():
    # end column absent → fall back to begin
    last, _ = pick_freshness_value(["BEGIN_TS"], ["t0"], begin_column="BEGIN_TS", end_column="END_TS")
    assert last == "t0"
    # scalar SQL (one unnamed value) → first column
    last, begin = pick_freshness_value(["MAX(END_TS)"], ["t9"], begin_column=None, end_column=None)
    assert last == "t9" and begin is None
    # empty result → nothing
    assert pick_freshness_value(["END_TS"], [], end_column="END_TS") == (None, None)


# ----------------------------- batch-control freshness -----------------------------
def test_render_batch_ids_injects_in_list():
    sql = "SELECT * FROM CTL WHERE INGEST_BATCH_ID IN (<batch_ids>)"
    assert render_batch_ids(sql, [101, 102, 103]) == "SELECT * FROM CTL WHERE INGEST_BATCH_ID IN (101, 102, 103)"
    # string ids get quoted/escaped; empty → NULL (matches nothing)
    assert "'a''b'" in render_batch_ids("IN (<batch_ids>)", ["a'b"])
    assert render_batch_ids("IN (<batch_ids>)", []) == "IN (NULL)"


def test_batch_token_is_flexible_about_case_and_plural():
    from dvp.observability.freshness_sql import has_batch_token

    for tok in ("<batch_ids>", "<batch_id>", "<BATCH_ID>", "{batch_ids}", "{ batch_id }"):
        sql = f"IN ({tok})"
        assert has_batch_token(sql), tok
        assert render_batch_ids(sql, [7, 8]) == "IN (7, 8)", tok
    assert not has_batch_token("IN (SELECT id FROM x)")


def test_completed_loads_keeps_only_C_and_dedups_reruns():
    cols = ["INGEST_BATCH_ID", "BATCH_START_TS", "BATCH_END_TS", "STATUS"]
    rows = [
        [101, "2026-12-04T00:00:00", "2026-12-04T00:30:00", "C"],   # ok
        [102, "2026-12-04T06:00:00", "2026-12-04T06:20:00", "F"],   # failed → dropped
        [102, "2026-12-04T06:30:00", "2026-12-04T06:50:00", "C"],   # rerun of 102 succeeded
        [103, "2026-12-04T12:00:00", "2026-12-04T12:40:00", "R"],   # running → dropped
    ]
    loads = completed_loads(
        rows, cols, batch_column="INGEST_BATCH_ID", begin_column="BATCH_START_TS",
        end_column="BATCH_END_TS", status_column="STATUS", success_value="C",
    )
    # only the two completed batches (101 and the successful rerun of 102), newest-last
    assert [d["batch_id"] for d in loads] == [101, 102]
    assert loads[-1]["end"] == "2026-12-04T06:50:00"  # the C rerun, not the F attempt


def test_infer_cadence_from_six_hourly_history_is_robust_to_a_miss():
    base = datetime(2026, 12, 1, 0, 0, 0)
    # loads every 6h, with one missed slot (a 12h gap) — median should still read ~6h
    offsets_h = [0, 6, 12, 18, 30, 36, 42]  # the 18→30 gap is a miss
    ends = [base + timedelta(hours=h) for h in offsets_h]
    cad = infer_cadence_seconds(ends)
    assert cad is not None and abs(cad - 6 * 3600) < 1  # median gap = 6h exactly
    assert cadence_label(cad) == "every ~6h"
    assert cadence_label(24 * 3600) == "every ~24h"
    assert cadence_label(48 * 3600) == "every ~2d"
    assert infer_cadence_seconds([base]) is None  # need >=2 points
