import json

import httpx
import pytest
from test_admin_overview import _admin

from app import config, sources, store
from app.adapters import jsonld, local_json
from app.adapters.common import make_job
from app.routers.pages import _last_scan
from scripts import browser_import
from tests.test_ui_templates import render


def _scan(client, source):
    entry = {"items": 0, "new": 0, "updated": 0}
    jsonld.scan(client, source, entry, {"new": 0, "updated": 0})
    return entry


@pytest.mark.parametrize("cap", ["child_limit", "per_page", "detail_cap"])
def test_clipped_scan_cannot_expire_a_live_vacancy(monkeypatch, cap):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index", cap: 1}
    store.sync_sources([source])
    old, _ = store.upsert_job(make_job("test", "https://example.test/old", "Old"))
    with store.connect() as con:
        con.execute("UPDATE jobs SET last_seen='2000-01-01' WHERE id=?", (old,))

    def handler(request):
        if request.url.path == "/index":
            listing = "<sitemapindex><loc>https://example.test/a</loc><loc>https://example.test/b</loc></sitemapindex>"
        elif request.url.path in ("/a", "/b"):
            listing = f"<loc>https://example.test/posting{request.url.path}</loc>"
        else:
            listing = "<html>No posting here</html>"
        return httpx.Response(200, text=listing)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert _scan(client, source)["capped"]
        assert old in {row["id"] for row in store.list_jobs()}
        assert old in {row["id"] for row in store.list_jobs_for_matching()}
        del source[cap]
        assert not _scan(client, source).get("capped")
        assert old not in {row["id"] for row in store.list_jobs()}
        assert old not in {row["id"] for row in store.list_jobs_for_matching()}


def test_read_without_a_job_is_not_repeated_until_the_next_refresh(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    calls = []
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])

    def handler(request):
        if request.url.path == "/index":
            return httpx.Response(200, text="<loc>https://example.test/empty</loc>")
        calls.append(request)
        return httpx.Response(200, text="<html>No vacancy</html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _scan(client, source)
        _scan(client, source)
        assert len(calls) == 1 and not store.list_jobs()
        with store.connect() as con:
            con.execute("UPDATE meta SET value='2000-01-01' WHERE key LIKE 'detail_fetched:%'")
        _scan(client, source)
        assert len(calls) == 2


def test_flagged_sources_keep_their_defaults_with_an_admin_review_notice(client):
    catalogue = {item["id"]: item for item in sources.load_sources()}
    flagged = {"meesterbaan", "eures", "omring", "radboudumc"}
    assert {key for key, item in catalogue.items() if item.get("review_terms")} == flagged
    assert all(catalogue[key]["enabled"] for key in flagged)
    store.sync_sources(list(catalogue.values()))
    notice = "Controleer de toestemming voor automatisch ophalen"
    assert notice not in client.get("/sources").text
    admin = _admin()
    try:
        assert admin.get("/sources").text.count(notice) == len(flagged)
    finally:
        admin.close()


def test_browser_exports_are_importable_in_the_configured_data_directory(monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(config.DATA_DIR))
    catalogue = {item["id"]: item for item in sources.load_sources()}
    for name in (*browser_import.TARGETS, "brandweer-regio", "nationalevacaturebank", "jobbird", "indeed"):
        source = catalogue[name]
        assert source["kind"] == "local-json" and not source["enabled"]
        assert source["file"] == f"imports/{name}.json"
        path = config.DATA_DIR / source["file"]
        payload = {"jobs": [{"title": "Baan", "url": f"https://example.test/{name}"}]}
        if name in browser_import.TARGETS:
            monkeypatch.setattr(browser_import.sys, "argv", ["browser_import.py", name])
            monkeypatch.setattr(browser_import, "scrape", lambda *_, payload=payload: payload)
            assert browser_import.main() == 0
            assert json.loads(path.read_text()) == payload
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload))
        store.sync_sources([source])
        entry = {"items": 0, "new": 0, "updated": 0}
        local_json.scan(None, source, entry, {"new": 0, "updated": 0})
        assert entry["new"] == 1


