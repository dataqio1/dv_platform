"""The copilot agent loop: ask the tenant's LLM, let it call read tools (the same MCP router,
under the caller's tenant context), feed results back, and return a plain-English answer.

Tool schemas are generated from the MCP router's method signatures, restricted to a safe allowlist
(reads + run_monitor), so the copilot can inspect data-health but not reconfigure the tenant.
"""

from __future__ import annotations

import inspect
import json

from dvp.copilot.providers import LLMProvider
from dvp.mcp.server import TOOL_CATALOG, McpToolRouter

# What the copilot may call. Reads + run_monitor (an explicit, low-risk action); no create/delete.
COPILOT_TOOLS = [
    "whoami", "list_connections", "list_projects", "list_monitors", "get_monitor",
    "list_table_health", "explain_table", "list_incidents", "list_job_sources",
    "list_autosys_boxes", "list_bi_sources", "list_tableau_dashboards", "impacted_dashboards",
    "list_compares", "get_compare_result", "list_reports", "run_monitor",
]

SYSTEM_PROMPT = (
    "You are the DV Platform copilot, a data-observability assistant. Answer the user's questions "
    "about their monitors, table health, freshness, incidents, Autosys job sources/boxes, "
    "connections, compares, and reports by calling the provided tools. Prefer tools over guessing. "
    "Be concise and specific; cite table names, incident summaries, and timestamps. If a question "
    "needs an id you don't have, first call a list tool to find it. All data is already scoped to "
    "the user's team."
)


def _json_type(ann) -> str:  # noqa: ANN001
    # Annotations are strings here (`from __future__ import annotations`), so match by text.
    s = ann if isinstance(ann, str) else getattr(ann, "__name__", str(ann))
    s = s.lower()
    if "bool" in s:
        return "boolean"
    if "int" in s:
        return "integer"
    if "float" in s:
        return "number"
    if "list" in s:
        return "array"
    if "dict" in s:
        return "object"
    return "string"


def build_tool_schemas() -> list[dict]:
    tools = []
    for name in COPILOT_TOOLS:
        if name not in TOOL_CATALOG:
            continue
        sig = inspect.signature(getattr(McpToolRouter, name))
        props, required = {}, []
        for pname, p in sig.parameters.items():
            if pname == "self":
                continue
            props[pname] = {"type": _json_type(p.annotation)}
            if p.default is inspect.Parameter.empty:
                required.append(pname)
        tools.append({
            "name": name, "description": TOOL_CATALOG[name],
            "parameters": {"type": "object", "properties": props, "required": required},
        })
    return tools


def _invoke(router: McpToolRouter, name: str, args: dict) -> object:
    if name not in COPILOT_TOOLS:
        return {"error": f"tool '{name}' is not available to the copilot"}
    method = getattr(router, name, None)
    if method is None:
        return {"error": f"unknown tool '{name}'"}
    try:
        return method(**(args or {}))
    except Exception as exc:  # noqa: BLE001 - surface tool errors back to the model, don't crash chat
        return {"error": f"{type(exc).__name__}: {exc}"}


def run_chat(
    router: McpToolRouter, provider: LLMProvider, messages: list[dict], *, max_steps: int = 5
) -> dict:
    """Run the tool-calling loop. `messages` are the user/assistant turns; returns
    {answer, steps} where steps lists the tools the copilot called (for transparency)."""
    tools = build_tool_schemas()
    convo: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    convo += [{"role": m["role"], "content": m.get("content") or ""} for m in messages]
    steps: list[dict] = []

    for _ in range(max_steps):
        res = provider.complete(convo, tools)
        if not res.tool_calls:
            return {"answer": res.content or "", "steps": steps}
        convo.append({"role": "assistant", "content": res.content, "tool_calls": res.tool_calls})
        for call in res.tool_calls:
            out = _invoke(router, call.name, call.args)
            steps.append({"tool": call.name, "args": call.args,
                          "ok": not (isinstance(out, dict) and "error" in out)})
            convo.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                          "content": json.dumps(out, default=str)})
    # Ran out of steps — ask for a final summary with no more tools.
    final = provider.complete(convo + [{"role": "user",
             "content": "Summarize what you found for the user now, without calling more tools."}], [])
    return {"answer": final.content or "", "steps": steps}
