"""Mijn cv: reading a CV in, editing it part by part, and the coach's notes."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_studio import _manager

from app import application_plan, cv_ai, cv_model, profile, runtime, store, tasks, tenancy

READ = {
    "summary": "Adviseur die klanten en monteurs bij elkaar brengt.",
    "roles": [
        {"title": "Adviseur", "organisation": "Voorbeeldbedrijf", "place": "Utrecht", "period": "jun 2024 – heden",
         "points": ["Stelt offertes op na een inschatting op foto's.", "Plant afspraken tussen klant en monteur."]},
        {"title": "Gids", "organisation": "Rondvaart BV", "place": "Amsterdam", "period": "2023 – 2024", "points": ["Gaf rondvaarten."]},
    ],
    "education": [{"title": "Bachelor Business", "school": "Hogeschool", "period": "2013 – 2017"}],
    "skills": ["Klantcontact", "Planning"],
    "languages": ["Nederlands — moedertaal"],
    "extras": ["Rijbewijs B"],
    "interests": [],
}


@pytest.fixture()
def cv(client):
    profile.write_profile("# Profiel\n\n## Zoekprofiel\nBuiten en mensen.\n\n## Privé\nGeheim.\n", "test")
    data = cv_model.from_read(READ)
    cv_model.save(data, note="test")
    return cv_model.load()


def _run(kind):
    """What the worker does with the queued CV task."""
    while task := tasks.claim_next():
        if task["kind"] == kind:
            with tenancy.scope({"id": task["owner"], "username": "fixture"}):
                (cv_ai._task_import if kind == "cv_import" else cv_ai._task_coach)(task)
        tasks.finish(task["id"])


def test_the_cv_becomes_profile_text_and_leaves_the_rest_alone(cv):
    text = profile.read_profile()
    assert "### jun 2024 – heden — Adviseur | Voorbeeldbedrijf, Utrecht\n- Stelt offertes op" in text
    assert "## Zoekprofiel\nBuiten en mensen." in text and "## Privé\nGeheim." in text
    assert "- Bachelor Business — Hogeschool, 2013 – 2017" in text
    assert all(point["source"] == "cv" for role in cv["roles"] for point in role["points"])


def test_edited_lines_keep_where_they_came_from(cv):
    points = cv["roles"][0]["points"]
    kept = cv_model.points_from_lines(points, f"{points[0]['text']}\nNieuw punt van mij")
    assert kept[0]["id"] == points[0]["id"] and kept[0]["source"] == "cv"
    assert kept[1]["source"] == "eigen"


def test_reading_in_strips_contact_details_and_waits_for_approval(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", _manager([READ, {"notes": []}]))
    pasted = "Jan Voorbeeld\njan@voorbeeld.nl\n06 12345678\n\n" + "Adviseur bij Voorbeeldbedrijf. " * 6
    from bs4 import BeautifulSoup

    preview = client.post("/profile/cv/inlezen", data={"bron": "tekst", "tekst": pasted})
    assert not store.meta_get(cv_ai.TEXT_KEY)
    html = BeautifulSoup(preview.text, "html.parser")
    text = html.select_one("#cv-preview").text
    assert "Jan Voorbeeld" not in text and "jan@voorbeeld.nl" not in text and "12345678" not in text
    client.post("/profile/cv/inlezen", data={"bron": "tekst", "tekst": text, "actie": "delen",
                "base": html.select_one("input[name=base]")["value"],
                "contact_token": html.select_one("input[name=contact_token]")["value"]})
    waiting = json.loads(store.meta_get(cv_ai.TEXT_KEY))
    assert "jan@voorbeeld.nl" not in waiting["text"] and "12345678" not in waiting["text"]
    assert "We lezen je cv" in client.get("/profile").text
    _run("cv_import")
    assert store.meta_get(cv_ai.TEXT_KEY) == "{}" and cv_model.load() is None
    page = client.get("/profile").text
    assert "Zo hebben we je cv gelezen" in page and "Voorbeeldbedrijf" in page
    client.post("/profile/cv/omzetting", data={"wat": "overnemen"})
    assert cv_model.load()["roles"][0]["organisation"] == "Voorbeeldbedrijf"
    assert cv_ai.status()["kind"] == "coach"  # the coach starts reading straight away


def test_the_coach_only_keeps_notes_it_can_place_and_support(cv):
    point = cv["roles"][0]["points"][0]
    answer = {"notes": [
        {"target": cv["roles"][0]["id"], "kind": "vraag", "text": "Hoeveel offertes per week?", "suggestion": ""},
        {"target": point["id"], "kind": "sterker", "text": "Actiever.", "suggestion": "Maakt offertes op basis van foto's."},
        {"target": point["id"], "kind": "sterker", "text": "Met getal.", "suggestion": "Maakte 40 offertes per week."},
        {"target": "bestaat-niet", "kind": "vraag", "text": "Weg", "suggestion": ""},
        {"target": "summary", "kind": "onzin", "text": "Weg", "suggestion": ""},
    ]}
    found = cv_ai.coach(_manager([answer]), cv)
    assert [note["text"] for note in found] == ["Hoeveel offertes per week?", "Actiever."]
    cv_ai.save_notes(found, cv_model.digest(cv))
    view = cv_ai.view(cv)
    assert view["open"] == 2 and len(view["by_place"][cv["roles"][0]["id"]]) == 2 and not view["stale"]


def test_each_coach_action_does_what_it_says(client, cv):
    role, point, other = cv["roles"][0], cv["roles"][0]["points"][0], cv["roles"][1]["points"][0]
    notes = [
        {"id": "n1", "target": role["id"], "kind": "vraag", "text": "Hoeveel offertes?", "suggestion": "", "state": "open"},
        {"id": "n2", "target": point["id"], "kind": "sterker", "text": "Actiever.", "suggestion": "Maakt offertes op basis van foto's.", "state": "open"},
        {"id": "n3", "target": other["id"], "kind": "niet_claimen", "text": "Te stellig.", "suggestion": "", "state": "open"},
        {"id": "n4", "target": "summary", "kind": "klopt_niet", "text": "Twee jaartallen.", "suggestion": "", "state": "open"},
    ]
    cv_ai.save_notes(notes, cv_model.digest(cv))
    page = client.get("/profile").text
    assert "Vraag van de coach" in page and "Sterker te zeggen" in page and 'action="/profile/cv/coach/n4"' in page
    assert client.post("/profile/cv/coach/n1", data={"actie": "antwoord", "antwoord": ""}, follow_redirects=False).status_code == 303
    client.post("/profile/cv/coach/n1", data={"actie": "antwoord", "antwoord": "Ongeveer 25 per week"})
    client.post("/profile/cv/coach/n2", data={"actie": "overnemen"})
    client.post("/profile/cv/coach/n3", data={"actie": "weghalen"})
    client.post("/profile/cv/coach/n4", data={"actie": "laat"})
    data = cv_model.load()
    first = data["roles"][0]["points"]
    assert first[0] == {"id": point["id"], "text": "Maakt offertes op basis van foto's.", "source": "coach"}
    assert first[-1]["text"] == "Ongeveer 25 per week" and first[-1]["source"] == "antwoord"
    assert data["roles"][1]["points"] == []
    assert application_plan.stories()[-1]["answer"] == "Ongeveer 25 per week"
    assert [note["state"] for note in cv_ai.notes()["notes"]] == ["done", "done", "done", "dismissed"]
    assert not cv_ai.view(data)["stale"]
    assert "van de coach open" not in client.get("/jobs").text  # nothing left, so no count beside Profiel
    client.post("/profile/cv/coach/n1", data={"actie": "antwoord", "antwoord": "Ongeveer 25 per week"})  # sent twice
    assert [p["text"] for p in cv_model.load()["roles"][0]["points"]].count("Ongeveer 25 per week") == 1


def test_the_navigation_shows_how_many_coach_notes_are_open(client, cv):
    from app import auth, tenancy

    notes = [
        {"id": f"n{i}", "target": "summary", "kind": "vraag", "text": "Vraag?", "suggestion": "", "state": state}
        for i, state in enumerate(["open", "open", "done", "dismissed", "open"])
    ]
    cv_ai.save_notes(notes, cv_model.digest(cv))
    assert cv_ai.open_count() == 3
    page = client.get("/jobs").text  # every page, not only the profile
    assert 'class="nav-badge is-todo"' in page and "3<span class=\"visually-hidden\"> punten van de coach open" in page
    store.meta_set(cv_ai.COACH_KEY, "geen json")
    assert cv_ai.open_count() == 0
    auth._insert_user("other", "other", "Ander", "user", "other-password-1")
    cv_ai.save_notes(notes, cv_model.digest(cv))
    with tenancy.scope({"id": "other"}):
        assert cv_ai.open_count() == 0  # another account's coach is not yours


def test_editing_parts_saves_and_reorders(client, cv):
    first, second = cv["roles"][0]["id"], cv["roles"][1]["id"]
    client.post("/profile/cv/over-mij", data={"tekst": "Nieuwe samenvatting."})
    client.post("/profile/cv/functie", data={"id": first, "functie": "Senior adviseur", "punten": "Een\nTwee"})
    client.post("/profile/cv/functie", data={"functie": "Stagiair", "organisatie": "Stichting"})
    client.post(f"/profile/cv/functie/{second}/verwijderen")
    client.post("/profile/cv/opleiding", data={"tekst": "Master | Universiteit | 2018"})
    client.post("/profile/cv/lijst/skills", data={"tekst": "- Plannen\n- Adviseren\n"})
    data = cv_model.load()
    assert data["summary"] == "Nieuwe samenvatting."
    assert [role["title"] for role in data["roles"]] == ["Stagiair", "Senior adviseur"]
    client.post(f"/profile/cv/functie/{first}/omhoog")
    assert cv_model.load()["roles"][0]["id"] == first
    assert data["education"][0]["school"] == "Universiteit" and data["skills"] == ["Plannen", "Adviseren"]
    assert "## Vaardigheden\n- Plannen\n- Adviseren" in profile.read_profile()
    assert client.post("/profile/cv/lijst/geheim", data={"tekst": "x"}).status_code == 404


def test_without_a_cv_the_page_invites_one_and_tabs_still_work(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=None))
    page = client.get("/profile").text
    assert "Zet je cv hier neer" in page and 'action="/profile/cv/inlezen"' in page
    assert "Woonplaats en reisbereik" in client.get("/profile?tab=zoek").text
    assert client.post("/profile/cv/over-mij", data={"tekst": "x"}).status_code == 409


def test_an_id_with_digits_never_vouches_for_a_number(cv):
    cv["roles"][0]["points"][0]["id"] = "p3f40e2"  # ids are random; this one contains "40"
    point = cv["roles"][0]["points"][0]["id"]
    answer = {"notes": [{"target": point, "kind": "sterker", "text": "Met getal.", "suggestion": "Maakte 40 offertes per week."}]}
    assert cv_ai.coach(_manager([answer]), cv) == []


def test_turning_the_profile_into_a_cv_leaves_the_interview_answers_out(client):
    profile.write_profile(
        "# Profiel\n\n## Werkervaring\nProjectcoördinator bij Stichting Groene Buurt sinds 2022, "
        "40 buurtprojecten per jaar met 120 vrijwilligers.\n\n"
        f"## {profile.ANSWERS_HEADING}\nWat wil je minder doen? Minder administratie, meer klimaatadaptatie.\n",
        "test",
    )
    text = cv_ai.source_text("profiel")
    assert "Groene Buurt" in text
    assert "klimaatadaptatie" not in text and profile.ANSWERS_HEADING not in text


def test_plan_cv_and_letter_calls_know_what_day_it_is(cv, monkeypatch):
    from datetime import datetime

    from app.util import LOCAL_TZ

    monkeypatch.setattr(application_plan, "now_local", lambda: datetime(2026, 11, 5, 9, 0, tzinfo=LOCAL_TZ))
    manager = _manager([{"notes": []}])
    cv_ai.coach(manager, cv)
    prompt = manager.client.calls[0]["messages"][-1]["content"]
    assert prompt.rstrip().endswith("Vandaag is 5 november 2026. Neem periodes uit de bron over, ook 'heden'. Bereken zelf geen duur.")


def test_old_active_import_cannot_be_replaced_and_failed_submission_rolls_back(client, monkeypatch):
    import sqlite3

    monkeypatch.setattr(runtime, "manager", _manager([]))
    assert not cv_ai.request("import", text="eerste")
    task = tasks.claim_next()
    cv_ai._set_status("running", "import", updated_at="2000-01-01T00:00:00+00:00")
    assert cv_ai.status()["state"] == "running"
    assert cv_ai.request("import", text="tweede")
    assert cv_ai.request("coach")
    assert json.loads(store.meta_get(cv_ai.TEXT_KEY))["text"] == "eerste"
    tasks.fail(task["id"], "interrupted")
    assert cv_ai.status()["retry"]
    with store.connect() as con:
        con.execute("CREATE TRIGGER reject_cv BEFORE INSERT ON user_meta WHEN NEW.key='cv_import_text' "
                    "BEGIN SELECT RAISE(FAIL,'blocked'); END")
    with pytest.raises(sqlite3.IntegrityError):
        cv_ai.request("import", text="replacement")
    assert tasks.open_count() == 0
    assert json.loads(store.meta_get(cv_ai.TEXT_KEY))["text"] == "eerste"
    assert cv_ai.status()["state"] == "error"


def test_blocked_cv_replacement_stays_editable_and_stale_retry_needs_review(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", _manager([]))
    assert not cv_ai.request("import", text="Eerste bewaarde tekst")
    url = "/profile/cv/inlezen"
    page = client.post(url, data={"actie": "delen", "tekst": "Nieuwe tekst", "base": cv_model.profile_digest()})
    assert "Er loopt nog" in page.text and "Nieuwe tekst" in page.text
    task = tasks.claim_next()
    profile.merge_sections({"Over mij": "Nieuw"})
    with tenancy.scope({"id": task["owner"]}):
        monkeypatch.setattr(cv_ai, "get_manager", lambda: pytest.fail("stale CV reached provider"))
        failure = cv_ai._task_import(task)
    assert isinstance(failure, tasks.Failed)
    tasks.fail(task["id"], failure.message)
    attempt = cv_ai.status()["attempt"]
    page = client.post(url, data={"bron": "opnieuw", "attempt": attempt})
    assert "Eerste bewaarde tekst" in page.text and "Controleer de bewaarde tekst" in page.text
    from bs4 import BeautifulSoup
    saved = {item["name"]: item["value"] for item in BeautifulSoup(page.text, "html.parser").select("input[name]")}
    assert saved["attempt"] == attempt
    assert not tasks.open_count()
    assert not cv_ai.request("import", text="Andere tekst")
    task = tasks.claim_next()
    tasks.fail(task["id"], "interrupted")
    assert "al afgehandeld" in client.post(url, data={"bron": "opnieuw", "attempt": attempt}).text
    page = client.post(url, data={**saved, "actie": "delen", "tekst": "stale " * 60})
    assert "al afgehandeld" in page.text and cv_ai.pending_import()["text"] == "Andere tekst"
    assert not tasks.open_count()


HIDDEN = {**READ, "roles": [
    {"title": "Adviseur", "organisation": "Alfa BV", "place": "Utrecht", "period": "2019 – 2021",
     "points": ["Plant de week.", "Adres controleren bij klanten", "Sluit de dag af."]},
    {"title": "Kok", "organisation": "Gamma", "place": "", "period": "2015 – 2019", "points": ["Kookt."]},
]}


def test_a_line_the_privacy_rules_hide_does_not_flatten_or_move_the_jobs(client):
    """The hiding rules stay as they are (issue 185); the editor must not lose its parts over them."""
    profile.write_profile("# Profiel\n\n## Zoekprofiel\nBuiten.\n", "test")
    cv_model.save(cv_model.from_read(HIDDEN), note="test")
    data = cv_model.load()
    assert [(role["title"], role["organisation"], role["period"]) for role in data["roles"]] == [("Adviseur", "Alfa BV", "2019 – 2021")]
    assert "Gamma" not in json.dumps(data, ensure_ascii=False)  # the coach reads load(): hidden text stays out
    data["summary"] = "Nieuwe samenvatting."
    cv_model.save(data, note="edit")
    assert cv_model.load()["roles"][0]["organisation"] == "Alfa BV"
    text = profile.read_profile()
    assert text.count("Kok | Gamma") == 1 and "Adres controleren bij klanten" in text

    # The hidden lines continue the last visible job: removing that job would hand them to another one.
    client.get("/profile")
    gone = client.post(f"/profile/cv/functie/{data['roles'][0]['id']}/verwijderen", data={"base": cv_model.digest(cv_model.load())})
    assert "verborgen houdt" in gone.text and "Alfa BV" in profile.read_profile()

    # Reading the same CV in again brings those jobs itself, so they are not added a second time.
    cv_model.save(cv_model.from_read(HIDDEN), note="opnieuw", replacing=True)
    text = profile.read_profile()
    assert text.count("Kok | Gamma") == 1 and text.count("Adres controleren bij klanten") == 1


def test_a_blank_line_under_a_job_heading_keeps_its_points_with_the_job(cv):
    profile.merge_sections({"Werkervaring": "### 2019 — Adviseur | Alfa BV\n\n- a1\n- a2\n\n### 2015 — Kok | Zeta\n- k1"})
    assert [(role["title"], [point["text"] for point in role["points"]]) for role in cv_model.load()["roles"]] == [
        ("2019 — Adviseur | Alfa BV", ["a1", "a2"]), ("2015 — Kok | Zeta", ["k1"])]


def test_a_replaced_cv_without_blank_lines_still_shows_one_job_per_period(cv):
    profile.merge_sections({"Werkervaring": "2019 - 2021 Adviseur bij Alfa\n- Plant de week.\n2015 - 2019 Kok bij Zeta\n- Kookt."})
    assert [(role["title"], len(role["points"])) for role in cv_model.load()["roles"]] == [
        ("2019 - 2021 Adviseur bij Alfa", 1), ("2015 - 2019 Kok bij Zeta", 1)]


def test_two_jobs_with_the_same_heading_keep_their_own_ids(cv):
    twice = {**READ, "roles": [{"title": "Vrijwilliger", "organisation": "", "place": "", "period": "", "points": [text]}
                               for text in ("Eerste.", "Tweede.")]}
    cv_model.save(cv_model.from_read(twice), note="twee", replacing=True)
    profile.merge_sections({"Werkervaring": "### Vrijwilliger\n- Eerste.\n- Erbij.\n\n### Vrijwilliger\n- Tweede."})
    roles = cv_model.load()["roles"]
    assert len({role["id"] for role in roles}) == 2 and [len(role["points"]) for role in roles] == [2, 1]


@pytest.mark.parametrize("old, new", [
    ("Oud\n\nPrivé\n\nGEHEIM medisch", "Gaf jarenlang Privélessen."),
    ("Oud\n\nAdres\n\nGEHEIM straat", "Hield Adressen bij."),
])
def test_new_section_text_never_uncovers_what_was_hidden_under_it(client, old, new):
    profile.write_profile(f"# Profiel\n\n## Over mij\n{old}\n", "test")
    profile.merge_sections({"Over mij": new})
    text = profile.read_profile()
    assert "GEHEIM" in text and "GEHEIM" not in profile.public_excerpt(text, 5000)


def test_accents_pasted_in_separate_parts_do_not_flatten_the_cv(cv):
    import unicodedata

    role = cv["roles"][0]
    role["title"] = unicodedata.normalize("NFD", "Coördinator café")  # as a PDF or a Mac pastes it
    role["points"][0]["text"] = "Eerste regel\u2028tweede regel"
    cv_model.save(cv, note="test")
    loaded = cv_model.load()["roles"][0]
    assert loaded["organisation"] == "Voorbeeldbedrijf" and loaded["period"] == "jun 2024 – heden"
    assert [point["source"] for point in loaded["points"]] == ["cv", "cv"]


def test_putting_back_the_version_before_a_job_was_removed_brings_its_parts_back(cv):
    before = profile.read_profile()
    cv["roles"] = cv["roles"][:1]
    cv_model.save(cv, note="test")
    assert len(cv_model.load()["roles"]) == 1
    profile.write_profile(before, "teruggezet")  # what Versies does
    roles = cv_model.load()["roles"]
    assert [role["organisation"] for role in roles] == ["Voorbeeldbedrijf", "Rondvaart BV"]
    assert roles[1]["period"] == "2023 – 2024" and roles[1]["points"][0]["source"] == "cv"


def test_a_refused_cv_edit_shows_what_was_typed(client, cv):
    stale = cv_model.digest(cv)
    cv["summary"] = "Elders aangepast."
    cv_model.save(cv, note="ander tabblad")
    refused = client.post("/profile/cv/over-mij", data={"base": stale, "tekst": "Mijn nieuwe samenvatting die ik net typte."})
    assert "Mijn nieuwe samenvatting die ik net typte." in refused.text and "niet opgeslagen" in refused.text
    assert cv_model.load()["summary"] == "Elders aangepast."


def test_a_refused_cv_import_keeps_the_checked_text(client, cv):
    text = "Planner bij Voorbeeldbedrijf. " * 6
    refused = client.post("/profile/cv/inlezen", data={"actie": "delen", "tekst": text, "bron": "tekst", "base": "verouderd"})
    assert text.strip() in refused.text and "intussen gewijzigd" in refused.text
    current = client.post("/profile/cv/inlezen", data={"actie": "delen", "tekst": text, "bron": "tekst", "base": cv_model.profile_digest()})
    assert text.strip() in current.text and "niet beschikbaar" in current.text  # no AI here: still nothing lost


def test_older_profile_versions_stay_reachable(client):
    for number in range(17):
        profile.write_profile(f"# Profiel\n\n## Kern\nVersie {number} van deze tekst.\n", f"wijziging {number}")
    page = client.get("/profile?tab=versies").text
    assert "wijziging 1<" not in page and "Toon ook oudere wijzigingen" in page
    assert client.get("/profile?tab=versies&alles=1").text.count("/profile/restore/") >= 16


def test_a_proposal_that_forgets_the_cv_parts_does_not_empty_mijn_cv(cv):
    from app import profile_sections

    proposal = "# Profiel\n\n## Zoekprofiel\nBuiten, mensen en vaste dagen.\n"
    kept = profile_sections.keeping(proposal, profile.read_profile(), cv_model.SECTIONS)
    assert "## Zoekprofiel\nBuiten, mensen en vaste dagen." in kept and "## Privé" not in kept
    profile.write_profile(kept, "voorstel overgenomen")
    assert [role["organisation"] for role in cv_model.load()["roles"]] == ["Voorbeeldbedrijf", "Rondvaart BV"]
    assert profile_sections.keeping(kept, profile.read_profile(), cv_model.SECTIONS) == kept


def test_the_editor_only_removes_a_list_marker_never_part_of_the_text(cv):
    assert cv_model.lines("- gewoon\n* ster\n-5 graden gewerkt\n**Vet** punt\n• bol") == ["gewoon", "ster", "-5 graden gewerkt", "**Vet** punt", "bol"]
    points = cv_model.points_from_lines([], "-5 graden gewerkt\n**Vet** punt")
    cv["roles"][0]["points"] = points
    cv_model.save(cv, note="test")
    assert [point["text"] for point in cv_model.load()["roles"][0]["points"]] == ["-5 graden gewerkt", "**Vet** punt"]


def test_the_coach_prompt_leaves_out_an_address_like_every_other_prompt(cv):
    cv["roles"][0]["points"].append({"id": "px1", "text": "Bereikbaar op Proefstraat 67, 1234 AB Utrecht", "source": "eigen"})
    compact = cv_ai._compact(cv)
    assert "Proefstraat" not in compact and "1234 AB" not in compact
    assert f"[{cv['roles'][0]['id']}]" in compact and "Stelt offertes op" in compact


def test_a_cv_file_above_five_megabytes_is_refused_with_a_reason(client):
    client.headers.pop("x-csrf-token", None)  # as a browser sends it: the token travels in the form
    from bs4 import BeautifulSoup

    token = BeautifulSoup(client.get("/profile?tab=cv").text, "html.parser").select_one('input[name="_csrf"]')["value"]
    answer = client.post(
        "/profile/cv/inlezen",
        data={"_csrf": token, "bron": "bestand"},
        files={"bestand": ("cv.pdf", b"x" * 6_000_000, "application/pdf")},
    )
    assert answer.status_code == 200 and "maximaal 5 MB" in answer.text


def test_a_soft_line_break_never_uncovers_a_line_the_privacy_rules_hide(cv):
    cv["summary"] = "Planner.\x0bGeboortedatum: 1-1-1980\rAdres: Voorbeeldstraat 1"  # soft breaks, as pasted from Word
    cv_model.save(cv, note="test")
    assert "Planner." in profile.read_public_excerpt()
    assert "1980" not in profile.read_public_excerpt() and "Voorbeeldstraat" not in profile.read_public_excerpt()
    assert "1980" not in cv_ai._compact(cv_model.load())


def test_a_private_cv_part_stays_private_and_a_bare_heading_does_not_empty_one(cv):
    from app import profile_sections

    current = "# Profiel\n\n## Kern\nPlanner.\n\n## Talen\n- Nederlands\n\n# Privé\ngeheim\n\n## Werkervaring\nGEHEIM ontslag\n"
    proposal = "# Profiel\n\n## Kern\nPlanner met ervaring.\n\n## Talen\n"
    kept = profile_sections.keeping(proposal, current, cv_model.SECTIONS)
    assert "GEHEIM" not in kept and "GEHEIM" not in profile.public_excerpt(kept, 5000)
    assert kept.count("## Talen") == 1 and "- Nederlands" in kept


def test_jobs_keep_their_parts_whatever_hides_or_separates_them(client):
    import unicodedata

    profile.write_profile("# Profiel\n\n## Zoekprofiel\nBuiten.\n", "test")
    read = {**HIDDEN, "roles": [{**HIDDEN["roles"][0], "title": unicodedata.normalize("NFD", "Coördinator")}, HIDDEN["roles"][1]]}
    cv_model.save(cv_model.from_read(read), note="test")
    first = cv_model.load()["roles"][0]
    assert (first["organisation"], first["period"]) == ("Alfa BV", "2019 – 2021")  # accents and a hidden line together
    for summary in ("Een.", "Twee."):  # unrelated edits while the second job is not on screen
        data = cv_model.load()
        data["summary"] = summary
        cv_model.save(data, note="edit")
    profile.write_profile(profile.read_profile().replace("Adres controleren bij klanten", "Controleert klantgegevens"), "herschreven")
    assert [(role["title"], role["organisation"]) for role in cv_model.load()["roles"]][1] == ("Kok", "Gamma")
    # One heading further down must not glue the jobs above it together.
    roles = cv_model._plain_roles("2019 - 2021 Adviseur\n- a\n\n2015 - 2019 Kok\n- k\n\n### Overig\n- o")
    assert [role["title"] for role in roles] == ["2019 - 2021 Adviseur", "2015 - 2019 Kok", "Overig"]
    assert cv_model.lines("•Kookt\n-\n- \n* ster\n-5 graden") == ["Kookt", "ster", "-5 graden"]


def test_a_job_deleted_in_the_full_text_does_not_stay_stored_out_of_sight(client):
    profile.write_profile("# Profiel\n\n## Zoekprofiel\nBuiten.\n", "test")
    cv_model.save(cv_model.from_read(HIDDEN), note="test")
    text = profile.read_profile()
    start = text.index("### ", text.index("Kok") - 60)
    profile.write_profile(text[:start].rstrip() + "\n", "kok weg")  # deleted by the person, in Notities
    assert "Kok" not in profile.read_profile() and "Kookt" not in profile.read_profile()
    data = cv_model.load()
    data["summary"] = "Anders."
    cv_model.save(data, note="edit")
    assert "Kookt" not in json.dumps(cv_model._stored(), ensure_ascii=False)


def test_a_hidden_job_whose_heading_was_changed_is_another_job(client):
    profile.write_profile("# Profiel\n\n## Zoekprofiel\nBuiten.\n", "test")
    cv_model.save(cv_model.from_read(HIDDEN), note="test")
    heading = next(line for line in profile.read_profile().splitlines() if line.startswith("### ") and "Kok" in line)
    profile.write_profile(profile.read_profile().replace(heading, heading + " en afwasser"), "hernoemd")  # in Notities
    data = cv_model.load()
    data["summary"] = "Anders."
    cv_model.save(data, note="edit")
    assert "Kookt" not in json.dumps(cv_model._stored(), ensure_ascii=False)  # the old job's parts do not linger



def test_a_job_read_with_a_line_break_in_its_title_keeps_a_one_line_heading():
    role = cv_model.from_read({"roles": [{"title": "Kok\nchef", "organisation": "Hotel  Zon", "period": "2020 – 2022", "points": []}]})["roles"][0]
    assert cv_model.role_line(role) == "2020 – 2022 — Kok chef | Hotel Zon"
