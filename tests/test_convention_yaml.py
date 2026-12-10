"""Declarative YAML upload for customer ETL-tool (CDC Type-2) conventions.

Unit coverage of the pure validator/renderer plus API coverage of the upload/template/download
endpoints through the real app (TestClient → service → store), proving the uploaded tool lands as a
group-scoped row (tenant data), round-trips, and is rejected cleanly on bad input.
"""

from __future__ import annotations

import pytest

from dvp.core.errors import ValidationError
from dvp.services.convention_yaml import (
    CDC_TYPE2_TEMPLATE_YAML,
    convention_to_yaml,
    validate_convention_yaml,
)
from dvp.services.table_metadata import METADATA_ROLES, metadata_presets

API = "/api/v1"


# ----------------------------- role vocabulary -----------------------------
def test_cdc_type2_roles_in_vocabulary():
    for role in ("surrogate_key", "version", "business_key"):
        assert role in METADATA_ROLES
        assert role in metadata_presets()["roles"]


def test_freshness_block_parses_and_round_trips():
    y = """
name: IDMC-CDC
roles:
  effective_from: EFF_FROM
  effective_to: EFF_TO
freshness:
  begin_column: BATCH_START_TS
  end_column: BATCH_END_TS
"""
    parsed = validate_convention_yaml(y)
    assert parsed["freshness"] == {"begin_column": "BATCH_START_TS", "end_column": "BATCH_END_TS"}
    assert "end_column: BATCH_END_TS" in convention_to_yaml(parsed)  # round-trips into the download


def test_freshness_block_is_optional_and_rejects_unknown_keys():
    assert validate_convention_yaml("name: T\nroles:\n  updated_at: TS\n")["freshness"] is None
    with pytest.raises(ValidationError):
        validate_convention_yaml("name: T\nroles:\n  updated_at: TS\nfreshness:\n  bogus: X\n")


# ----------------------------- pure validator -----------------------------
def test_template_itself_validates_and_round_trips():
    v = validate_convention_yaml(CDC_TYPE2_TEMPLATE_YAML)
    assert v["name"] == "My ETL Tool"
    # all 7 CDC Type-2 roles present
    assert set(v["roles"]) == {
        "surrogate_key", "business_key", "effective_from", "effective_to",
        "current_flag", "version", "record_hash",
    }
    assert v["scd2"]["active_mode"] == "end_date"
    # re-rendering and re-parsing is stable
    assert validate_convention_yaml(convention_to_yaml(v)) == v


def test_blank_columns_are_dropped_not_errors():
    v = validate_convention_yaml("name: T\nroles:\n  surrogate_key: SK\n  version: ''\n")
    assert v["roles"] == {"surrogate_key": "SK"}


@pytest.mark.parametrize(
    "text, needle",
    [
        ("", "empty"),
        ("   \n  ", "empty"),
        ("[1,2,3]", "must be a mapping"),
        ("name: : :\n  - bad", "could not parse"),
        ("roles:\n  version: V", "non-empty `name`"),
        ("name: T\nroles: {}", "at least one role"),
        ("name: T\nroles:\n  bogus: C", "unknown role"),
        ("name: T\nroles:\n  version: 123", "column NAME"),
        ("name: T\nroles:\n  current_flag: F\nscd2:\n  active_mode: end_date", "needs an `effective_to`"),
        ("name: T\nroles:\n  effective_to: E\nscd2:\n  active_mode: flag", "needs a `current_flag`"),
        ("name: T\nroles:\n  version: V\nscd2:\n  active_mode: sideways", "active_mode must be"),
        ("name: T\nroles:\n  version: V\nscd2:\n  nope: 1", "unknown scd2 setting"),
    ],
)
def test_invalid_yaml_rejected(text, needle):
    with pytest.raises(ValidationError) as ei:
        validate_convention_yaml(text)
    assert needle in str(ei.value)


def test_safe_load_blocks_python_object_tags():
    # Must never execute/deserialize arbitrary Python — safe_load rejects the tag.
    with pytest.raises(ValidationError):
        validate_convention_yaml('!!python/object/apply:os.system ["echo pwned"]')


