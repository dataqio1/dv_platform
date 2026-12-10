"""Provider catalog — the extensible source of truth for what each channel needs.

Drives the Admin form (data-driven: add a provider here and the UI adapts) and tells the
service which fields are secret (→ SecretStore) vs config (→ DB). "etc" = add an entry.
"""

from __future__ import annotations

SEVERITY_ORDER = ("info", "warning", "critical")
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITY_ORDER)}

# Incident dimensions an alert route may be scoped to (empty scope = all of them): the five
# observability pillars plus "compare" (data-validation/compare incidents).
KNOWN_DIMENSIONS = ("freshness", "volume", "schema", "quality", "distribution", "compare", "bi")


def severity_rank(sev: str | None) -> int:
    return _SEVERITY_RANK.get((sev or "warning").lower(), 1)


def _parse_hhmm(value: str) -> int | None:
    """"HH:MM" → minutes past midnight, or None if unparseable."""
    try:
        h, m = str(value).split(":", 1)
        mins = int(h) * 60 + int(m)
        return mins if 0 <= mins < 24 * 60 else None
    except (ValueError, AttributeError):
        return None


def in_quiet_hours(quiet: dict | None, now_utc) -> bool:  # noqa: ANN001
    """True when `now_utc` falls inside a route's daily quiet window.

    quiet = {"start": "22:00", "end": "06:00", "tz": "America/New_York", "days": [0,1,2,3,4]}
    `tz` defaults to UTC; `days` are weekday ints (Mon=0) and, when given, restrict the window to
    those days (evaluated in the window's own tz). A window where start==end is treated as "off".
    Windows that wrap past midnight (start > end) are handled."""
    if not quiet:
        return False
    start = _parse_hhmm(quiet.get("start"))
    end = _parse_hhmm(quiet.get("end"))
    if start is None or end is None or start == end:
        return False
    local = now_utc
    tzname = quiet.get("tz")
    if tzname:
        try:
            from zoneinfo import ZoneInfo

            local = now_utc.astimezone(ZoneInfo(tzname))
        except Exception:  # noqa: BLE001 - unknown tz → fall back to UTC comparison
            local = now_utc
    days = quiet.get("days")
    if days and local.weekday() not in set(days):
        return False
    cur = local.hour * 60 + local.minute
    return start <= cur < end if start < end else (cur >= start or cur < end)


# Each field: {key, label, input: text|number|password, secret: bool}
PROVIDER_SPECS: list[dict] = [
    {
        "provider": "email",
        "category": "channel",
        "label": "Email (SMTP)",
        "fields": [
            {"key": "to", "label": "To address", "input": "text", "secret": False},
            {"key": "from", "label": "From address", "input": "text", "secret": False},
            {"key": "smtp_host", "label": "SMTP host", "input": "text", "secret": False},
            {"key": "smtp_port", "label": "SMTP port", "input": "number", "secret": False},
            {"key": "username", "label": "SMTP username", "input": "text", "secret": True},
            {"key": "password", "label": "SMTP password", "input": "password", "secret": True},
        ],
    },
    {
        "provider": "slack",
        "category": "channel",
        "label": "Slack",
        "fields": [
            {"key": "webhook_url", "label": "Incoming webhook URL", "input": "password", "secret": True},
        ],
    },
    {
        "provider": "teams",
        "category": "channel",
        "label": "Microsoft Teams",
        "fields": [
            {"key": "webhook_url", "label": "Incoming webhook URL", "input": "password", "secret": True},
        ],
    },
    {
        "provider": "webhook",
        "category": "channel",
        "label": "Webhook",
        "fields": [
            {"key": "url", "label": "POST URL", "input": "password", "secret": True},
        ],
    },
    {
        "provider": "pagerduty",
        "category": "channel",
        "label": "PagerDuty",
        "fields": [
            {"key": "routing_key", "label": "Integration key", "input": "password", "secret": True},
        ],
    },
    # Inbound signal sources (not outbound channels): workload-automation job status.
    {
        "provider": "autosys",
        "category": "job_source",
        "label": "Autosys (Workload Automation)",
        "fields": [
            {"key": "base_url", "label": "AE REST base URL", "input": "text", "secret": False},
            {"key": "api_token", "label": "API token", "input": "password", "secret": True},
        ],
    },
    # BI sources: dashboard/extract refresh status from a BI tool.
    {
        "provider": "tableau",
        "category": "bi_source",
        "label": "Tableau",
        "fields": [
            {"key": "server_url", "label": "Tableau REST base URL", "input": "text", "secret": False},
            {"key": "site", "label": "Site (content URL)", "input": "text", "secret": False},
            {"key": "token", "label": "Personal access token", "input": "password", "secret": True},
        ],
    },
    # Copilot: the per-tenant LLM that powers the in-app chat assistant.
    {
        "provider": "openai",
        "category": "copilot",
        "label": "OpenAI (or compatible)",
        "fields": [
            {"key": "api_key", "label": "API key", "input": "password", "secret": True},
            {"key": "model", "label": "Model (e.g. gpt-4o)", "input": "text", "secret": False},
            {"key": "base_url", "label": "Base URL (optional — Azure/compatible)", "input": "text", "secret": False},
        ],
    },
    {
        "provider": "anthropic",
        "category": "copilot",
        "label": "Anthropic (Claude)",
        "fields": [
            {"key": "api_key", "label": "API key", "input": "password", "secret": True},
            {"key": "model", "label": "Model (e.g. claude-sonnet-4-6)", "input": "text", "secret": False},
        ],
    },
]

_BY_PROVIDER = {p["provider"]: p for p in PROVIDER_SPECS}


def known_provider(provider: str) -> bool:
    return provider in _BY_PROVIDER


def provider_category(provider: str) -> str:
    """The category a provider belongs to ('channel' | 'job_source'); defaults to 'channel'."""
    spec = _BY_PROVIDER.get(provider)
    return (spec or {}).get("category", "channel")


def secret_field_keys(provider: str) -> set[str]:
    spec = _BY_PROVIDER.get(provider)
    return {f["key"] for f in spec["fields"] if f["secret"]} if spec else set()


def provider_specs() -> dict:
    return {
        "providers": PROVIDER_SPECS,
        "events": ["incident_opened"],
        "severities": list(SEVERITY_ORDER),
        "dimensions": list(KNOWN_DIMENSIONS),
    }
