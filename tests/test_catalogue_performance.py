"""One catalogue pass per list, restricted to visible rows and current evidence."""

import hashlib
import json
from collections import Counter

import pytest

from app import geo, onboarding, profile, store, tenancy
from app.scoring import eligibility, signals
from app.store import catalogue
from tests.test_jobs_page import add_job, soup


def _posting(url, source="other", body="Werk op de servicebalie.", hours="28 uur"):
    job, _ = store.upsert_job({
        "title": "Planner", "company": "Testbedrijf", "location": "Amsterdam", "description": body,
        "hours": hours, "url": url, "content_hash": url, "source_id": source,
    })
    return job


def _ids(rows):
    return {row["id"] for row in rows}


@pytest.mark.parametrize("historical", [True, False])
def test_list_counts_slider_and_page_evaluate_hash_and_eligibility_at_most_once(client, monkeypatch, historical):
    profile.write_preferences({"hard_filters": {"hours_min": 24, "hours_max": 32}})
    for index in range(13):
        add_job(f"Planner{index}", rank=index)
    add_job("Ver", location="far", rank=100)
    if historical:
        # Before the first worker pass the SQL must fall back to the same parsers.
        with store.connect() as con:
            con.execute("DELETE FROM meta WHERE key GLOB 'list:v*:*'")
    calls = Counter()
    statements = []
    connect = catalogue.connect

    def counted():
        con = connect()
        con.set_trace_callback(statements.append)

        def eligible(*args):
            calls["eligible"] += 1
            return not eligibility.reasons(*args)

        def digest(text):
            calls["hash"] += 1
            return hashlib.sha256(text.encode()).digest()

        con.create_function("meets_limits", 5, eligible, deterministic=True)
        con.create_function("body_id", 1, digest, deterministic=True)
        return con

    monkeypatch.setattr(catalogue, "connect", counted)
    html = soup(client.get("/jobs?status=new&per_page=10&page=5"))
    assert "13 resultaten" in html.get_text()
    assert "1 buiten je reisbereik verborgen" in html.get_text()
    assert len(html.select(".vacancy-row")) == 3
    stops = json.loads(html.select_one("[data-reach-counts]")["data-reach-counts"])
    assert stops["30"] == 13 and stops["120"] == 14
    assert calls == ({"eligible": 14, "hash": 14} if historical else {})
    assert sum("ROW_NUMBER()" in q for q in statements) == 1
    with store.connect() as con:
        assert not con.execute("SELECT name FROM sqlite_master WHERE name='shortlist'").fetchone()


def test_selection_reuse_never_changes_pages_counters_or_votes():
    first = _posting("https://first.test/job")
    _posting("https://second.test/job")
    other = add_job("Planner 2")
    store.set_job_vote(first, -1)
    filters = {"hours": "24-32"}
    with catalogue.selection("planner", list_filters=filters, reuse=True) as selected:
        assert selected.status_counts() == store.job_status_counts("planner", list_filters=filters)
        assert selected.status_counts(only_unvoted=True) == {"new": (1, 0)}
        assert _ids(selected.page(20, only_unvoted=True)) == {other}
        assert selected.page(1, offset=1)[0]["id"] == store.list_jobs_page(1, 1, query_text="planner")[0]["id"]
        assert selected.reach_counts([geo.home()], "new") == [2]
        assert selected.reach_counts([geo.home()], "saved") == [0]


def test_preview_is_sql_only_when_no_extra_conditions_and_narrow_otherwise(monkeypatch):
    first = _posting("https://first.test/job")
    _posting("https://second.test/job")
    voted = add_job("Handelaar")
    store.set_job_vote(voted, 1)
    _posting("https://private.test/job", source="import:other", body="andere vacature")
    settings = profile.read_preferences()
    statements = []
    connect = store.jobs.connect

    def traced():
        con = connect()
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(store.jobs, "connect", traced)
    assert store.count_catalogue(settings) == 1
    assert any(q.startswith("SELECT COUNT(*)") and "ROW_NUMBER()" in q for q in statements)
    rows = []
    assert store.count_catalogue(settings, lambda job: rows.append(dict(job)) or True) == 1
    assert rows[0]["title"] == "Planner"
    assert not ({"description", "url", "match_reason", "travel_json"} & rows[0].keys())

    settings["home"] = onboarding.proposed_home("Amsterdam", 30, ["ov"])
    key = store.travel_key(signals._home_key(settings["home"]), store.get_job(first))
    store.set_job_travel(first, key, json.dumps({"transit_min": 12}))
    rows.clear()
    assert store.count_catalogue(settings, lambda job: rows.append(dict(job)) or True) == 1
    assert rows[0]["travel_key"] == key and rows[0]["description"] is None
    settings["home"] = onboarding.proposed_home("Utrecht", 30, ["ov"])
    rows.clear()
    assert store.count_catalogue(settings, lambda job: rows.append(dict(job)) or True) == 1
    assert rows[0]["travel_json"] is None and rows[0]["description"] == "Werk op de servicebalie."


