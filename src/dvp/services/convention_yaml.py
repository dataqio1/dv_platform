"""Declarative YAML front door for customer ETL-tool conventions (CDC Type-2).

A customer fills in the shipped template (`CDC_TYPE2_TEMPLATE_YAML`) and uploads the result to create
a new ETL tool. The upload becomes a group-scoped `metadata_convention` row (tenant DATA), never
shipped code — so platform deploys never touch a customer's customizations.

This module is PURE (no I/O, no DB, no app): `validate_convention_yaml` parses + validates with
`yaml.safe_load` only (no code execution) against the fixed role vocabulary and the SCD2 schema, and
returns exactly the shape `MetadataConventionService.create(name=, roles=, scd2=)` expects.
`convention_to_yaml` is the inverse, for the download round-trip.
"""

from __future__ import annotations

import yaml

from dvp.core.errors import ValidationError
from dvp.services.table_metadata import METADATA_ROLES, _SCD2_CONFIG_KEYS

# Oversized / yaml-bomb guard — enforced by the endpoint before parsing. A convention is a handful of
# short strings; 256 KiB is enormous headroom while bounding the parse.
MAX_YAML_BYTES = 256 * 1024

# The 7 roles the CDC Type-2 template leads with (a subset of METADATA_ROLES). Any of the full
# METADATA_ROLES vocabulary is accepted on upload; these are what the template documents.
CDC_TYPE2_ROLES = (
    "surrogate_key", "business_key", "effective_from", "effective_to",
    "current_flag", "version", "record_hash",
)

_ACTIVE_MODES = ("end_date", "flag")

CDC_TYPE2_TEMPLATE_YAML = """\
# ─────────────────────────────────────────────────────────────────────────────
# ETL tool — CDC Type-2 (SCD2) convention
#
# Fill this in for YOUR ETL tool and upload it in Admin → ETL Tools. It tells the
# platform which columns your pipeline stamps into every table, so observability,
# freshness and SCD2 integrity checks work without per-table setup.
#
# This file is YOUR data: it is stored against your group and is never overwritten
# by a platform upgrade. Roles are fixed; the column names on the right are yours.
# ─────────────────────────────────────────────────────────────────────────────

# A friendly, unique name shown in the ETL-tool dropdown.
name: My ETL Tool

# role: your column name.  Map the 7 CDC Type-2 roles your tool maintains.
# Omit (or delete) any role your tool does not stamp — only mapped roles are used.
roles:
  surrogate_key: SK_ID          # unique surrogate/row key per version
  business_key:  CUSTOMER_ID     # the natural key the versions belong to
  effective_from: EFF_FROM_DT    # when this version became effective
  effective_to:  EFF_TO_DT       # when it stopped being effective (open = sentinel/NULL)
  current_flag:  IS_CURRENT      # flag marking the active version
  version:       VERSION_NO      # monotonically increasing version per business key
  record_hash:   ROW_HASH        # change-detection checksum
  # Other audit roles are also allowed, e.g.:
  # loaded_at:   DW_LOAD_TS
  # batch_id:    DW_BATCH_ID
  # source_system: SRC_SYSTEM

# How an ACTIVE (open) version is identified. Choose ONE mode:
scd2:
  active_mode: end_date          # end_date | flag
  # --- when active_mode: end_date ---
  high_date_value: "9999-12-31"  # the max-future sentinel in effective_to (requires effective_to)
  open_end_is_null: true         # also treat a NULL effective_to as open
  # --- when active_mode: flag ---
  # current_flag_value: "Y"      # value current_flag holds for the active version (requires current_flag)

# OPTIONAL — control-table freshness. Use this when the load time lives in a SEPARATE control table,
# not on the data table. Everything here is YOUR tool's data (no platform code changes): the SQL,
# the column names, the success value, the sentinel ids. `batch_control` keys the lookup by BATCH ID
# (map the `batch_id` role above, e.g. INGEST_BATCH_ID): the engine reads the table's batch ids,
# injects them into <batch_ids>, runs your SQL, keeps rows where status = success_value, and derives
# last-load (newest end) + load cadence (every ~6h / daily) from the completed-batch history.
# freshness:
#   source: batch_control
#   begin_column: BATCH_START_TS      # columns in YOUR sql's result
#   end_column: BATCH_END_TS
#   status_column: STATUS
#   success_value: C                  # anything else = failed/in-flight → ignored
#   min_batch_id: 1                   # ignore any batch id below this (sentinels: -2, -1, 0)
#   ignore_batch_ids: [-2]            # (or list exact sentinel ids to skip)
#   sql: |
#     SELECT INGEST_BATCH_ID, BATCH_START_TS, BATCH_END_TS, STATUS
#     FROM ETL_META.BATCH_CONTROL
#     WHERE INGEST_BATCH_ID IN (<batch_ids>)
"""


def _require_mapping(obj: object, what: str) -> dict:
    if not isinstance(obj, dict):
        raise ValidationError(f"{what} must be a mapping (key: value pairs)",
                              details={"got": type(obj).__name__})
    return obj


