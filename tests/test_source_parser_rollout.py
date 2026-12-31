"""New extraction is opt-in by first ingestion, never by last scan time."""

import hashlib
import json

import httpx
import pytest

from app import job_import, store, vacancy_text
from app.adapters import jsonld, rss, wordpress
from app.adapters.common import make_job, page_text, strip_html
from app.scoring.digests import job_match_digest
from app.store.ingestion import legacy_extraction

BASE = "https://example.test"
SOURCE = {"id": "test", "kind": "sitemap-jsonld", "sitemap_url": f"{BASE}/sitemap"}
LIST = "Intro<ul><li>Een <b>heldere</b> taak</li><li>Nog een taak</li></ul>Slot"
BULLETS = "Intro\n• Een heldere taak\n• Nog een taak\nSlot"


def _scan(adapter, source, handler):
    store.sync_sources([source])
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        adapter.scan(client, source, {"items": 0, "new": 0, "updated": 0}, {"new": 0, "updated": 0})


def _script(data):
    return '<script type="application/ld+json">' + json.dumps(data) + "</script>"


def _posting(title, url):
    return {
        "@type": "JobPosting",
        "url": url,
        "title": title,
        "jobLocation": {"address": {"addressLocality": "Amersfoort", "addressRegion": "Utrecht"}},
        "description": LIST,
    }


def _refresh():
    with store.connect() as con:
        con.execute("DELETE FROM meta WHERE key LIKE 'detail_fetched:%'")


def _key(row):
    return job_match_digest("synthetic-profile", row)


