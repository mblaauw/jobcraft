"""A structured-data posting's own end date."""

import json

import httpx

from app import store
from app.adapters import jsonld


def _scan(client, source):
    jsonld.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})


def test_a_posting_past_its_own_end_date_does_not_come_in(monkeypatch):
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
    # Stated hours are not taken over: they would change the hours of vacancies already assessed, at a cost.
    assert "24" not in (stored["Planner"]["hours"] or "")


def test_the_end_date_counts_as_written_and_a_placeholder_is_no_end_date():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    yesterday = today - timedelta(days=1)
    assert jsonld._closed(f"{yesterday}") and jsonld._closed(f"{yesterday}T12:00:00Z")
    assert not jsonld._closed(f"{today}") and not jsonld._closed(f"{today}T00:00:00+01:00")  # its last day
    assert not jsonld._closed(f"{yesterday}T23:30:00.000Z")  # midnight in the Netherlands, written in UTC
    assert not jsonld._closed(f"{today}T00:00:00+02:00")  # its last day as written, whatever offset the site sends
    assert jsonld._closed(f"{yesterday}T23:59:59") and jsonld._closed(yesterday.strftime("%d-%m-%Y"))  # no zone
    for nothing in ("0001-01-01T00:00:00", "1970-01-01", "", None, "binnenkort", 1767052800, 20200131, ["2020-01-01"], "Mon, 01 Jan 0001 00:00:00 GMT", "2000-01-00", "31-12-9999",
                    "9999-12-31T23:59:59Z", "9999-12-31T23:59:59.9999999", "9999-12-31", "0001-01-01T00:00:00-12:00"):
        assert not jsonld._closed(nothing), nothing


def test_reading_a_stored_vacancy_again_changes_no_place_and_drops_a_date_in_the_future():
    from app import geo
    from app.adapters.common import make_job

    # The newer spellings are for travel only: a place read from the text stays as it was stored and assessed.
    assert geo.place_in_text("Standplaats: Goes, Zeeland") == "Zeeland" and geo.place_in_text("Gemeente in s-Gravenhage zoekt een planner") == ""
    job = make_job(source_id="test", title="Planner", url="https://example.test/v/1", location="",
                   description="Standplaats: Goes, Zeeland\n" + "Je plant het werk. " * 20, posted_at="2026-01-05")
    job_id, _ = store.upsert_job(job)
    with store.connect() as con:  # stored before future dates were refused
        con.execute("UPDATE jobs SET posted_at='2999-01-01T00:00:00Z' WHERE id=?", (job_id,))
    before = dict(store.get_job(job_id))
    store.upsert_job({**job, "posted_at": "2999-01-01"})
    after = dict(store.get_job(job_id))
    assert (after["location"], after["hours"], after["content_hash"]) == (before["location"], before["hours"], before["content_hash"])
    from app.adapters import ats

    # Which offices of an employer are stored as the place is decided with the earlier reading too.
    assert not ats.dutch_office("s-Gravenhage") and ats.dutch_office("Den Haag")
    assert after["posted_at"] is None


def test_a_page_board_posting_past_its_end_date_does_not_come_in(monkeypatch):
    from app.adapters import ats

    monkeypatch.setattr(ats.time, "sleep", lambda _: None)

    def read(end):
        data = {"@type": "JobPosting", "title": "Planner", "description": "Je plant het werk van het team. " * 20,
                "validThrough": end}
        page = f'<html><script type="application/ld+json">{json.dumps(data)}</script></html>'
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page))) as client:
            return ats._from_page(client, {"url": f"https://example.test/jobs/{end}"}, {}, [5])

    assert read("2020-01-31") is None and read("2999-01-01")["title"] == "Planner"