def test_partial_is_a_successful_round_and_is_labeled_for_the_admin():
    source = {
        "id": "fixture", "name": "Fixture", "last_status": "partial",
        "enabled": True, "kind": "rss", "last_scan_at": "2026-11-06T09:00:00+00:00",
    }
    assert _last_scan([source]) == source["last_scan_at"]
    html = render(
        "sources.html", "/sources", sources=[source], user_sources={"fixture": {"selected": True}},
        jobs_by_source={"fixture": 3}, scan_status="idle", summary=None, counts={"total": 3},
    )
    row = html.select_one(".source-row")
    assert "Deels opgehaald" in row.get_text()
    assert "mislukt" not in row.get_text() and "data-source-trouble" not in row.attrs


@pytest.mark.parametrize("legacy_kind", ["manual", "browser-import"])
def test_legacy_import_upgrades_on_the_first_scan(legacy_kind):
    name = "politie" if legacy_kind == "browser-import" else "indeed"
    sources.DATA_FILE.write_text(f"sources:\n  - id: {name}\n    kind: {legacy_kind}\n    enabled: false\n")
    source = {s["id"]: s for s in sources.load_sources()}[name]
    assert source["kind"] == "local-json" and source["file"] == f"imports/{name}.json"
    assert not source["enabled"]
    assert {s["id"]: s for s in store.load_source_configs()}[name]["kind"] == "local-json"


@pytest.mark.parametrize("kind", [
    "rss", "local-json", "defensie-cms", "html-listing", "html-fondsen", "wp-posts",
    "exenzo-json", "hn-resource", "ats-registry", "getro-html", "eures-json",
])
def test_other_adapters_report_limited_coverage(kind, monkeypatch):
    from app.adapters import ats, registry

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    base = "https://example.test"
    source = {
        "id": "test", "kind": kind, "base_url": base, "feed_url": base, "path": "/listing",
        "link_pattern": "/vacature/", "pages": 1, "hn_ref": "x", "enrich_details": False,
    }
    store.sync_sources([source])
    items = [{"url": f"{base}/vacature/{i}", "title": f"Job {i}", "location": "Amsterdam",
              "link": f"{base}/vacature/{i}", "slug": str(i), "description": "Work", "posted_at": ""}
             for i in range(2)]
    if kind == "local-json":
        folder = config.DATA_DIR / "imports"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "test.json").write_text(json.dumps(items))
    if kind == "ats-registry":
        monkeypatch.setattr(ats, "load_employers", lambda: [{"system": "sample", "slug": "one", "name": "One"}])
        monkeypatch.setitem(ats.SYSTEMS, "sample", lambda *_: items)
    body = {
        "rss": "<rss><item/><item/></rss>",
        "defensie-cms": "<source><item/><item/></source>",
        "wp-posts": json.dumps(items),
        "exenzo-json": json.dumps({"data": items}),
        "hn-resource": "".join(
            f'<section class="vacancy"><a data-govan-action="view-card" href="/vacature/{i}">Planner</a></section>'
            for i in range(2)
        ),
    }.get(kind, '<a href="/vacature/one">One</a><a href="/vacature/two">Two</a>')
    if kind == "getro-html":
        jobs = {"found": [{"slug": str(i), "organization": {"slug": "a"}} for i in range(2)]}
        data = {"props": {"pageProps": {"initialState": {"jobs": jobs}}}}
        body = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'

    class Board:
        def get(self, url, **kwargs):
            return httpx.Response(200, text=body, request=httpx.Request("GET", url))

        def post_json(self, url, payload):
            return httpx.Response(200, json={"jvs": [{"id": "old", "creationDate": 1}]},
                                  request=httpx.Request("POST", url))

    entry = {"items": 0, "new": 0, "updated": 0}
    registry()[kind](Board(), source, entry, {"new": 0, "updated": 0}, 1)
    assert entry["capped"]
    assert store.list_sources()[0]["last_status"] == "partial"


@pytest.mark.parametrize("kind", ["hn-resource", "sitemap-jsonld"])
def test_failed_second_page_or_empty_child_cannot_be_complete(monkeypatch, kind):
    from app.adapters import rijksoverheid

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    root = "https://example.test"
    source = {"id": "test", "kind": kind, "base_url": root, "sitemap_url": root + "/index", "hn_ref": "r1"}
    store.sync_sources([source])

    def handler(request):
        if request.url.path == "/index":
            return httpx.Response(200, text=f"<sitemapindex><loc>{root}/a</loc><loc>{root}/b</loc></sitemapindex>")
        if request.url.path == "/a":
            return httpx.Response(200, text=f"<loc>{root}/job</loc>")
        if request.url.params.get("pagina") == "2":
            return httpx.Response(503)
        if request.url.path == "/vacatures":
            return httpx.Response(200, text='<section class="vacancy"><a data-govan-action="view-card" href="/job">Planner</a></section>')
        return httpx.Response(200, text="maintenance")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        entry = {"items": 0, "new": 0, "updated": 0}
        adapter = jsonld if kind == "sitemap-jsonld" else rijksoverheid
        adapter.scan(client, source, entry, {"new": 0, "updated": 0})
    assert entry["capped"]
    with store.connect() as con:
        assert con.execute("SELECT last_status FROM sources WHERE id='test'").fetchone()[0] == "partial"


