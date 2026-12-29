"""One interpretation of a vacancy across previews, lists and recommendations."""

import json

import pytest
from test_jobs_page import client  # noqa: F401

from app import (
    geo,
    judgements,
    notifications,
    onboarding,
    profile,
    store,
    systemone,
    tenancy,
    today,
    vacancy_text,
)
from app.scoring import eligibility, rules, signals, wishes


def _add(slug, description="", hours=None, location="unknown", title=None):
    job_id, _ = store.upsert_job({
        "source_id": "test", "url": f"https://example.test/{slug}", "content_hash": slug,
        "title": title or slug, "company": title or slug, "location": location,
        "description": description, "hours": hours,
    })
    store.set_rank_scores({job_id: 90})
    return job_id


def _ids(rows):
    return {row["id"] for row in rows}


def _limits():
    return profile.write_preferences({
        "hard_filters": {"hours_min": 24, "hours_max": 32},
        "wishes": {"salary_min": 4000},
    })


@pytest.mark.parametrize(("description", "hours"), [
    ("Werktijden van 9 tot 17 uur", None),
    ("Minimaal 24 uur en maximaal 40 uur per week", (24, 40)),
    ("Contract voor 25,5 uur per week", (25.5, 25.5)),
    ("Je werkt tussen 24 en 40 uur per week", (24, 40)),
    ("Werktijden van 9 tot 17 uur. Contract van 28 uur", (28, 28)),
    ("Werkweek van 25,5–32,5 uur", (25.5, 32.5)),
])
def test_clock_times_and_fractional_workweeks_cannot_hide_a_match(description, hours):
    job = _add("planner", description)
    prefs = _limits()
    assert wishes.hours_range(description) == hours
    assert not eligibility.conflicts(store.get_job(job), prefs)
    assert _ids(store.list_jobs_page(10)) == {job}
    assert onboarding.catalogue_count(prefs) == 1
    assert bool(store.list_jobs_page(10, list_filters={"hours": "24-32"})) == bool(hours)


@pytest.mark.parametrize(("description", "hours"), [
    ("Contract van 16 tot 20 uur", (16, 20)),
    ("Een arbeidsovereenkomst van 12-16 uur", (12, 16)),
])
def test_short_contracts_are_not_clock_times(description, hours):
    job = _add("planner", description)
    assert wishes.hours_range(description) == hours
    assert _ids(store.list_jobs_page(10, list_filters={"hours": "tot24"})) == {job}
    prefs = _limits()
    assert eligibility.conflicts(store.get_job(job), prefs)
    assert not store.list_jobs_page(10)
    assert onboarding.catalogue_count(prefs) == 0


def test_pay_scale_is_not_a_lower_hour_bound():
    text = "Schaal 11 en 36 uur per week."
    assert wishes.hours_range(text) == (36, 36)
    assert eligibility.overlapping_hours(None, text, 24, 32) is False


@pytest.mark.parametrize("benefit", [
    "€ 3.000 opleidingsbudget", "Een laptop ter waarde van € 2.500", "€ 4.500,- aan scholingsbudget",
])
def test_non_salary_benefits_never_supply_salary_evidence(benefit):
    job = _add("planner", benefit)
    prefs = _limits()
    assert wishes.monthly_salary(benefit) is None
    assert "Salaris" not in dict(vacancy_text.facts_of(benefit))
    assert _ids(store.list_jobs_page(10)) == {job}
    assert not store.list_jobs_page(10, list_filters={"salaris": "salaris"})
    assert onboarding.catalogue_count(prefs) == 1
    combined = benefit + ". Een salaris van € 3.200 per maand."
    assert wishes.monthly_salary(combined) == 3200
    assert dict(vacancy_text.facts_of(combined))["Salaris"] == "€ 3.200"


