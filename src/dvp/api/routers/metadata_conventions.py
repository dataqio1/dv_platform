from __future__ import annotations

from fastapi import APIRouter, Request, Response, status

from dvp.api.deps import ContainerDep, ContextDep
from dvp.api.schemas import MetadataConventionCreate, MetadataConventionUpdate
from dvp.core.api_response import ApiResponse
from dvp.core.errors import ValidationError
from dvp.services.convention_yaml import (
    CDC_TYPE2_TEMPLATE_YAML,
    MAX_YAML_BYTES,
    convention_to_yaml,
    validate_convention_yaml,
)
from dvp.services.metadata_conventions import MetadataConventionService

router = APIRouter(prefix="/metadata-conventions", tags=["metadata-conventions"])


def _svc(container) -> MetadataConventionService:  # noqa: ANN001
    return MetadataConventionService(container.metadata)


@router.get("")
def list_conventions(ctx: ContextDep, container: ContainerDep) -> ApiResponse[list[dict]]:
    """The convention library: shipped `sys:` presets + this group's own, all attachable."""
    return ApiResponse.ok(_svc(container).list(ctx))


@router.post("", status_code=status.HTTP_201_CREATED)
def create(
    body: MetadataConventionCreate, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    return ApiResponse.ok(
        _svc(container).create(
            ctx, name=body.name, roles=body.roles, scd2=body.scd2, freshness=body.freshness
        )
    )


# ----------------------------- YAML upload / template / download -----------------------------
# NOTE: these literal segments are declared BEFORE `GET /{conv_id}` so the path param can't capture
# "template"/"upload". A customer fills the shipped template and uploads it to define their own ETL
# tool; the result is a group-scoped row (tenant data), never shipped code — so platform deploys
# never touch it. YAML is parsed with safe_load only; no code is executed.


@router.get("/template")
def download_template() -> Response:
    """The shipped, documented CDC Type-2 YAML template — fill it in and POST to /upload."""
    return Response(
        content=CDC_TYPE2_TEMPLATE_YAML,
        media_type="application/x-yaml",
        headers={"Content-Disposition": 'attachment; filename="etl-tool.template.yaml"'},
    )


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload(request: Request, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Create an ETL tool from an uploaded YAML (raw text body). Validates against the fixed role
    vocabulary + SCD2 schema, then stores it as this group's own convention."""
    raw = await request.body()
    if len(raw) > MAX_YAML_BYTES:
        raise ValidationError(
            "file too large", details={"max_bytes": MAX_YAML_BYTES, "got_bytes": len(raw)}
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValidationError("file must be UTF-8 text") from e
    parsed = validate_convention_yaml(text)
    created = _svc(container).create(
        ctx, name=parsed["name"], roles=parsed["roles"], scd2=parsed["scd2"],
        freshness=parsed.get("freshness"),
    )
    return ApiResponse.ok(created)


@router.post("/validate")
def validate(request_body: dict, ctx: ContextDep) -> ApiResponse[dict]:
    """Dry-run: parse + validate YAML without saving (for inline UI validation). Body: {"yaml": "…"}.
    ContextDep gates it to authenticated users; no persistence happens."""
    return ApiResponse.ok(validate_convention_yaml(request_body.get("yaml") or ""))


@router.get("/{conv_id}/yaml")
def download_yaml(conv_id: str, ctx: ContextDep, container: ContainerDep) -> Response:
    """Export an existing tool (or `sys:` preset) as YAML for the edit-and-reupload round-trip."""
    conv = _svc(container).get(ctx, conv_id)
    return Response(
        content=convention_to_yaml(conv),
        media_type="application/x-yaml",
        headers={"Content-Disposition": f'attachment; filename="{conv_id}.yaml"'},
    )


@router.get("/{conv_id}")
def get(conv_id: str, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    return ApiResponse.ok(_svc(container).get(ctx, conv_id))


@router.put("/{conv_id}")
def update(
    conv_id: str, body: MetadataConventionUpdate, ctx: ContextDep, container: ContainerDep
) -> ApiResponse[dict]:
    return ApiResponse.ok(_svc(container).update(ctx, conv_id, body.model_dump(exclude_none=True)))


@router.delete("/{conv_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete(conv_id: str, ctx: ContextDep, container: ContainerDep) -> Response:
    _svc(container).delete(ctx, conv_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
