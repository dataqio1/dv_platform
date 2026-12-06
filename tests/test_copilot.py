"""In-app copilot — the chat loop runs real tools under the tenant via the built-in local provider
(no live LLM, no mocks). Also covers the per-tenant copilot integration living in Integrations.
"""

from __future__ import annotations

from dvp.copilot.agent import build_tool_schemas

API = "/api/v1"


def test_tool_schemas_generated_from_router():
    tools = {t["name"]: t for t in build_tool_schemas()}
    assert "explain_table" in tools and "list_incidents" in tools
    # explain_table needs both ids; list_incidents needs nothing.
    assert set(tools["explain_table"]["parameters"]["required"]) == {"monitor_id", "table_ref"}
    assert tools["list_incidents"]["parameters"]["required"] == []
    # write/destructive tools are NOT exposed
    assert "create_monitor" not in tools and "deliver_report" not in tools


def test_status_defaults_to_builtin(client):
    st = client.get(f"{API}/copilot/status").json()["data"]
    assert st["configured"] is False and st["provider"] == "local"


def test_chat_builtin_runs_a_tool_and_answers(client):
    # "any open incidents?" → the local provider calls list_incidents → summarizes (none).
    r = client.post(f"{API}/copilot/chat", json={"messages": [
        {"role": "user", "content": "do I have any open incidents?"}]}).json()["data"]
    assert r["provider"] == "local"
    assert any(s["tool"] == "list_incidents" for s in r["steps"]), r
    assert "none" in r["answer"].lower() or "incident" in r["answer"].lower()


def test_chat_help_when_no_intent(client):
    r = client.post(f"{API}/copilot/chat", json={"messages": [
        {"role": "user", "content": "hello there"}]}).json()["data"]
    assert r["steps"] == []
    assert "assistant" in r["answer"].lower()


def test_copilot_integration_is_configurable_per_tenant(client):
    # Each tenant sets its own LLM (key → SecretStore); it shows as a 'copilot' integration.
    integ = client.post(f"{API}/integrations", json={
        "provider": "anthropic", "name": "team-claude",
        "values": {"api_key": "sk-ant-xxx", "model": "claude-sonnet-4-6"}}).json()["data"]
    assert integ["category"] == "copilot"
    assert integ["has_secret"] is True and "api_key" not in integ["config"]
    assert any(i["id"] == integ["id"] for i in client.get(f"{API}/integrations?category=copilot").json()["data"])
    # now status reports it as configured
    st = client.get(f"{API}/copilot/status").json()["data"]
    assert st["configured"] is True and st["provider"] == "anthropic"
