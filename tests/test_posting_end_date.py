"""A structured-data posting's own end date."""

import json

import httpx
import pytest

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
    assert stored["Planner"]["hours"] == "24-32 uur"


def test_the_end_date_counts_as_written_and_a_placeholder_is_no_end_date():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    yesterday = today - timedelta(days=1)
    assert jsonld._closed(f"{yesterday}") and jsonld._closed(f"{yesterday}T12:00:00Z")
    assert not jsonld._closed(f"{today}") and not jsonld._closed(f"{today}T00:00:00+01:00")  # its last day
    assert not jsonld._closed(f"{yesterday}T23:30:00.000Z")  # midnight in the Netherlands, written in UTC
    assert not jsonld._closed(f"{today}T00:00:00+02:00")  # its last day as written, whatever offset the site sends
    for suffix in ("T233000Z", "T23:30:00+00"):
        assert not jsonld._closed(f"{yesterday}{suffix}")
    assert jsonld._closed(f"{yesterday}T23:59:59") and jsonld._closed(yesterday.strftime("%d-%m-%Y"))  # no zone
    for nothing in ("0001-01-01T00:00:00", "1970-01-01", "", None, "binnenkort", 1767052800, 20200131, ["2020-01-01"], "Mon, 01 Jan 0001 00:00:00 GMT", "2000-01-00", "31-12-9999",
                    "9999-12-31T23:59:59Z", "9999-12-31T23:59:59.9999999", "9999-12-31", "0001-01-01T00:00:00-12:00"):
        assert not jsonld._closed(nothing), nothing


def test_reading_a_stored_vacancy_again_changes_no_place_and_drops_a_date_in_the_future():
    from app import geo
    from app.adapters.common import make_job

    # Existing rows keep the earlier place spellings.
    assert geo.place_in_text("Standplaats: Goes, Zeeland") == "Zeeland" and geo.place_in_text("Gemeente in s-Gravenhage zoekt een planner") == ""
    job = make_job(source_id="test", title="Planner", url="https://example.test/v/1", location="",
                   description="Standplaats: Goes, Zeeland\n" + "Je plant het werk. " * 20, posted_at="2026-01-05")
    job_id, _ = store.upsert_job(job)
    with store.connect() as con:  # stored before future dates were refused
        con.execute("UPDATE jobs SET posted_at='2999-01-01T00:00:00Z' WHERE id=?", (job_id,))
    store.init_db()
    before = dict(store.get_job(job_id))
    assert before["posted_at"] == "2999-01-01T00:00:00Z"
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
            return ats._from_page(client, {"url": f"https://example.test/jobs/{end}"}, {}, [5], "test")

    assert read("2020-01-31") is None and read("2999-01-01")["title"] == "Planner"


@pytest.mark.parametrize("board", ["sitemap-jsonld", "ats-registry"])
@pytest.mark.parametrize("case", ["expired", "canonical", "overview", "other", "redirect", "conflict", "id_conflict",
                                  "fragment", "blank_node", "featured", "featured_only"])
def test_capped_boards_only_retire_the_confirmed_posting(monkeypatch, board, case):
    from app.adapters import ats
    from app.adapters.common import make_job

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": board, "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])
    url = "https://example.test/jobs/123"
    job = make_job("test", url, "Planner", description="Volledige omschrijving")
    job_id, _ = store.upsert_job(job)
    with store.connect() as con:
        con.execute("UPDATE jobs SET last_seen='2020-01-02T00:00:00+00:00' WHERE id=?", (job_id,))
    monkeypatch.setattr(ats, "load_employers", lambda: [{"slug": "one", "system": "test", "name": "Bedrijf"}])
    pages = [{"page": True, "url": address} for address in (url, url + "-two")]
    monkeypatch.setitem(ats.SYSTEMS, "test", lambda client, employer: pages)

    def serve(request):
        if request.url.path == "/index":
            return httpx.Response(200, text="".join(f"<loc>{p['url']}</loc>" for p in pages))
        if case in ("overview", "redirect") and request.url.path == "/jobs/123":
            return httpx.Response(302, headers={"location": "/jobs" if case == "overview" else "/featured"})
        data = {"@type": "JobPosting", "title": "Andere functie",
                "validThrough": "2999-01-01" if case == "overview" else "2020-01-31"}
        if case == "canonical":
            data["mainEntityOfPage"] = {"@id": "/jobs/123"}
        if case in ("other", "conflict"):
            data["url"] = url + "-other"
        if case == "id_conflict":
            data["@id"] = "/jobs/other"
        if case in ("conflict", "id_conflict"):
            data["mainEntityOfPage"] = url
        if case in ("fragment", "blank_node", "featured"):
            data["@id"] = "_:b0" if case == "blank_node" else "#job"
        if case in ("featured", "featured_only"):
            data["mainEntityOfPage"] = url
            data = [data, {"@type": "JobPosting", "url": "/jobs/unrelated"}]
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(data)}</script>')

    adapter = ats if board == "ats-registry" else jsonld
    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as client:
        get = client.get

        def read(url):
            response = get(url)
            response.history.clear()  # SourceClient follows redirects manually
            return response

        monkeypatch.setattr(client, "get", read)
        entry = {"items": 0, "new": 0, "updated": 0}
        adapter.scan(client, source, entry, {"new": 0, "updated": 0}, limit_per_source=1)
    assert entry["capped"] and store.get_job(job_id)["title"] == "Planner"
    expired = case in ("expired", "canonical", "fragment", "blank_node")
    assert bool(store.list_jobs()) == bool(store.list_jobs_for_matching()) == (not expired)
    if expired:
        store.update_job_status(job_id, "saved")
        assert store.list_jobs()[0]["id"] == job_id
        store.update_job_status(job_id, "new")
        store.upsert_job(job)
        assert store.list_jobs()[0]["id"] == job_id