def test_legacy_rows_keep_paid_keys_but_source_edits_still_apply(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    old = f"{BASE}/old?a=1&amp;b=2"
    new = f"{BASE}/new?a=1&b=2"
    old_id, _ = store.upsert_job(make_job(
        "test", old, "Related", location="Amersfoort, Utrecht", description="Intro Een heldere taak Nog een taak Slot"
    ))
    original = _key(store.get_job(old_id))
    calls = []
    related = "Related"

    def handler(request):
        if request.url.path == "/sitemap":
            return httpx.Response(200, text=f"<loc>{old}</loc><loc>{new.replace('&', '&amp;')}</loc>")
        calls.append(str(request.url))
        graph = [_posting("Actual", str(request.url)), _posting(related, f"{BASE}/related")]
        return httpx.Response(200, text=_script({"@graph": graph}))

    _scan(jsonld, SOURCE, handler)
    assert calls == [old, new]
    assert _key(store.get_job(old_id)) == original
    jobs = {row["url"]: row for row in store.list_jobs()}
    assert set(jobs) == {old, new}
    assert (jobs[new]["title"], jobs[new]["location"], jobs[new]["description"]) == ("Actual", "Amersfoort", BULLETS)
    assert legacy_extraction(old) and not legacy_extraction(new)
    _refresh()
    _scan(jsonld, SOURCE, handler)
    assert _key(store.get_job(old_id)) == original
    assert _key(store.get_job(jobs[new]["id"])) == _key(jobs[new])
    related = "Changed by the source"
    _refresh()
    _scan(jsonld, SOURCE, handler)
    assert store.get_job(old_id)["title"] == related
    assert _key(store.get_job(old_id)) != original


def test_structured_data_decodes_entities_after_parsing_and_prefers_page_url():
    data = _posting("Team &quot;Groen&quot;", "/actual")
    data["hiringOrganization"] = {"name": "R&amp;D"}
    data["description"] = "Bekijk &quot;de rol&quot;."
    head = _posting("Head", "/other")
    html = _script([head, data, _posting("Last", "/last")])
    found = jsonld.jsonld_jobs(html, f"{BASE}/actual")
    assert found[0]["title"] == 'Team "Groen"'
    assert jsonld.jsonld_company(found[0]) == "R&D"
    assert strip_html(found[0]["description"]) == 'Bekijk "de rol".'
    assert jsonld.jsonld_jobs(html, legacy=True) == []
    assert jsonld.jsonld_jobs(html)[0]["title"] == "Head"
    assert jsonld.jsonld_location({"jobLocation": {"address": "Amsterdam, Utrecht"}})[0] == "Amsterdam, Utrecht"
    offices = {"jobLocation": [data["jobLocation"], {"address": {"addressLocality": "Amsterdam"}}]}
    assert jsonld.jsonld_location(offices)[0] == "Amersfoort, Amsterdam"
    assert jsonld._locs("<loc><![CDATA[https://example.test/?x=1&amp;y=2]]></loc>") == [
        "https://example.test/?x=1&amp;y=2"
    ]


def test_private_reimport_keeps_its_own_parser_per_owner(monkeypatch):
    old, new = f"{BASE}/old", f"{BASE}/new"
    old_id, _ = store.upsert_job(make_job(
        store.import_source(), job_import._private_url(old, ""), "Private", location="Amersfoort, Utrecht",
        description="Intro Een heldere taak Nog een taak Slot",
    ))
    key = _key(store.get_job(old_id))

    def answer(_client, url):
        if url.endswith("/robots.txt"):
            return httpx.Response(404)
        return httpx.Response(200, text=_script(_posting("Private", url)))

    monkeypatch.setattr(job_import, "_get", answer)
    assert job_import.add(job_import.fetch_page(old), old) == old_id
    assert _key(store.get_job(old_id)) == key
    assert job_import.fetch_page(new)["location"] == "Amersfoort"


def test_html_and_wordpress_preserve_lists_and_ignore_vacature_as_a_company():
    old, new = f"{BASE}/legacy", f"{BASE}/new"
    store.upsert_job(make_job("test", old, "Planner", company="Vacature"))
    assert page_text(LIST) == strip_html(LIST) == BULLETS
    assert vacancy_text.structure(BULLETS)["sections"][0]["items"] == ["Een heldere taak", "Nog een taak"]
    item = {"title": "Vacature: Planner", "content": LIST}
    for url, expected in ((old, "Vacature"), (new, "")):
        row = wordpress.normalize_wp_item(SOURCE, {**item, "link": url})
        assert row["company"] == expected and row["title"] == "Planner"
        assert ("•" in row["description"]) == (url == new)


def test_rss_uses_full_content_on_new_vacancies_only():
    old, new = f"{BASE}/prior", f"{BASE}/new"
    old_id, _ = store.upsert_job(make_job("test", old, "Planner", description="Summary"))
    key = _key(store.get_job(old_id))
    feed = '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">' + "".join(
        f"<item><title>Planner</title><link>{url}</link><description>Summary</description>"
        f"<content:encoded><![CDATA[{LIST}]]></content:encoded></item>" for url in (old, new)
    ) + "</rss>"
    source = {"id": "test", "kind": "rss", "feed_url": BASE}
    _scan(rss, source, lambda _request: httpx.Response(200, text=feed))
    assert _key(store.get_job(old_id)) == key
    assert {row["url"]: row["description"] for row in store.list_jobs()} == {old: "Summary", new: BULLETS}


@pytest.mark.parametrize(("notation", "hours"), [
    ("24 t/m 32 uur", "24-32 uur"),
    ("24 uur tot 32 uur", "24-32 uur"),
    ("24—32 uur", "24-32 uur"),
    ("28u per week", "28 uur"),
    ("24-32u", "24-32 uur"),
    ("28 hrs per week", "28 uur"),
])
def test_additional_hour_notation_is_only_stored_for_new_jobs(notation, hours):
    old, new = f"{BASE}/old", f"{BASE}/new"
    store.upsert_job(make_job("test", old, "Planner"))
    assert make_job("test", old, "Planner", description=notation)["hours"] == ""
    assert make_job("test", new, "Planner", description=notation)["hours"] == hours
    assert dict(vacancy_text.facts_of(notation))["Uren"] == notation.removesuffix(" per week")
    assert make_job("test", new, "Planner", description="Wij reageren binnen 24 hrs")["hours"] == ""


@pytest.mark.parametrize(("text", "level", "deadline"), [
    ("mbo niveau 4. Reageren kan tot en met 1 mei 2027", "mbo niveau 4", "1 mei 2027"),
    ("hbo/wo. Solliciteren t/m 02-03-2027", "hbo/wo", "02-03-2027"),
    ("bachelor. Apply by 2027-02-01", "bachelor", "2027-02-01"),
])
def test_extended_fact_notation_keeps_legacy_display(text, level, deadline):
    assert dict(vacancy_text.facts_of(text)) == {"Niveau": level, "Reageer voor": deadline}
    assert vacancy_text.apply_by(text) == deadline
    assert not vacancy_text.facts_of(text, legacy=True)
    assert not vacancy_text.apply_by(text, legacy=True)


def test_explicit_ranges_without_a_unit_and_abbreviated_clock_times():
    url = f"{BASE}/new"
    assert make_job("test", url, "Planner", hours="24 t/m 32")["hours"] == "24-32 uur"
    assert "Uren" not in dict(vacancy_text.facts_of("Het gesprek is om 17u."))


def test_changed_workweek_is_updated_even_when_the_notation_changes():
    url = f"{BASE}/new"
    job_id, _ = store.upsert_job(make_job("test", url, "Planner", description="24 t/m 32 uur"))
    assert store.get_job(job_id)["hours"] == "24-32 uur"
    store.upsert_job(make_job("test", url, "Planner", description="36 uur per week"))
    assert store.get_job(job_id)["hours"] == "36 uur"


def test_application_deadlines_use_the_same_boundary_as_source_extraction():
    from app import applications

    text = "Solliciteren t/m 03-04-2027"
    old, _ = store.upsert_job(make_job("test", f"{BASE}/old", "Old", description=text))
    assert legacy_extraction(f"{BASE}/old")
    new, _ = store.upsert_job(make_job("test", f"{BASE}/new", "New", description=text))
    for job_id in (old, new):
        store.update_job_status(job_id, "saved")
    deadlines = {card["job"]["id"]: card["apply_by"] for column in applications.board() for card in column["cards"]}
    assert deadlines == {old: "", new: "03-04-2027"}


def test_page_id_wins_even_with_an_external_application_url():
    actual = _posting("Actual", "https://apply.example.test/apply")
    actual["mainEntityOfPage"] = {"@id": f"{BASE}/actual"}
    html = _script([_posting("Related", "/related"), actual])
    assert jsonld.jsonld_jobs(html, f"{BASE}/actual")[0]["title"] == "Actual"


def _upgrade():
    # Simulate the last start on v2, then boot twice with the new parser.
    with store.connect() as con:
        con.execute("DELETE FROM meta WHERE key='source_parser_v3_cutoff'")
    store.init_db()


def test_v3_rescans_preserve_v2_keys_and_only_new_urls_gain_the_new_fields(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    old, new = f"{BASE}/v2", f"{BASE}/v3"
    raw = "Standplaats: Goes, Zeeland; " + "Je plant voor caf&amp;eacute; A &amp;amp; B. " * 22
    description = strip_html(raw)
    title = "Planner"

    def handler(request):
        if request.url.path == "/sitemap":
            return httpx.Response(200, text=f"<loc>{old}</loc><loc>{new}</loc>")
        return httpx.Response(200, text=_script({
            "@type": "JobPosting", "title": title, "description": raw, "workHours": "24–32 uur per week",
        }))

    assert not legacy_extraction(old)
    original = make_job("test", old, title, location="Zeeland")
    old_id, _ = store.upsert_job({**original, "description": description,
                                 "content_hash": hashlib.sha256(f"{title}:{description}".encode()).hexdigest()})
    key = _key(store.get_job(old_id))
    _upgrade()
    for _ in range(2):
        _refresh()
        _scan(jsonld, SOURCE, handler)
        jobs = {row["url"]: row for row in store.list_jobs()}
        assert _key(jobs[old]) == key and not jobs[old]["hours"]
        assert jobs[new]["hours"] == "24-32 uur" and "café A & B" in jobs[new]["description"]
        assert jobs[new]["location"] == "Goes"
        store.init_db()
    title = "Nieuwe functie"
    _refresh()
    _scan(jsonld, SOURCE, handler)
    assert store.get_job(old_id)["title"] == title


def test_v3_preserves_fallback_even_when_v2_could_read_other_boards(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    old, new = f"{BASE}/v2", f"{BASE}/v3"
    assert not legacy_extraction(old)
    old_id, _ = store.upsert_job(make_job("test", old, "Pagina", description="Pagina"))
    original = _key(store.get_job(old_id))
    _upgrade()

    def handler(request):
        if request.url.path == "/sitemap":
            return httpx.Response(200, text=f"<loc>{old}</loc><loc>{new}</loc>")
        return httpx.Response(200, text='<h1>Pagina</h1><script type="application/ld+json">'
                              '{"@type":"JobPosting","title":"Planner","description":"team\nwerk"}</script>')

    _scan(jsonld, {**SOURCE, "html_fallback": True}, handler)
    assert _key(store.get_job(old_id)) == original
    assert {row["url"]: row["title"] for row in store.list_jobs()} == {old: "Pagina", new: "Planner"}


def test_v3_feed_entities_and_place_spellings_are_stable_across_upgrade():
    old, new = f"{BASE}/v2", f"{BASE}/v3"
    assert not legacy_extraction(old)
    old_id, _ = store.upsert_job(make_job("test", old, "R&amp;D", description="Standplaats: s-Gravenhage"))
    original = _key(store.get_job(old_id))
    _upgrade()
    feed = "<rss>" + "".join(
        f"<item><title><![CDATA[R&amp;D]]></title><link>{url}</link>"
        "<description>Standplaats: s-Gravenhage</description></item>" for url in (old, new)
    ) + "</rss>"
    _scan(rss, {"id": "test", "kind": "rss", "feed_url": BASE}, lambda _: httpx.Response(200, text=feed))
    assert _key(store.get_job(old_id)) == original
    job = next(row for row in store.list_jobs() if row["url"] == new)
    assert (job["title"], job["location"]) == ("R&D", "'s-Gravenhage")


@pytest.mark.parametrize("value", ["9-17", "9-17 uur", "8 uur per dag", "09:30 uur", "32 per week", 36, [], "90 uur per week",
                                   "9 tot 17 uur per weekdag", "7 hours per weekday", "32 uur per weekend"])
def test_work_hours_needs_an_explicit_week_and_unit(value):
    assert not make_job("test", BASE, "Planner", work_hours=value)["hours"]


def test_v3_flattened_province_does_not_invent_a_commute():
    for text in ("Standplaats: Goes, Zeeland\nJe werkt er iedere dag.", "Standplaats: Goes, Zeeland - Netherlands"):
        assert make_job("test", BASE, "Planner", description=strip_html(text))["location"] == "Goes"
    assert not make_job("test", BASE, "Planner", description="Locatie: een locatie in Zeeland")["location"]


def test_v3_enriched_text_and_unknown_entities(monkeypatch):
    from app.adapters import defensie
    from app.adapters.common import decode_entities

    assert decode_entities("A &copycat; &notable; &#233;") == "A &copycat; &notable; é"
    monkeypatch.setattr(defensie.time, "sleep", lambda _: None)
    monkeypatch.setattr(defensie, "_defensie_component_payloads", lambda *_: [
        {"data": {"body": "Een mooie functie als planner bij Caf&amp;eacute; A &amp;amp; B"}}])
    source = {"id": "test", "kind": "defensie-cms", "feed_url": f"{BASE}/feed"}
    feed = f"<item><title>Planner</title><url>{BASE}/jobs/1</url></item>"
    _scan(defensie, source, lambda _: httpx.Response(200, text=feed))
    assert "Café A & B" in store.list_jobs()[0]["description"]


def test_v2_no_fallback_redirect_is_checked_before_lenient_parsing(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    url = f"{BASE}/jobs/abc"
    assert not legacy_extraction(url)
    job_id, _ = store.upsert_job(make_job("test", url, "Ongewijzigd"))
    key = _key(store.get_job(job_id))
    _upgrade()

    def handler(request):
        if request.url.path == "/sitemap":
            return httpx.Response(200, text=f"<loc>{url}</loc>")
        return httpx.Response(200, request=httpx.Request("GET", f"{BASE}/jobs"), text=(
            '<script type="application/ld+json">{"@type":"JobPosting","url":"' + url +
            '","title":"Anders","description":"team\nwerk"}</script>'))

    monkeypatch.setattr(jsonld, "safe_detail_get", lambda *args: handler(httpx.Request("GET", url)))
    _scan(jsonld, SOURCE, handler)
    assert _key(store.get_job(job_id)) == key