def test_foreign_pasted_text_never_enters_a_travel_batch_or_empty_state():
    private = _posting("https://private.test/job", source="import:other")
    assert not store.has_jobs()
    assert not store.jobs_missing_travel("home", limit=1)
    public = add_job("Planner 2")
    mine = _posting("https://mine.test/job", source=store.import_source())
    assert _ids(store.jobs_missing_travel("home")) == {mine, public}
    with tenancy.scope({"id": "other"}):
        assert _ids(store.jobs_missing_travel("home", limit=10)) == {private, public}


@pytest.mark.parametrize("change", ["home", "content_hash", "location", "lat"])
def test_stale_estimates_are_unknown_in_sql_and_cached_recommendations(change):
    settings = onboarding.proposed_home("Amsterdam", 30, ["ov"])
    profile.write_preferences({"home": settings})
    job = add_job()
    key = store.travel_key(signals._home_key(geo.home()), store.get_job(job))
    store.set_job_travel(job, key, json.dumps({"transit_min": 120}))
    assert not store.list_jobs_page(10, within_travel=True)
    if change == "home":
        profile.write_preferences({"home": onboarding.proposed_home("Utrecht", 30, ["ov"])})
    else:
        with store.connect() as con:
            con.execute(f"UPDATE jobs SET {change}=? WHERE id=?", (51.234 if change == "lat" else "new", job))
    assert _ids(store.list_jobs_page(10, within_travel=True)) == {job}
    assert store.job_status_counts() == {"new": (1, 0)}
    assert store.reach_counts([geo.home()]) == [1]
    assert _ids(store.jobs.cached_recommendations([job])) == {job}
    assert store.get_job(job)["travel_key"] == key  # read-only


def test_only_visible_web_alternatives_and_honest_extraction_evidence(client):
    first = _posting("https://original.test/job", source="first")
    store.set_rank_scores({first: 89})
    _posting("https://other.test/job")
    _posting("http://third.test/job")
    _posting("https://private.test/job", source="import:other")
    _posting("https://disabled.test/job", source="disabled")
    store.set_user_source("disabled", False)
    _posting("https://different.test/job", body="Ander werk.")
    _posting("https://different-hours.test/job", hours="40 uur")
    for url in ("javascript:alert(1)", "https://import.jobcraft.invalid/id", "data:text/html,test", "https://a@b.test/"):
        _posting(url)
    page = soup(client.get("/jobs?within=0"))
    card = page.select_one(f"#job-{first}")
    detail = soup(client.get(f"/jobs/{first}"))
    for element in (card, detail.select_one(".job-head")):
        links = element.select("details a")
        assert {link["href"] for link in links} == {"https://other.test/job", "http://third.test/job"}
        assert all("noopener" in link["rel"] and "noreferrer" in link["rel"] for link in links)
    assert detail.select_one("#detail-original")["href"] == "https://original.test/job"
    evidence = detail.select_one("[data-extraction-evidence]").get_text()
    assert f"{len('Werk op de servicebalie.')} tekens" in evidence and "kan onvolledig zijn" in evidence
    assert "Controleer in de vacature of er informatie staat over maandsalaris" in evidence
    narrowed = soup(client.get("/jobs?source=first&within=0"))
    assert not narrowed.select(".vacancy-origin details a, details.vacancy-origin a")


def test_no_web_destination_or_body_is_never_claimed_to_be_complete(client):
    job = _posting("https://import.jobcraft.invalid/paste", source=store.import_source(), body="")
    detail = soup(client.get(f"/jobs/{job}"))
    assert "Geen vacaturetekst" in detail.select_one("[data-extraction-evidence]").get_text()
    assert not detail.select("#detail-original, .job-head details a")


def test_missing_weekly_hours_are_distinct_from_known_pay(client):
    job = _posting("https://example.test/no-hours", body="Salaris € 4.500. Reactie binnen 24 uur.", hours=None)
    evidence = soup(client.get(f"/jobs/{job}")).select_one("[data-extraction-evidence]").get_text()
    assert "Controleer in de vacature of er informatie staat over uren per week." in evidence
    assert "maandsalaris" not in evidence
