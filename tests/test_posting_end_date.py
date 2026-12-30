"""A structured-data posting's own end date and stated hours."""

import json

import httpx

from app import store
from app.adapters import jsonld


def _scan(client, source):
    jsonld.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})


def test_a_posting_past_its_own_end_date_does_not_come_in_and_stated_hours_are_kept(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])

    def page(title, **extra):
        data = {"@type": "JobPosting", "title": title, "description": "Je plant het werk van het team. " * 20,
                "hiringOrganization": {"name": "Atlas"}, **extra}
        return f'<html><script type="application/ld+json">{json.dumps(data)}</script></html>'

    def handler(request):
        if request.url.path == "/index":
            return httpx.Response(200, text="".join(
                f"<loc>https://example.test/vacature-{name}</loc>" for name in ("oud", "open")))
        if request.url.path.endswith("oud"):
            return httpx.Response(200, text=page("Gesloten", validThrough="2020-01-31"))
        return httpx.Response(200, text=page("Planner", validThrough="2999-01-01T00:00:00Z", workHours="24-32 uur per week"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _scan(client, source)
    stored = {job["title"]: job for job in store.list_jobs()}
    assert set(stored) == {"Planner"}
    assert "24" in stored["Planner"]["hours"] and "32" in stored["Planner"]["hours"]