def _status(kind, source, board, monkeypatch):
    from app.adapters import registry

    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    store.sync_sources([{"id": "test", "kind": kind}])
    entry = {"items": 0, "new": 0, "updated": 0}
    registry()[kind](board, {"id": "test", "kind": kind, "base_url": "https://example.test", **source}, entry, {"new": 0, "updated": 0})
    return store.list_sources()[0]["last_status"]


def _answers(reply):
    class Board:
        def get(self, url, **kwargs):
            text, headers = reply(url)
            return httpx.Response(200, text=text, headers=headers, request=httpx.Request("GET", url))
    return Board()


@pytest.mark.parametrize(("pages", "shown", "status"), [
    (2, "=1", "ok"), (1, "=1", "partial"), (2, "none", "partial"), (2, "=", "partial"),  # "=": page 1 repeated
    (3, "=2", "partial"),  # an empty first page, then vacancies: the empty page was no end
])
def test_a_paged_listing_is_complete_only_after_a_page_without_vacancies(pages, shown, status, monkeypatch):
    board = _answers(lambda url: ('<a href="/vacature/one">One</a>' if shown in url else "leeg", {}))
    source = {"listing_url": "https://example.test/lijst?p={page}", "link_pattern": "/vacature/", "pages": pages}
    assert _status("html-listing", source, board, monkeypatch) == status


@pytest.mark.parametrize(("total", "status"), [
    ({"X-WP-Total": "2"}, "ok"), ({"X-WP-Total": "5"}, "partial"), ({}, "partial"), ({"X-WP-Total": "0"}, "partial"),
])
def test_a_full_wordpress_page_is_complete_when_the_site_says_that_was_all(total, status, monkeypatch):
    items = [{"link": f"https://example.test/vacature/{i}", "title": {"rendered": f"Job {i}"}} for i in range(2)]
    board = _answers(lambda url: (json.dumps(items), total))
    assert _status("wp-posts", {"path": "/wp-json/wp/v2/posts", "per_page": 2}, board, monkeypatch) == status