def validate_convention_yaml(text: str) -> dict:
    """Parse + validate an uploaded ETL-tool YAML into ``{name, roles, scd2}`` (create()'s shape).

    Pure and strict: `yaml.safe_load` only (no code execution), fixed role vocabulary, SCD2 schema
    with mode/role coherence. Raises `ValidationError` (→ HTTP 400) with actionable `details` on any
    problem; never returns a half-valid dict.
    """
    if not (text or "").strip():
        raise ValidationError("the uploaded file is empty")
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValidationError("could not parse the file as YAML", details={"error": str(e)}) from e
    root = _require_mapping(parsed, "the file")

    name = root.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("the ETL tool needs a non-empty `name`")

    roles_in = _require_mapping(root.get("roles") or {}, "`roles`")
    allowed = set(METADATA_ROLES)
    roles: dict[str, str] = {}
    for role, col in roles_in.items():
        if role not in allowed:
            raise ValidationError(
                f"unknown role `{role}`",
                details={"role": role, "allowed": sorted(allowed)},
            )
        if col is None or (isinstance(col, str) and not col.strip()):
            continue  # a blank column means "my tool doesn't stamp this role" — drop it
        if not isinstance(col, str):
            raise ValidationError(
                f"role `{role}` must map to a column NAME (string), not {type(col).__name__}",
                details={"role": role},
            )
        roles[role] = col.strip()
    if not roles:
        raise ValidationError("map at least one role → column")

    scd2 = _validate_scd2(root.get("scd2"), roles)
    freshness = _validate_freshness(root.get("freshness"))
    return {"name": name.strip(), "roles": roles, "scd2": scd2, "freshness": freshness}


# Control-table freshness config — all of it is tool data (declared in the YAML), so the engine
# stays generic. `batch_control` reads load times from a control table keyed by BATCH ID; the older
# shape (begin/end only, SQL entered per monitor) keys by table name.
_FRESHNESS_STR_KEYS = (
    "source", "sql", "batch_id_column", "begin_column", "end_column", "status_column",
)
_FRESHNESS_KEYS = (*_FRESHNESS_STR_KEYS, "success_value", "ignore_batch_ids", "min_batch_id")
_FRESHNESS_SOURCES = ("batch_control", "custom_sql")


def _validate_freshness(raw: object) -> dict | None:
    """Optional control-table freshness, fully declarative so no tool logic is hardcoded:
    `source`, the control-table `sql` (with <batch_ids>), the begin/end/status/batch-id COLUMN
    names, the `success_value` (e.g. C) and any sentinel `ignore_batch_ids` (e.g. [-2])."""
    if raw is None:
        return None
    cfg = _require_mapping(raw, "`freshness`")
    unknown = [k for k in cfg if k not in _FRESHNESS_KEYS]
    if unknown:
        raise ValidationError(
            "unknown freshness setting(s): " + ", ".join(sorted(unknown)),
            details={"unknown": sorted(unknown), "allowed": sorted(_FRESHNESS_KEYS)},
        )
    out: dict = {}
    for key in _FRESHNESS_STR_KEYS:
        val = cfg.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if not isinstance(val, str):
            raise ValidationError(f"freshness.{key} must be a string")
        out[key] = val.strip()
    if "source" in out and out["source"] not in _FRESHNESS_SOURCES:
        raise ValidationError(
            f"freshness.source must be one of {list(_FRESHNESS_SOURCES)}",
            details={"source": out["source"]},
        )
    if cfg.get("success_value") is not None:
        out["success_value"] = str(cfg["success_value"]).strip()
    if cfg.get("ignore_batch_ids") is not None:
        ids = cfg["ignore_batch_ids"]
        if not isinstance(ids, list):
            raise ValidationError("freshness.ignore_batch_ids must be a list")
        out["ignore_batch_ids"] = ids
    if cfg.get("min_batch_id") is not None:
        mn = cfg["min_batch_id"]
        if isinstance(mn, bool) or not isinstance(mn, int):
            raise ValidationError("freshness.min_batch_id must be an integer (e.g. 1)")
        out["min_batch_id"] = mn
    if out.get("source") == "batch_control" and not out.get("sql"):
        raise ValidationError("freshness.source `batch_control` needs a `sql` to read the control table")
    return out or None


def _validate_scd2(raw: object, roles: dict[str, str]) -> dict | None:
    """Validate the optional SCD2 active-definition block against the canonical knobs and check
    mode/role coherence. Returns the cleaned dict, or None when no scd2 block was supplied."""
    if raw is None:
        return None
    cfg = _require_mapping(raw, "`scd2`")
    allowed = set(_SCD2_CONFIG_KEYS)
    unknown = [k for k in cfg if k not in allowed]
    if unknown:
        raise ValidationError(
            "unknown scd2 setting(s): " + ", ".join(sorted(unknown)),
            details={"unknown": sorted(unknown), "allowed": sorted(allowed)},
        )
    mode = cfg.get("active_mode")
    if mode is not None and mode not in _ACTIVE_MODES:
        raise ValidationError(
            f"scd2.active_mode must be one of {list(_ACTIVE_MODES)}",
            details={"active_mode": mode},
        )
    # Mode/role coherence: the chosen mode needs the role that expresses it.
    if mode == "flag" and "current_flag" not in roles:
        raise ValidationError("scd2.active_mode `flag` needs a `current_flag` role mapped")
    if mode == "end_date" and "effective_to" not in roles:
        raise ValidationError("scd2.active_mode `end_date` needs an `effective_to` role mapped")
    return {k: v for k, v in cfg.items() if v is not None} or None


def convention_to_yaml(conv: dict) -> str:
    """Render a stored/preset convention back to YAML for the edit-and-reupload round-trip."""
    doc = {"name": conv.get("name", "")}
    if conv.get("roles"):
        doc["roles"] = dict(conv["roles"])
    if conv.get("scd2"):
        doc["scd2"] = dict(conv["scd2"])
    if conv.get("freshness"):
        doc["freshness"] = dict(conv["freshness"])
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)