def test_known_conflicts_drop_from_every_new_job_pool_but_can_be_inspected(client):  # noqa: F811
    low = _add("under", "32 uur per week", "8-23 uur")
    high = _add("over", "€ 4.500 per maand", "33-40 uur")
    cheap = _add("cheap", "€ 3.000 tot 3.999 per maand", "25 uur")
    edge = _add("edge", "€ 3.100 – 4.000 per maand", "32-40 uur")
    unknown = _add("unknown", "Binnen 24 uur reactie. Opleidingsbudget € 2.000.")
    ids = [low, high, cheap, edge, unknown]
    store.meta_set("start_swipe", json.dumps(ids))
    store.meta_set("new_matches", json.dumps(ids))
    store.meta_set(judgements.ROUND_KEY, json.dumps({
        "date": judgements.now_local().date().isoformat(), "ids": ids, "done": 0,
    }))
    prefs = _limits()
    expected = {unknown, edge}
    assert onboarding.catalogue_count(prefs) == 2
    assert _ids(store.list_jobs_page(10)) == expected
    assert store.job_status_counts()["new"] == (2, 0)
    assert _ids(store.list_jobs_page(10, list_filters={"ruimer": True})) == set(ids)
    assert _ids(notifications._strong_new_jobs()) == _ids(notifications.pending()) == expected
    assert notifications.badge_count() == 2
    assert set(onboarding.pick_swipes()) == set(onboarding.swipe_queue()) == expected
    assert set(judgements.pick(set())) == expected
    assert judgements.today_round()["job"]["id"] == edge
    picks, count = today.new_matches(10, "2000-01-01")
    assert _ids(picks) == expected and count == 2
    with tenancy.scope({"id": "second"}):
        assert _ids(store.list_jobs_page(10)) == set(ids)
    store.update_job_status(cheap, "saved")
    assert _ids(store.list_jobs_page(10, status="saved")) == {cheap}


@pytest.mark.parametrize(("hours", "fit"), [
    ("23 uur", False), ("25 uur", True), ("16 tot 24 uur", True), ("32-40 uur", True),
    ("33 uur", False), ("20-28", True), (None, None),
])
def test_score_and_eligibility_agree_on_range_edges_and_unknowns(client, hours, fit):  # noqa: F811
    job = store.get_job(_add("planner", "Bij 36 uur. Reactie binnen 24 uur.", hours))
    prefs = _limits()
    assert eligibility.overlapping_hours(hours, job["search_text"], 24, 32) is fit
    assert bool(eligibility.conflicts(job, prefs)) == (fit is False)
    score, _ = rules.rule_score(job, prefs)
    assert score == {True: 44, False: 37, None: 40}[fit]


def test_explicit_filters_require_a_real_mention_and_include_odd_hours(client):  # noqa: F811
    short = _add("brief", hours="6 uur")
    odd = _add("odd", "25 uur per week. EUR 4000.")
    flexible = _add("flex", "€ 3000 tot 4500", "32-40 uur")
    _add("incidental", "Binnen 24 uur reactie. Opleidingsbudget € 3.500. € 0,23/km.")
    _add("basis", "Uitgaande van een salaris op basis van 36 uur.")
    assert _ids(store.list_jobs_page(10, list_filters={"hours": "24-32"})) == {odd, flexible}
    assert _ids(store.list_jobs_page(10, list_filters={"hours": "tot24"})) == {short}
    assert _ids(store.list_jobs_page(10, list_filters={"salaris": "salaris"})) == {odd, flexible}


def test_preview_computes_proposed_travel_without_writing_even_on_stale_cache(client, monkeypatch):  # noqa: F811
    original = profile.write_preferences({"home": onboarding.proposed_home("Amsterdam", 15, ["ov"])})
    proposed = onboarding.proposed_home("Utrecht", 30, ["ov"])
    local = _add("near", location="Utrecht")
    distant = _add("far", location="Amsterdam")
    old_key = signals._home_key(proposed) + ":old-version"
    store.set_job_travel(local, old_key, json.dumps({"transit_min": 99}))

    def estimate(location, *args, home_settings, **kwargs):
        return {"transit_min": 25 if location == home_settings["label"] else 99}

    monkeypatch.setattr(geo, "times", estimate)
    form = {"place": "Utrecht", "minutes": "30", "vervoer": "ov"}
    assert client.post("/start/keuzes/teller", data=form).json() == {"count": 1, "place_known": True}
    assert client.post("/start/keuzes/teller", data={**form, "minutes": "20"}).json()["count"] == 0
    assert profile.read_preferences() == original
    assert store.get_job(local)["travel_key"] == old_key
    assert store.get_job(distant)["travel_key"] is None