def test_a_closed_vacancy_that_redirects_to_its_overview_is_not_stored_as_a_vacancy(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index", "html_fallback": True}
    store.sync_sources([source])

    def handler(request):
        path = request.url.path
        if path == "/index":
            return httpx.Response(200, text="<loc>https://example.test/vacatures/gesloten</loc><loc>https://example.test/vacatures/open</loc>")
        if path == "/vacatures/gesloten":
            return httpx.Response(302, headers={"location": "https://example.test/vacatures"})
        heading = "Alle vacatures" if path == "/vacatures" else "Planner"
        # The list page shows another job's data: that must not be stored under the closed address.
        other = '<script type="application/ld+json">{"@type": "JobPosting", "title": "Andere baan", "description": "x"}</script>'
        return httpx.Response(200, text=f"<html><h1>{heading}</h1><p>Tekst over het werk.</p>{other if path == '/vacatures' else ''}</html>")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        _scan(client, source)
    assert [row["title"] for row in store.list_jobs()] == ["Planner"]


def test_an_overview_is_a_list_above_the_vacancy_not_a_shorter_address_or_another_site():
    from app.adapters.common import overview_instead

    def landed(asked, got):
        return overview_instead(httpx.Response(200, request=httpx.Request("GET", got)), asked)

    assert landed("https://example.test/vacatures/gesloten", "https://www.example.test/vacatures")  # www added on the way
    assert landed("https://example.test/vacatures/gesloten", "https://example.test/")
    assert not landed("https://example.test/vacature/123/planner", "https://example.test/vacature/123")  # the same vacancy
    assert not landed("https://example.test/vacatures/open", "https://example.test/vacatures/open")
    assert not landed("https://example.test/vacatures/a", "https://elders.test/vacatures")
    # A list under its own name, not above the vacancy: the page's heading there is no vacancy title either.
    assert landed("https://example.test/vacature/planner-12", "https://example.test/vacatures")
    assert landed("https://Example.test/nl/vacatures/planner", "https://example.test/Vacatures/")  # letter case is no difference
    assert not landed("https://example.test/vacature/12", "https://example.test/vacatures?id=12")  # may still be the vacancy
    assert not landed("https://example.test/vacatures/Planner/Utrecht", "https://example.test/vacatures/planner")  # as before
    assert landed("https://example.test/vacature?id=12", "https://example.test/vacature")
    assert not landed("https://example.test/vacature?id=12", "https://example.test/vacature?id=12&taal=nl")
    assert not landed("https://example.test/vacature/planner?bron=x", "https://example.test/vacature/planner")  # the same vacancy
    assert not landed("https://example.test/planner-oud/vacature", "https://example.test/planner/vacature")  # moved, still a vacancy
    # A list shows other jobs; one posting that names this very address is the vacancy under a shorter address.
    from app.adapters.common import same_posting

    page = httpx.Response(200, request=httpx.Request("GET", "https://example.test/vacature/planner"))
    asked = "https://example.test/vacature/planner/amsterdam"
    assert same_posting([{"@id": asked}], page, asked) and same_posting([{"url": asked + "/"}], page, asked)
    # A list page may feature one job under its own address: the address landed on proves nothing.
    assert not same_posting([{"url": "https://example.test/vacature/planner/"}], page, asked)
    assert not same_posting([{"url": "https://example.test/vacature/kok"}], page, asked)
    assert not same_posting([{"url": asked}, {"url": "https://example.test/vacature/kok"}], page, asked) and not same_posting([], page, asked)


def test_a_vacancy_under_a_shorter_address_is_also_read_with_a_raw_line_break(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/index"}
    store.sync_sources([source])
    asked = "https://example.test/vacature/planner/utrecht"
    data = {"@type": "JobPosting", "title": "Planner", "url": asked, "description": "Regel een\nregel twee over het werk."}
    page = f'<script type="application/ld+json">{json.dumps(data)}</script>'.replace("\\n", "\n")  # a raw line break
    assert jsonld.jsonld_jobs(page) == []

    def handler(request):
        if request.url.path == "/index":
            return httpx.Response(200, text=f"<loc>{asked}</loc>")
        if request.url.path.endswith("/utrecht"):
            return httpx.Response(302, headers={"location": "/vacature/planner"})
        return httpx.Response(200, text=page)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        _scan(client, source)
    assert [row["title"] for row in store.list_jobs()] == ["Planner"]


def test_structured_data_with_a_raw_line_break_is_read_where_the_page_was_dropped(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    page = ('<html><h1>Paginatitel</h1><script type="application/ld+json">{"@type": "JobPosting", "title": "Planner", '
            '"description": "Regel een\nregel twee over het werk in het team."}</script></html>')
    # Read strictly it gives nothing, as before: where a fallback text was stored, that vacancy keeps its text.
    assert jsonld.jsonld_jobs(page) == [] and [item["title"] for item in jsonld.jsonld_jobs(page, lenient=True)] == ["Planner"]
    titles = {}
    for name, extra in (("zonder", {}), ("met", {"html_fallback": True})):
        source = {"id": name, "kind": "sitemap-jsonld", "sitemap_url": f"https://example.test/{name}/index", **extra}
        store.sync_sources([source])

        def handler(request, name=name):
            if request.url.path.endswith("/index"):
                return httpx.Response(200, text=f"<loc>https://example.test/{name}/vacature</loc>")
            return httpx.Response(200, text=page)

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            _scan(client, source)
        titles[name] = [row["title"] for row in store.list_jobs() if row["source_id"] == name]
    assert titles == {"zonder": ["Planner"], "met": ["Planner"]}
    # A vacancy that is known keeps being read this way: otherwise it would stop being seen while still online.
    import time

    seen = next(row["last_seen"] for row in store.list_jobs() if row["source_id"] == "zonder")
    with store.connect() as con:  # as if the page was last read long ago
        con.execute("DELETE FROM meta WHERE key LIKE 'detail_fetched:%'")
    time.sleep(0.01)
    source = {"id": "zonder", "kind": "sitemap-jsonld", "sitemap_url": "https://example.test/zonder/index"}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, text="<loc>https://example.test/zonder/vacature</loc>" if request.url.path.endswith("/index") else page))) as client:
        _scan(client, source)
    assert next(row["last_seen"] for row in store.list_jobs() if row["source_id"] == "zonder") > seen