@pytest.mark.parametrize("address", ["url", "@id"])
@pytest.mark.parametrize("closed", [True, False])
def test_legacy_end_date_uses_the_posting_address_not_the_surrounding_page(monkeypatch, address, closed):
    from app.adapters.common import make_job

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])
    url = "https://example.test/jobs/a"
    job_id, _ = store.upsert_job(make_job("test", url, "Planner", description="Volledige omschrijving"))
    with store.connect() as con:
        con.execute("UPDATE jobs SET last_seen='2020-01-02T00:00:00+00:00' WHERE id=?", (job_id,))
    old, future = "2020-01-31", "2999-01-01"
    page = [
        {"@type": "JobPosting", address: "/jobs/a#vacature", "title": "Planner",
         "description": "Volledige omschrijving", "validThrough": old if closed else future},
        {"@type": "JobPosting", "url": "/jobs/b", "title": "Andere functie",
         "mainEntityOfPage": url, "validThrough": future if closed else old},
    ]
    text = f'<script type="application/ld+json">{json.dumps(page)}</script>'
    assert jsonld.jsonld_jobs(text, legacy=True)[0]["title"] == "Andere functie"

    def handler(request):
        return httpx.Response(200, text=f"<loc>{url}</loc>" if request.url.path == "/index" else text)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _scan(client, source)
    assert bool(store.list_jobs()) == (not closed)
    assert store.get_job(job_id)["title"] == "Planner"
    assert store.get_job(job_id)["last_seen"].startswith("2020") == closed


@pytest.mark.parametrize("address, expected", [
    ({"url": "/jobs/123/#posting"}, True), ({"url": "/other", "@id": "123#job"}, True),
    ({"@id": {"url": "/jobs/123"}}, True), ({"@id": "  "}, False), ({"url": " #job"}, False),
    ({"url": "_:b0"}, False), ({"mainEntityOfPage": "/jobs/123"}, False),
    ({"url": "http://[invalid"}, False), ({"url": "/jobs"}, False),
])
def test_shorter_redirect_requires_the_requested_vacancy_identity(address, expected):
    from app.adapters.common import same_posting

    page = httpx.Response(200, request=httpx.Request("GET", "https://example.test/jobs"))
    assert same_posting([address], page, "https://example.test/jobs/123") is expected


def test_related_job_expiry_and_renewal_never_swap_an_existing_planners_inputs(monkeypatch):
    from app.adapters.common import make_job
    from app.scoring.digests import job_match_digest

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])
    url = "https://example.test/jobs/a"
    job_id, _ = store.upsert_job(make_job("test", url, "Planner", description="Volledige omschrijving"))
    original = job_match_digest("test", store.get_job(job_id))
    with store.connect() as con:
        con.execute("UPDATE meta SET value=? WHERE key='source_parser_v3_cutoff'", (job_id,))
    related = {"@type": "JobPosting", "title": "Kok", "url": "/jobs/b", "mainEntityOfPage": url}
    actual = {"@type": "JobPosting", "title": "Planner", "url": url, "description": "Volledige omschrijving"}

    def handler(request):
        if request.url.path == "/index":
            return httpx.Response(200, text=f"<loc>{url}</loc>")
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps([actual, related])}</script>')

    for date in ("2999-01-01", "2020-01-01", "2999-01-01"):
        related["validThrough"] = date
        with store.connect() as con:
            con.execute("DELETE FROM meta WHERE key LIKE 'detail_fetched:%'")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            _scan(client, source)
        assert job_match_digest("test", store.get_job(job_id)) == original


@pytest.mark.parametrize("sibling_date", ["2020-01-01", "2999-01-01"])
@pytest.mark.parametrize("sibling_title", ["Kok", "Planner"])
def test_renamed_planner_is_not_replaced_by_an_unrelated_job(sibling_date, sibling_title):
    from app.adapters.common import make_job

    url = "https://example.test/jobs/a"
    job_id, _ = store.upsert_job(make_job("test", url, "Planner", description="Het plannen van roosters"))
    with store.connect() as con:
        con.execute("UPDATE meta SET value=? WHERE key='source_parser_v3_cutoff'", (job_id,))
    related = {"title": sibling_title, "url": "/jobs/b", "mainEntityOfPage": url, "validThrough": sibling_date,
               "description": "Een andere vacature"}
    actual = {"title": "Senior Planner", "url": url, "description": "Het plannen van roosters"}
    page = httpx.Response(200, request=httpx.Request("GET", url))
    assert jsonld.active_posting([related, actual], page, url, "test") == actual
