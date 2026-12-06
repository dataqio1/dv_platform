"""LLM providers for the in-app copilot. One small interface — ``complete(messages, tools)`` —
with OpenAI-compatible and Anthropic implementations (plain httpx, no SDK deps) plus a deterministic
``local`` provider so the copilot works with no API key (demo) and is testable with no live LLM.

Message format (internal, provider-agnostic):
  {"role": "system"|"user"|"assistant", "content": str}
  assistant tool request: {"role": "assistant", "content": str|None, "tool_calls": [ToolCall...]}
  tool result:            {"role": "tool", "tool_call_id": str, "name": str, "content": str}
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class LLMResult:
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMProvider:
    def complete(self, messages: list[dict], tools: list[dict]) -> LLMResult:  # pragma: no cover
        raise NotImplementedError


# --------------------------------- OpenAI (and compatible) ---------------------------------
class OpenAIProvider(LLMProvider):
    """OpenAI chat-completions API (also Azure OpenAI and compatible gateways via base_url)."""

    def __init__(self, config: dict, secret: dict | None) -> None:
        self.base_url = (config.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        self.model = config.get("model") or "gpt-4o-mini"
        self.api_key = (secret or {}).get("api_key") or config.get("api_key")
        self.timeout = float(config.get("timeout") or 60.0)

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMResult:
        import httpx

        payload = {
            "model": self.model,
            "messages": [_to_openai_msg(m) for m in messages],
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                  "parameters": t["parameters"]}}
                for t in tools
            ]
        r = httpx.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            json=payload, timeout=self.timeout,
        )
        r.raise_for_status()
        msg = r.json()["choices"][0]["message"]
        calls = [
            ToolCall(id=c["id"], name=c["function"]["name"],
                     args=json.loads(c["function"].get("arguments") or "{}"))
            for c in (msg.get("tool_calls") or [])
        ]
        return LLMResult(content=msg.get("content"), tool_calls=calls)


def _to_openai_msg(m: dict) -> dict:
    if m["role"] == "tool":
        return {"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]}
    if m["role"] == "assistant" and m.get("tool_calls"):
        return {
            "role": "assistant", "content": m.get("content") or "",
            "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": json.dumps(c.args)}}
                for c in m["tool_calls"]
            ],
        }
    return {"role": m["role"], "content": m.get("content") or ""}


# --------------------------------- Anthropic ---------------------------------
class AnthropicProvider(LLMProvider):
    def __init__(self, config: dict, secret: dict | None) -> None:
        self.base_url = (config.get("base_url") or "https://api.anthropic.com").rstrip("/")
        self.model = config.get("model") or "claude-sonnet-4-6"
        self.api_key = (secret or {}).get("api_key") or config.get("api_key")
        self.timeout = float(config.get("timeout") or 60.0)
        self.max_tokens = int(config.get("max_tokens") or 1024)

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMResult:
        import httpx

        system = " ".join(m["content"] for m in messages if m["role"] == "system" and m.get("content"))
        convo = [_to_anthropic_msg(m) for m in messages if m["role"] != "system"]
        payload: dict = {"model": self.model, "max_tokens": self.max_tokens, "messages": convo}
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                for t in tools
            ]
        r = httpx.post(
            f"{self.base_url}/v1/messages",
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                     "Content-Type": "application/json"},
            json=payload, timeout=self.timeout,
        )
        r.raise_for_status()
        blocks = r.json().get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text") or None
        calls = [
            ToolCall(id=b["id"], name=b["name"], args=b.get("input") or {})
            for b in blocks if b.get("type") == "tool_use"
        ]
        return LLMResult(content=text, tool_calls=calls)


def _to_anthropic_msg(m: dict) -> dict:
    if m["role"] == "tool":
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}]}
    if m["role"] == "assistant" and m.get("tool_calls"):
        content = []
        if m.get("content"):
            content.append({"type": "text", "text": m["content"]})
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args}
                    for c in m["tool_calls"]]
        return {"role": "assistant", "content": content}
    return {"role": m["role"], "content": m.get("content") or ""}


# --------------------------------- Local (no key) ---------------------------------
# Keyword → a no-argument tool, so the built-in assistant can actually answer common questions
# without an LLM. Ordered: first match wins.
_LOCAL_INTENTS = [
    (("incident", "broken", "alert"), "list_incidents"),
    (("tableau", "dashboard", "bi"), "list_bi_sources"),
    (("job source", "autosys", "box"), "list_job_sources"),
    (("monitor",), "list_monitors"),
    (("connection", "source"), "list_connections"),
    (("compare", "validation"), "list_compares"),
    (("report",), "list_reports"),
    (("who", "whoami", "role"), "whoami"),
]


class LocalProvider(LLMProvider):
    """A deterministic, no-key assistant: maps a question to one safe read tool, then summarizes the
    result in plain English. Not an LLM — a built-in fallback for demo/offline and the test vehicle
    for the agent loop (real intelligence comes from configuring OpenAI/Anthropic)."""

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMResult:
        # If a tool already ran this turn, summarize its result and finish.
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        if tool_msgs:
            return LLMResult(content=_summarize(tool_msgs))
        last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "") or ""
        q = last_user.lower()
        available = {t["name"] for t in tools}
        for keywords, tool in _LOCAL_INTENTS:
            if tool in available and any(k in q for k in keywords):
                return LLMResult(tool_calls=[ToolCall(id="local-1", name=tool, args={})])
        return LLMResult(content=(
            "I'm the built-in assistant. Ask me about your monitors, table health, incidents, "
            "Autosys job sources, connections, compares, or reports. For richer answers, configure "
            "an OpenAI or Anthropic copilot in Administration → Integrations."
        ))


def _summarize(tool_msgs: list[dict]) -> str:
    parts = []
    for m in tool_msgs:
        try:
            data = json.loads(m["content"])
        except (ValueError, TypeError):
            data = m["content"]
        name = m.get("name", "result")
        if isinstance(data, list):
            parts.append(f"{name}: found {len(data)} item(s)." if data else f"{name}: none found.")
            for item in data[:5]:
                label = item.get("name") or item.get("summary") or item.get("table_ref") or item.get("id") if isinstance(item, dict) else str(item)
                parts.append(f"  • {label}")
        elif isinstance(data, dict):
            keys = ", ".join(f"{k}={data[k]}" for k in list(data)[:6] if not isinstance(data[k], (list, dict)))
            parts.append(f"{name}: {keys}")
        else:
            parts.append(f"{name}: {data}")
    return "\n".join(parts) or "Done."


def build_provider(provider: str, config: dict, secret: dict | None) -> LLMProvider:
    if provider == "openai":
        return OpenAIProvider(config or {}, secret)
    if provider == "anthropic":
        return AnthropicProvider(config or {}, secret)
    if provider == "local":
        return LocalProvider()
    raise ValueError(f"unknown copilot provider: {provider}")
