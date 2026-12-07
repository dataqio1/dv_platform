"""Tableau as a connect-once BI source: discover dashboards + their extract-refresh status, flag
the failed ones, and expose it via the API + MCP. End-to-end with an inline backend (no mocks)."""

from __future__ import annotations

from dvp.bi import tableau

API = "/api/v1"

DASH = [
    {"name": "Sales Overview", "workbook": "Sales", "status": "Success",
     "last_refresh_at": "2026-12-06T02:00:00", "datasources": ["DW.GOLD.ORDERS"]},
    {"name": "Risk Daily", "workbook": "Risk", "status": "Failed", "last_refresh_at": "2026-12-06T03:00:00"},
]


# ------------------------------- unit -------------------------------
def test_normalize_refresh_status():
    assert tableau.normalize_refresh_status("Success") == "success"
    assert tableau.normalize_refresh_status("0") == "success"
    assert tableau.normalize_refresh_status("Failed") == "failure"
    assert tableau.normalize_refresh_status("1") == "failure"
    assert tableau.normalize_refresh_status("InProgress") == "running"
    assert tableau.normalize_refresh_status(None) == "unknown"


def test_list_and_failed():
    ds = tableau.list_dashboards({"dashboards": DASH})
    assert {d.name for d in ds} == {"Sales Overview", "Risk Daily"}
    assert [d.name for d in tableau.stale_or_failed(ds)] == ["Risk Daily"]


# ------------------------------- BI source in Integrations -------------------------------
def _src(client, name="prod-tableau"):
    return client.post(f"{API}/integrations", json={
        "provider": "tableau", "name": name,
        "values": {"server_url": "https://tableau.example/api", "site": "default",
                   "token": "pat-xxx", "dashboards": DASH},
    }).json()["data"]


def test_tableau_is_a_bi_source_not_a_channel(client):
    s = _src(client)
    assert s["category"] == "bi_source"
    assert s["has_secret"] is True and "token" not in s["config"]
    assert any(i["id"] == s["id"] for i in client.get(f"{API}/integrations?category=bi_source").json()["data"])
    assert all(i["id"] != s["id"] for i in client.get(f"{API}/integrations?category=channel").json()["data"])


def test_test_button_reports_discovered_dashboards(client):
    s = _src(client)
    res = client.post(f"{API}/integrations/{s['id']}:test").json()["data"]
    assert res["ok"] is True and "dashboard" in res["detail"].lower()


def test_discover_dashboards_flags_failed(client):
    s = _src(client)
    out = client.get(f"{API}/integrations/{s['id']}/dashboards").json()["data"]
    assert {d["name"] for d in out["dashboards"]} == {"Sales Overview", "Risk Daily"}
    assert out["failed"] == ["Risk Daily"]


# ------------------------------- MCP (plain-English) -------------------------------
def test_mcp_tableau_tools(container, ctx):
    from dvp.mcp.server import McpToolRouter
    from dvp.services.integrations import IntegrationService

    js = IntegrationService(container.metadata, container.secrets, container.settings).create(
        ctx, provider="tableau", name="t",
        values={"server_url": "https://x", "site": "s", "token": "tok", "dashboards": DASH})
    r = McpToolRouter(container, ctx)
    assert any(x["id"] == js["id"] for x in r.list_bi_sources())
    out = r.list_tableau_dashboards(js["id"])
    assert out["failed"] == ["Risk Daily"]


# ------------------------------- lineage / impact -------------------------------
def test_dashboards_for_table_matches_by_name_or_ref():
    ds = tableau.list_dashboards({"dashboards": DASH})
    hit = tableau.dashboards_for_table(ds, "DW.GOLD.ORDERS")
    assert [d.name for d in hit] == ["Sales Overview"]      # Sales Overview consumes DW.GOLD.ORDERS
    assert tableau.dashboards_for_table(ds, "DW.GOLD.NOWHERE") == []


def test_impact_lists_downstream_dashboards(client):
    _src(client)
    out = client.get(f"{API}/integrations/bi/impact?table_ref=DW.GOLD.ORDERS").json()["data"]
    assert [d["name"] for d in out["dashboards"]] == ["Sales Overview"]
    assert out["dashboards"][0]["source"] == "prod-tableau"


def test_bi_refresh_check_opens_and_resolves_incident(client):
    # A failed extract refresh opens a critical incident (deduped per dashboard); once the dashboard
    # refreshes successfully, re-checking resolves it.
    s = _src(client)  # DASH has "Risk Daily" failed
    r = client.post(f"{API}/integrations/{s['id']}:test")  # noqa: F841 - ensure source is reachable
    out = client.post(f"{API}/integrations/bi:check-refreshes").json()["data"]
    assert out["opened"] >= 1
    inc = client.get(f"{API}/incidents?active_only=true").json()["data"]
    bi = [i for i in inc if i["kind"] == "bi_refresh"]
    assert bi and "Risk Daily" in bi[0]["summary"] and bi[0]["severity"] == "critical"

    # Dashboard now refreshes successfully → re-check resolves the incident.
    client.patch(f"{API}/integrations/{s['id']}", json={"values": {"dashboards": [
        {"name": "Risk Daily", "workbook": "Risk", "status": "Success", "last_refresh_at": "2026-12-07T03:00:00"}]}})
    out2 = client.post(f"{API}/integrations/bi:check-refreshes").json()["data"]
    assert out2["resolved"] >= 1
    still = [i for i in client.get(f"{API}/incidents?active_only=true").json()["data"] if i["kind"] == "bi_refresh"]
    assert still == []


def test_mcp_impacted_dashboards(container, ctx):
    from dvp.mcp.server import McpToolRouter
    from dvp.services.integrations import IntegrationService

    IntegrationService(container.metadata, container.secrets, container.settings).create(
        ctx, provider="tableau", name="t",
        values={"server_url": "https://x", "site": "s", "token": "tok", "dashboards": DASH})
    out = McpToolRouter(container, ctx).impacted_dashboards("DW.GOLD.ORDERS")
    assert [d["name"] for d in out["dashboards"]] == ["Sales Overview"]
