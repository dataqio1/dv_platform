"""In-app copilot chat — plain-English Q&A over the tenant's data, powered by the team's
configured LLM (Administration → Integrations → Copilot) or the built-in assistant."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field

from dvp.api.deps import ContainerDep, ContextDep
from dvp.core.api_response import ApiResponse
from dvp.services.copilot import CopilotService

router = APIRouter(prefix="/copilot", tags=["copilot"])


class ChatMessage(BaseModel):
    role: str = Field(examples=["user", "assistant"])
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


@router.get("/status")
def status(ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    """Whether a copilot LLM is configured for this team (else the built-in assistant is used)."""
    return ApiResponse.ok(CopilotService(container).status(ctx))


@router.post("/chat")
def chat(body: ChatRequest, ctx: ContextDep, container: ContainerDep) -> ApiResponse[dict]:
    msgs = [{"role": m.role, "content": m.content} for m in body.messages]
    return ApiResponse.ok(CopilotService(container).chat(ctx, msgs))