def test_one_malformed_link_skips_that_page_only():
    from app.adapters import common

    class Client:
        def get(self, url, **kwargs):
            raise httpx.InvalidURL("Invalid non-printable ASCII character in URL")

    entry = {}
    assert common.safe_detail_get(Client(), "https://example.test/a\x00b", entry) is None
    assert entry == {"details_skipped": 1}


def test_a_listing_link_is_requested_as_html_writes_it(monkeypatch):
    from app.adapters import html_listing

    monkeypatch.setattr(html_listing.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "html-listing", "base_url": "https://example.test", "path": "/lijst",
              "link_pattern": r"/vacature\?"}
    store.sync_sources([source])
    asked = []

    def handler(request):
        if request.url.path == "/lijst":
            return httpx.Response(200, text='<a href="/vacature?id=1&amp;taal=nl">Planner</a>')
        asked.append(str(request.url))
        return httpx.Response(200, text="<html><h1>Planner</h1><p>Tekst.</p></html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        html_listing.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})
    assert asked == ["https://example.test/vacature?id=1&taal=nl"]


def test_a_detail_service_that_is_down_is_not_asked_for_every_item(monkeypatch):
    from app.adapters import defensie

    monkeypatch.setattr(defensie.time, "sleep", lambda _: None)
    asked, answer = [], [None]  # None: the service failed; an empty list: this vacancy simply has no details
    monkeypatch.setattr(defensie, "_defensie_component_payloads", lambda client, path: asked.append(path) or answer[0])
    items = "".join(
        f"<item><unique_id>{n}</unique_id><title>Functie {n}</title><url>https://example.test/vacatures/f{n}</url></item>"
        for n in range(9)
    )
    source = {"id": "test", "kind": "defensie-cms", "feed_url": "https://example.test/feed", "per_page": 20}
    store.sync_sources([source])
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=f"<source><items>{items}</items></source>"))) as client:
        defensie.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})
        assert len(asked) == defensie.DETAIL_FAILURE_LIMIT and len(store.list_jobs()) == 9  # the feed itself is still read
        # Vacancies without details are no outage: they must not keep the ones after them from being read.
        asked.clear()
        answer[0] = []
        defensie.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})
        assert len(asked) == 9


def test_failing_parts_of_a_detail_page_count_as_the_detail_service_being_down():
    from app.adapters import defensie

    def handler(request):
        if request.url.path.endswith("/routing/route"):
            return httpx.Response(200, json={"data": {"components": [{"id": "a"}, {"id": "b"}]}})
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert defensie._defensie_component_payloads(client, "/vacatures/f1") is None

    def missing(request):  # a vacancy that simply has no such parts is no outage
        if request.url.path.endswith("/routing/route"):
            return httpx.Response(200, json={"data": {"components": [{"id": "a"}]}})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(missing)) as client:
        assert defensie._defensie_component_payloads(client, "/vacatures/f1") == []


def test_a_stored_vacancy_keeps_its_full_text_while_the_detail_service_is_down(monkeypatch):
    from app.adapters import defensie
    from app.adapters.common import make_job

    monkeypatch.setattr(defensie.time, "sleep", lambda _: None)
    monkeypatch.setattr(defensie, "_defensie_component_payloads", lambda client, path: None)
    source = {"id": "test", "kind": "defensie-cms", "feed_url": "https://example.test/feed", "per_page": 20}
    store.sync_sources([source])
    full = "De volledige tekst van de pagina, zoals die eerder is gelezen en beoordeeld."
    store.upsert_job(make_job(source_id="test", url="https://example.test/vacatures/f1", title="Functie 1", description=full,
                              location="Utrecht"))  # the place the detail page gave
    feed = ("<source><items>" + "".join(
        f"<item><unique_id>{n}</unique_id><title>Functie {n}</title><url>https://example.test/vacatures/f{n}</url>"
        "<short_intro>Voor onze afdeling in Den Helder zoeken wij een planner.</short_intro></item>"
        for n in (1, 2)) + "</items></source>")
    offered, real = {}, store.upsert_job
    monkeypatch.setattr(store, "upsert_job", lambda job: offered.update({job["title"]: job["description"]}) or real(job))
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=feed))) as client:
        defensie.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})
    # The feed's own short text is not offered for a vacancy that is stored; a new one comes in with what there is.
    assert offered["Functie 1"] == "" and offered["Functie 2"]
    stored = {row["title"]: row for row in store.list_jobs()}
    assert (stored["Functie 1"]["description"], stored["Functie 1"]["location"]) == (full, "Utrecht")  # not the feed's place
    assert stored["Functie 2"]["location"] == "Den Helder"


