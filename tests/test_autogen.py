from dvp.observability.autogen import ColumnProfile, TableProfile, generate_rules


def _profile():
    return TableProfile(
        table="ORDERS",
        row_count=1000,
        load_ts_column="LOADED_AT",
        detected_key=["ORDER_ID"],
        columns=[
            ColumnProfile(name="ORDER_ID", data_type="NUMERIC", null_rate=0.0, is_key_candidate=True),
            ColumnProfile(name="EMAIL", data_type="STRING", null_rate=0.03, looks_like_email=True),
            ColumnProfile(name="AMOUNT", data_type="NUMERIC", null_rate=0.0, min_value=0, max_value=5000),
        ],
    )


def test_levels_are_cumulative():
    p = _profile()
    l1 = {r["name"] for r in generate_rules(p, 1)}
    l2 = {r["name"] for r in generate_rules(p, 2)}
    l3 = {r["name"] for r in generate_rules(p, 3)}
    assert l1 <= l2 <= l3
    assert len(l3) > len(l2) > len(l1)


def test_level1_is_essential_only():
    names = {r["name"] for r in generate_rules(_profile(), 1)}
    assert "row_count_positive" in names
    assert "not_null__ORDER_ID" in names  # key column — non-null is structurally expected
    assert "freshness__LOADED_AT" in names
    # AMOUNT is 0-null in the sample but NOT a key — we must NOT assert strict not_null on it,
    # because the sample can't prove the full column is never-null (that would be a wrong rule).
    assert "not_null__AMOUNT" not in names
    assert not any(n.startswith("range__") for n in names)


def test_no_auto_range_rules_at_any_level():
    # A min/max learned from a sample false-positives on the full data, so we never auto-create it.
    for level in (1, 2, 3):
        names = {r["name"] for r in generate_rules(_profile(), level)}
        assert not any(n.startswith("range__") for n in names)
        assert not any(r["type"] == "range" for r in generate_rules(_profile(), level))


def test_level2_adds_unique_and_tolerant_null_rate():
    rules = generate_rules(_profile(), 2)
    names = {r["name"] for r in rules}
    assert "unique__key" in names
    # null_rate threshold is data-derived and leaves headroom so the observed baseline PASSES
    # (observed 0.03 + margin). History is treated as good.
    nr = next(r for r in rules if r["name"] == "null_rate__EMAIL")
    assert nr["config"]["max_rate"] > 0.03
    assert nr["config"]["max_rate"] <= 0.06
    # a 0-null, non-key column gets a TOLERANT null_rate ceiling (not a strict not_null)
    amt = next(r for r in rules if r["name"] == "null_rate__AMOUNT")
    assert 0.0 < amt["config"]["max_rate"] <= 0.05


def test_null_rate_threshold_never_below_observed():
    # "Treat history as good": for any observed null rate, the generated ceiling is >= observed,
    # so the data the rule was learned from always passes.
    for observed in (0.0, 0.01, 0.1, 0.4, 0.9):
        p = TableProfile(table="T", row_count=1000, columns=[
            ColumnProfile(name="C", data_type="STRING", null_rate=observed)])
        nr = next(r for r in generate_rules(p, 2) if r["name"] == "null_rate__C")
        assert nr["config"]["max_rate"] >= observed


def test_level3_adds_email_regex():
    names = {r["name"] for r in generate_rules(_profile(), 3)}
    assert "regex_email__EMAIL" in names


def test_generated_rules_are_suggested_with_confidence():
    for r in generate_rules(_profile(), 3):
        assert r["state"] == "suggested"
        assert r["confidence"] is not None