def test_onsite_is_a_real_preference_and_missing_contract_or_mode_stays_in_preview(client):  # noqa: F811
    _add("office", "Alleen op kantoor. Vast contract.")
    _add("home", "Volledig remote. Vast contract.")
    _add("temporary", "Geen thuiswerk. Jaarcontract.")
    _add("unknown")
    assert wishes.adjust("alleen op kantoor", "", {"remote": "onsite"})[0] > 0
    assert wishes.adjust("volledig remote", "", {"remote": "onsite"})[0] < 0
    assert wishes.adjust("", "", {"remote": "onsite"})[0] == 0
    data = {"remote": "onsite", "contract": "vast"}
    assert client.post("/start/keuzes/teller", data=data).json()["count"] == 2


def test_distinct_work_and_hours_are_preserved_while_true_copies_stay_folded(client):  # noqa: F811
    first = _add("a", "Team Noord", "32 uur", title="Planner")
    _add("b", "Team  Noord", "32 uur", title="PLANNER")
    other_team = _add("c", "Team Zuid", "32 uur", title="Planner")
    other_hours = _add("d", "Team Noord", "24 uur", title="Planner")
    rows = store.list_jobs_page(10)
    assert _ids(rows) == {first, other_hours, other_team}
    assert next(row for row in rows if row["id"] == first)["dup_count"] == 2
    store.update_job_status(first, "saved")
    assert _ids(store.list_jobs_page(10, status="new")) == {other_team, other_hours}
    assert onboarding.catalogue_count(profile.read_preferences()) == 2


def test_http_override_is_temporary_and_combines_with_list_filters(client):  # noqa: F811
    matching = _add("near", "€ 4.500", "28 uur")
    outside = _add("longer", "Salaris 4.000 euro per maand", "40 uur")
    no_pay = _add("unspecified", "Geen thuiswerk", "36 uur")
    prefs = _limits()
    strict = client.get("/jobs?within=0").text
    relaxed = client.get("/jobs?within=0&ruimer=1&salaris=salaris").text
    assert 'name="ruimer"' in strict
    assert f'id="job-{matching}"' in strict and f'id="job-{outside}"' not in strict
    assert f'id="job-{matching}"' in relaxed and f'id="job-{outside}"' in relaxed
    assert f'id="job-{no_pay}"' not in relaxed
    assert "ruimer=1" in relaxed
    assert profile.read_preferences() == prefs
    assert _ids(store.list_jobs_page(10)) == {matching}


def test_unknown_ceiling_and_clock_time_cannot_rule_out_a_vacancy(client):  # noqa: F811
    job = _add("early", "Vanaf € 2.500 per maand. Aanwezig om 08:15 uur. Geen thuiswerk.")
    _limits()
    assert _ids(store.list_jobs_page(10, list_filters={"salaris": "salaris"})) == {job}
    assert not store.list_jobs_page(10, list_filters={"remote": "remote"})
    assert not store.list_jobs_page(10, list_filters={"hours": "tot24"})


def test_preview_uses_proposed_limits_and_only_current_dealbreaker_evidence(client):  # noqa: F811
    kept = _add("planner", "€ 4.500 per maand", "25 uur")
    heavy = _add("planner-a", "€ 4.000 per maand", "32 uur")
    _add("planner-b", "€ 3.000 per maand", "32 uur")
    _add("planner-c", hours="40 uur")
    _add("planner-d", "Callcenter")
    _add("other", "Geen bijzonderheden.")
    signals_json = json.dumps({"noul": {"physically_heavy": 0.9}})
    store.update_job_signals(kept, 80, signals_json, "facts:outdated", 0.9)
    key = "facts:" + systemone.facts_key(store.get_job(heavy))
    store.update_job_signals(heavy, 80, signals_json, key, 0.9)
    form = {"roles": "planner", "hours": "24-32", "salary": "4000", "no_phone_main": "1", "no_heavy_physical": "1"}
    assert client.post("/start/keuzes/teller", data=form).json()["count"] == 1
    assert store.get_preferences() is None
