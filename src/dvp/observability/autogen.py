"""Three-level DQ rule auto-generation (docs/design/04 §3.4).

Given a column profile, propose rules calibrated to the observed data. Levels are
cumulative: 1=Essential, 2=Standard, 3=Comprehensive. Generated rules are returned
as `suggested` specs with a confidence; a human accepts them before they raise
incidents. This module is pure (profile in → rule specs out) so it is trivially
unit-testable without a warehouse.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from dvp.observability.rules import RuleType


@dataclass
class ColumnProfile:
    name: str
    data_type: str  # canonical: NUMERIC | STRING | DATE | TIMESTAMP | BOOLEAN
    null_rate: float = 0.0
    distinct_ratio: float = 0.0  # distinct / rows
    min_value: float | None = None
    max_value: float | None = None
    is_key_candidate: bool = False
    looks_like_email: bool = False


@dataclass
class TableProfile:
    table: str
    row_count: int
    columns: list[ColumnProfile] = field(default_factory=list)
    load_ts_column: str | None = None
    detected_key: list[str] = field(default_factory=list)


def generate_rules(profile: TableProfile, level: int, *, null_margin: float = 0.02) -> list[dict]:
    if level not in (1, 2, 3):
        raise ValueError("level must be 1, 2, or 3")

    specs: list[dict] = []

    # ---- Level 1: Essential ----
    specs.append(
        _spec(
            RuleType.ROW_COUNT, name="row_count_positive", config={"min_rows": 1}, confidence=0.99
        )
    )
    # `not_null` is a STRICT rule (zero nulls tolerated). The profile is built from a SAMPLE, so a
    # 0-null sample does NOT prove the full column is never-null — asserting not_null on an ordinary
    # column would false-positive the instant the full/future data holds a single null. Only assert
    # it where non-null is structurally expected: key columns (unique identifiers). Every other
    # column instead gets a TOLERANT null_rate rule at Level 2, calibrated so the observed baseline
    # passes. This keeps us from shipping a wrong DQ rule.
    key_cols = set(profile.detected_key)
    for col in profile.columns:
        if col.null_rate == 0.0 and (col.is_key_candidate or col.name in key_cols):
            specs.append(
                _spec(
                    RuleType.NOT_NULL,
                    name=f"not_null__{col.name}",
                    columns=[col.name],
                    confidence=0.95,
                )
            )
    if profile.load_ts_column:
        specs.append(
            _spec(
                RuleType.FRESHNESS,
                name=f"freshness__{profile.load_ts_column}",
                columns=[profile.load_ts_column],
                config={"max_age_hours": 24},
                confidence=0.8,
            )
        )
    if level == 1:
        return specs

    # ---- Level 2: Standard ----
    for col in profile.columns:
        # null_rate — calibrated so the observed baseline PASSES (the recent history is treated as
        # "good" unless a human says otherwise). The rate comes from a sample, so widen generously:
        # allow the observed rate plus the LARGER of an absolute margin and 50% relative headroom.
        # A 0-null (non-key) column still gets a small tolerant ceiling, so a rare future null does
        # not flag while a genuine surge in nulls does. Key columns already got a strict not_null at
        # Level 1, so they are skipped here (exactly one null-related rule per column).
        is_key = col.is_key_candidate or col.name in key_cols
        if col.null_rate < 1.0 and not is_key:
            threshold = round(min(1.0, col.null_rate + max(null_margin, col.null_rate * 0.5)), 4)
            specs.append(
                _spec(
                    RuleType.NULL_RATE,
                    name=f"null_rate__{col.name}",
                    columns=[col.name],
                    config={"max_rate": threshold},
                    confidence=0.7,
                )
            )
        # NOTE: no auto `range` rule. A min/max learned from a sample is almost guaranteed to
        # false-positive on the full/future data — a sample never captures the true extremes, so the
        # bounds are too tight and normal values fall outside. That is a WRONG DQ rule. A numeric
        # range is a business constraint; the user adds it explicitly from the rules panel when they
        # have a real bound (e.g. age 0-120, pct 0-100).
    if profile.detected_key:
        specs.append(
            _spec(
                RuleType.UNIQUE,
                name="unique__key",
                columns=profile.detected_key,
                config={},
                scope="full",
                confidence=0.75,
            )
        )
    if level == 2:
        return specs

    # ---- Level 3: Comprehensive ----
    for col in profile.columns:
        if col.looks_like_email:
            specs.append(
                _spec(
                    RuleType.REGEX,
                    name=f"regex_email__{col.name}",
                    columns=[col.name],
                    config={"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
                    confidence=0.6,
                )
            )
    return specs


def _spec(
    rule_type: RuleType,
    *,
    name: str,
    columns: list[str] | None = None,
    config: dict | None = None,
    scope: str = "incremental",
    confidence: float = 0.5,
) -> dict:
    return {
        "name": name,
        "type": rule_type.value,
        "columns": columns or [],
        "config": config or {},
        "severity": "warning",
        "scope": scope,
        "state": "suggested",
        "confidence": confidence,
    }