@pytest.mark.parametrize("outage", ["http", "route", "part"])
def test_partial_detail_outage_preserves_assessed_content(monkeypatch, outage):
    from app.adapters import defensie
    from app.adapters.common import make_job

    monkeypatch.setattr(defensie.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "defensie-cms", "feed_url": "https://example.test/feed"}
    store.sync_sources([source])
    url = "https://example.test/vacatures/f1"
    job = make_job("test", url, "Planner", description="Volledige omschrijving " * 5)
    job_id, _ = store.upsert_job(job)

    def serve(request):
        if request.url.path.endswith("/routing/route") and outage == "route":
            return httpx.Response(200, text="<html>Onderhoud</html>")
        if request.url.path == "/feed":
            return httpx.Response(200, text=f"<source><item><title>Planner</title><url>{url}</url></item></source>")
        if request.url.path.endswith("/routing/route"):
            return httpx.Response(200, json={"data": {"components": [{"id": "a"}, {"id": "b"}]}})
        if request.url.params["component_id"] == "a":
            return httpx.Response(200, json={"data": {"menu": "home"}})
        if outage == "part":
            return httpx.Response(200, text="<html>Onderhoud</html>")
        return httpx.Response(503)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        entry = {"items": 0, "new": 0, "updated": 0}
        defensie.scan(client, source, entry, {"new": 0, "updated": 0})
    assert entry["items"] == 1
    row = store.get_job(job_id)
    assert row["description"] == job["description"]
    assert row["content_hash"] == job["content_hash"]


@pytest.mark.parametrize("outage", ["gone", "missing_part", "not_object", "empty_part", "invalid_list", "down"])
def test_defensie_preserves_previous_details_but_feed_only_entries_can_change(monkeypatch, outage):
    from app.adapters import defensie
    from app.scoring.digests import job_match_digest

    monkeypatch.setattr(defensie.time, "sleep", lambda _: None)
    source = {"id": "test", "kind": "defensie-cms", "feed_url": "https://example.test/feed"}
    store.sync_sources([source])
    refresh = False

    def serve(request):
        if request.url.path == "/feed":
            place = "Amsterdam" if refresh else "Groningen"
            return httpx.Response(200, text="<source>" + "".join(
                f"<item><title>Planner</title><url>https://example.test/{n}</url>"
                f"<short_intro>Standplaats: {place}</short_intro></item>" for n in ("rich", "feed")
            ) + "</source>")
        if request.url.path.endswith("/routing/route"):
            if refresh and outage == "invalid_list":
                return httpx.Response(200, json={"data": {"components": {"id": 5}}})
            if request.url.params["href"] == "/feed" or (refresh and outage in ("gone", "down")):
                return httpx.Response(503 if refresh and outage == "down" else 404)
            return httpx.Response(200, json={"data": {"components": [{"id": "a"}, {"id": "b"}]}})
        if request.url.params["component_id"] == "a":
            return httpx.Response(200, json={"data": {"body": "Eerste lange paragraaf met een toelichting op het werk."}})
        if refresh:
            if outage == "empty_part":
                return httpx.Response(200, json={"data": {}})
            return httpx.Response(404) if outage == "missing_part" else httpx.Response(200, json={"data": None})
        return httpx.Response(200, json={"data": {"city": "Utrecht", "body": "De tweede lange paragraaf over de functie en het team."}})

    def scan():
        with httpx.Client(transport=httpx.MockTransport(serve)) as client:
            defensie.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})
        return {row["url"].split("/")[-1]: row for row in store.list_jobs()}

    first = scan()
    assert first["rich"]["location"] == "Utrecht" and "tweede" in first["rich"]["description"]
    with store.connect() as con:
        con.execute("DELETE FROM meta WHERE key LIKE 'detail_fetched:%'")
    refresh = True
    second = scan()
    assert job_match_digest("test", first["rich"]) == job_match_digest("test", second["rich"])
    assert second["rich"]["description"] == first["rich"]["description"]
    assert second["feed"]["location"] == "Amsterdam" and "Amsterdam" in second["feed"]["description"]
