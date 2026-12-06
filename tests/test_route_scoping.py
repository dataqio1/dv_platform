"""Per-team granular alert routing: scope a route to a monitor / pillar, and quiet-hours
suppression. Routing/suppression is exercised end-to-end through the real API + LocalNotifier
(no mocks), reusing the compare-driven incident from test_integrations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from dvp.integrations.specs import in_quiet_hours

from tests.test_integrations import _mk_channel, _open_incident

API = "/api/v1"


# --------------------------- quiet-hours pure logic ---------------------------
def test_in_quiet_hours_window_math():
    # A fixed Wednesday 14:30 UTC (weekday()==2).
    t = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
    assert in_quiet_hours({}, t) is False                                   # unset = always on
    assert in_quiet_hours({"start": "09:00", "end": "17:00"}, t) is True    # inside non-wrap
    assert in_quiet_hours({"start": "15:00", "end": "17:00"}, t) is False   # before start
    assert in_quiet_hours({"start": "22:00", "end": "06:00"}, t) is False   # outside wrap window
    # Wrap window that contains 14:30 (22:00→15:00 next day).
    assert in_quiet_hours({"start": "22:00", "end": "15:00"}, t) is True
    assert in_quiet_hours({"start": "09:00", "end": "09:00"}, t) is False   # start==end = off
    # days filter: only Mon–Fri (0..4); Wed matches, a Sunday does not.
    assert in_quiet_hours({"start": "09:00", "end": "17:00", "days": [0, 1, 2, 3, 4]}, t) is True
    sun = datetime(2026, 12, 6, 14, 30, tzinfo=UTC)  # Sunday
    assert in_quiet_hours({"start": "09:00", "end": "17:00", "days": [0, 1, 2, 3, 4]}, sun) is False
    # tz: 14:30 UTC is 09:30 America/New_York (UTC-5 in December) → inside a 09:00–10:00 ET window.
    assert in_quiet_hours({"start": "09:00", "end": "10:00", "tz": "America/New_York"}, t) is True


# --------------------------- route CRUD carries scope ---------------------------
def test_route_create_carries_scope_and_quiet_hours(client):
    integ = _mk_channel(client, provider="slack")
    route = client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning", "integration_id": integ["id"],
        "dimensions": ["freshness", "volume"],
        "quiet_hours": {"start": "22:00", "end": "06:00", "tz": "UTC", "days": [0, 1, 2, 3, 4]},
    }).json()["data"]
    assert route["dimensions"] == ["freshness", "volume"]
    assert route["quiet_hours"]["start"] == "22:00" and route["quiet_hours"]["days"] == [0, 1, 2, 3, 4]
    # Clearing filters: present-but-empty wipes them.
    upd = client.patch(f"{API}/integrations/routes/{route['id']}",
                       json={"dimensions": [], "quiet_hours": {}}).json()["data"]
    assert upd["dimensions"] == [] and upd["quiet_hours"] == {}


def test_route_rejects_unknown_dimension_and_bad_quiet_hours(client):
    integ = _mk_channel(client, provider="slack")
    bad_dim = client.post(f"{API}/integrations/routes", json={
        "integration_id": integ["id"], "dimensions": ["frshness"]})
    assert bad_dim.status_code >= 400
    bad_quiet = client.post(f"{API}/integrations/routes", json={
        "integration_id": integ["id"], "quiet_hours": {"start": "25:99", "end": "06:00"}})
    assert bad_quiet.status_code >= 400


def test_route_rejects_unknown_monitor(client):
    integ = _mk_channel(client, provider="slack")
    r = client.post(f"{API}/integrations/routes", json={
        "integration_id": integ["id"], "monitor_id": "does-not-exist"})
    assert r.status_code >= 400


# --------------------------- dimension scoping at dispatch ---------------------------
def _deliveries(client, integ_id, status=None):
    dels = client.get(f"{API}/integrations/{integ_id}/deliveries").json()["data"]
    out = [d for d in dels if d["event"] == "incident_opened"]
    return [d for d in out if d["status"] == status] if status else out


def test_dimension_scope_filters_non_matching_pillar(client):
    # A compare incident has dimension "compare"; a route scoped to freshness must not fire for it.
    integ = _mk_channel(client, provider="slack")
    client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning",
        "integration_id": integ["id"], "dimensions": ["freshness"]})
    _open_incident(client)
    assert _deliveries(client, integ["id"]) == []


def test_dimension_scope_matches_same_pillar(client):
    integ = _mk_channel(client, provider="slack")
    client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning",
        "integration_id": integ["id"], "dimensions": ["compare"]})
    _open_incident(client)
    assert len(_deliveries(client, integ["id"], "sent")) == 1


def test_monitor_scope_filters_unrelated_incident(client):
    # Build a real monitor, scope a route to it; a standalone compare incident (monitor_id=None)
    # must not fire that route.
    conn = client.post(f"{API}/connections", json={
        "source_type": "local", "name": "mon-src", "auth_method": "none",
        "coordinates": {"database": "DB", "schema": "PUBLIC", "tables": {
            "T": {"columns": [{"name": "ID", "data_type": "NUMBER"}], "rows": [{"ID": 1}]}}}}).json()["data"]["id"]
    mon = client.post(f"{API}/monitors", json={
        "name": "finance", "connection_id": conn,
        "scope": {"database": "DB", "schema": "PUBLIC", "tables": ["T"]}}).json()["data"]
    integ = _mk_channel(client, provider="slack")
    client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning",
        "integration_id": integ["id"], "monitor_id": mon["id"]})
    _open_incident(client)  # unrelated compare, monitor_id=None
    assert _deliveries(client, integ["id"]) == []


# --------------------------- quiet hours at dispatch ---------------------------
def _window(offset_start_h, offset_end_h):
    now = datetime.now(UTC)
    fmt = "%H:%M"
    return {"start": (now + timedelta(hours=offset_start_h)).strftime(fmt),
            "end": (now + timedelta(hours=offset_end_h)).strftime(fmt), "tz": "UTC"}


def test_quiet_hours_suppresses_delivery(client):
    # A window spanning now (±2h) → the incident opens but delivery is recorded as suppressed.
    integ = _mk_channel(client, provider="slack")
    client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning",
        "integration_id": integ["id"], "quiet_hours": _window(-2, 2)})
    _open_incident(client)
    assert len(_deliveries(client, integ["id"], "suppressed")) == 1
    assert _deliveries(client, integ["id"], "sent") == []


def test_outside_quiet_hours_delivers(client):
    # A window two hours in the future (does not contain now) → normal delivery.
    integ = _mk_channel(client, provider="slack")
    client.post(f"{API}/integrations/routes", json={
        "event": "incident_opened", "min_severity": "warning",
        "integration_id": integ["id"], "quiet_hours": _window(2, 4)})
    _open_incident(client)
    assert len(_deliveries(client, integ["id"], "sent")) == 1