# ----------------------------- API round-trip -----------------------------
def test_upload_creates_group_scoped_tool_and_round_trips(client):
    # 1. the shipped template downloads
    tmpl = client.get(f"{API}/metadata-conventions/template")
    assert tmpl.status_code == 200 and "roles:" in tmpl.text

    # 2. a filled YAML uploads → 201, becomes a group row (not a sys: preset)
    yaml_text = (
        "name: Acme CDC\n"
        "roles:\n"
        "  surrogate_key: SK_ID\n"
        "  business_key: CUSTOMER_ID\n"
        "  effective_from: EFF_FROM\n"
        "  effective_to: EFF_TO\n"
        "  current_flag: IS_CURRENT\n"
        "  version: VER\n"
        "  record_hash: ROW_HASH\n"
        "scd2:\n"
        "  active_mode: end_date\n"
        "  high_date_value: '9999-12-31'\n"
        "  open_end_is_null: true\n"
    )
    up = client.post(f"{API}/metadata-conventions/upload", content=yaml_text.encode())
    assert up.status_code == 201, up.text
    created = up.json()["data"]
    assert created["name"] == "Acme CDC"
    assert not created["id"].startswith("sys:")  # tenant data, not shipped code
    assert created["roles"]["business_key"] == "CUSTOMER_ID"

    # 3. it appears in the library
    lst = client.get(f"{API}/metadata-conventions").json()["data"]
    assert any(c["id"] == created["id"] and c["name"] == "Acme CDC" for c in lst)

    # 4. it exports back to YAML and re-validates identically
    dl = client.get(f"{API}/metadata-conventions/{created['id']}/yaml")
    assert dl.status_code == 200
    reparsed = validate_convention_yaml(dl.text)
    assert reparsed["roles"] == created["roles"]


def test_edit_a_yaml_created_tool_shows_and_saves_its_yaml(client):
    """The exact flow a customer hits: define a tool from YAML, then EDIT it. The tool's YAML must
    be fetchable again (so the UI can repopulate the editor), and saving edited YAML must update the
    SAME tool (validate → PUT) — including the freshness block — not create a duplicate."""
    yaml_text = (
        "name: DEF Loader\n"
        "roles:\n"
        "  effective_from: SRC_EFF_START_DATE\n"
        "  effective_to: SRC_EFF_END_DATE\n"
        "  batch_id: BATCH_ID\n"
        "freshness:\n"
        "  begin_column: BATCH_START_TS\n"
        "  end_column: BATCH_END_TS\n"
    )
    created = client.post(f"{API}/metadata-conventions/upload", content=yaml_text.encode()).json()["data"]
    cid = created["id"]

    # Edit → the UI re-fetches the tool's YAML. It must come back and carry what the customer gave.
    dl = client.get(f"{API}/metadata-conventions/{cid}/yaml")
    assert dl.status_code == 200
    assert "SRC_EFF_START_DATE" in dl.text and "BATCH_END_TS" in dl.text

    # Customer tweaks the YAML (rename a column + the tool), validates, saves to the SAME id.
    edited_yaml = dl.text.replace("BATCH_ID", "LOAD_BATCH_ID").replace("DEF Loader", "DEF Loader v2")
    parsed = client.post(f"{API}/metadata-conventions/validate", json={"yaml": edited_yaml}).json()["data"]
    saved = client.put(f"{API}/metadata-conventions/{cid}", json={
        "name": parsed["name"], "roles": parsed["roles"],
        "scd2": parsed["scd2"], "freshness": parsed["freshness"],
    }).json()["data"]

    # Same tool, updated in place — not a new one.
    assert saved["id"] == cid
    assert saved["name"] == "DEF Loader v2"
    assert saved["roles"]["batch_id"] == "LOAD_BATCH_ID"
    assert saved["freshness"] == {"begin_column": "BATCH_START_TS", "end_column": "BATCH_END_TS"}
    # exactly one custom tool with this id exists (no duplicate created by the save)
    lst = client.get(f"{API}/metadata-conventions").json()["data"]
    assert sum(1 for c in lst if c["id"] == cid) == 1
    assert not any(c["name"] == "DEF Loader" for c in lst)  # old name is gone, not duplicated


def test_upload_rejects_bad_yaml_with_helpful_detail(client):
    r = client.post(
        f"{API}/metadata-conventions/upload",
        content=b"name: T\nroles:\n  not_a_role: C\n",
    )
    assert r.status_code == 422  # platform maps ValidationError → 422
    assert "unknown role" in r.text


def test_template_route_not_captured_by_conv_id_param(client):
    # /template must hit the literal route, not GET /{conv_id} (which would 404 "not found").
    r = client.get(f"{API}/metadata-conventions/template")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-yaml")
