"""Rejected submissions must leave application, profile and document data intact."""

import pytest
from bs4 import BeautifulSoup

from app import applications, document_contact, insights, onboarding, profile, store
from tests.factories import add_job


@pytest.mark.parametrize("endpoint", ["/profile/zoek", "/start/keuzes", "/start/keuzes/teller"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("remote", "other"),
        ("contract", "wrong"),
        ("seniority", "unknown"),
        ("salary", "50001"),
        ("salary", "9" * 5000),
    ],
)
def test_invalid_choices_leave_existing_preferences_untouched(client, endpoint, field, value):
    before = profile.write_preferences({"wishes": {"remote": "remote"}})
    response = client.post(endpoint, data={field: value, "roles": "Planner"})
    assert response.status_code == 400
    assert "Controleer je salaris" in response.text
    assert profile.read_preferences() == before
    assert not profile.profile_exists()


@pytest.mark.parametrize("value", [str(2**63), "9" * 25, "-1", "0"])
def test_job_and_document_ids_outside_sqlite_range_are_not_found(client, value):
    for path in (f"/jobs/{value}", f"/jobs/{value}/sollicitatie", f"/jobs/1/documents/{value}/pdf"):
        assert client.get(path).status_code == 404
    for path in (f"/jobs/{value}/vote", f"/jobs/{value}/inzicht/prep", f"/jobs/{value}/sollicitatie/gegevens"):
        assert client.post(path, data={"value": "up"}).status_code == 404


@pytest.mark.parametrize("modes", ["", "invalid"])
def test_reach_requires_a_transport_mode(client, modes):
    home = profile.write_preferences({"home": onboarding.proposed_home("Amsterdam", 45, ["ov"])})["home"]
    response = client.post("/jobs/reisbereik", data={"met": modes, "reis": "15"})
    assert response.status_code == 400
    assert "vervoermiddel" in response.text
    assert profile.read_preferences()["home"] == home


@pytest.mark.parametrize("invalid", [{"deadline": "morgen"}, {"note": "n" * 2001}])
def test_bad_application_details_keep_the_previous_note_deadline_and_status(client, invalid):
    job_id = add_job()
    path = f"/sollicitaties/{job_id}"
    initial = {"status": "saved", "deadline": "2030-01-01", "note": "Vraag na"}
    response = client.post(path, data=initial, follow_redirects=False)
    assert response.headers["location"] == f"/sollicitaties?opgeslagen={job_id}#sollicitatie-{job_id}"
    old = applications.details(job_id)
    response = client.post(path, data={"status": "applied", **invalid})
    assert response.status_code == 400
    assert ("deadline" if "deadline" in invalid else "2000") in response.text
    assert store.get_job(job_id)["status"] == "saved"
    assert applications.details(job_id) == old


@pytest.mark.parametrize("invalid", [
    {"email": "onbekend"},
    {"email": "name@bad/domain.test"},
    {"email": "name@-invalid.test"},
    {"email": "name..name@example.test"},
    {"linkedin": "javascript:alert(1)"},
    {"linkedin": "https:///"},
    {"linkedin": "https://[bad"},
    {"name": "x" * 161},
])
def test_bad_contact_data_never_replaces_the_confirmed_header(client, invalid):
    job_id = add_job()
    document_contact.save({"email": "planner@example.test", "name": "Een Planner"})
    before = document_contact.for_document()
    response = client.post(f"/jobs/{job_id}/sollicitatie/gegevens", data={**before, **invalid})
    assert response.status_code in {400, 422}
    assert document_contact.for_document() == before


def test_suggested_contact_link_can_be_confirmed_without_retyping():
    document_contact.suggest({"linkedin": "linkedin.com/in/voorbeeld"})
    suggested = document_contact.load()
    assert suggested["linkedin"] == "https://linkedin.com/in/voorbeeld"
    assert not document_contact.validation_errors(suggested)


def test_failed_import_keeps_typed_fields_and_associates_the_error(client):
    fields = {"title": 'Planner "Dag"', "company": "A & B", "location": "Amsterdam"}
    response = client.post("/jobs/toevoegen", data=fields)
    assert response.status_code == 400
    page = BeautifulSoup(response.text, "html.parser")
    for key, value in fields.items():
        assert page.select_one(f"input[name={key}]")["value"] == value
    for selector in ("#import-text", "#import-url"):
        field = page.select_one(selector)
        assert field["aria-invalid"] == "true"
        assert page.find(id=field["aria-describedby"]).get_text(strip=True)


def test_insight_error_keeps_a_single_query_parameter(client, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    job_id = add_job()
    message = "Lukt niet & probeer #2"
    monkeypatch.setattr(insights, "request", lambda *args: message)
    response = client.post(f"/jobs/{job_id}/inzicht/prep", follow_redirects=False)
    assert parse_qs(urlsplit(response.headers["location"]).query) == {"inzicht_fout": [message + "-prep"]}


def test_one_save_for_home_roles_and_own_words_with_live_travel_preview(client, monkeypatch):
    profile.write_profile("## Zoekprofiel\nEerder.\n\n## Kern\nBehouden.", "test")
    page = BeautifulSoup(client.get("/profile?tab=zoek").text, "html.parser")
    form = page.select_one("form#start-choices")
    assert len(form.select("button[type=submit]")) == 1
    assert form.select_one("input[name=place]")["list"] == "home-places"
    assert form.select_one("textarea[name=words_0]").text == "Eerder."
    assert "teller schat" in page.text
    data = {field["name"]: field["value"] for field in form.select("input[type=hidden]")}
    data.update(roles="Planner", place="Utrecht", transit_minutes="45", words_0="Nieuw.")
    previewed = []
    monkeypatch.setattr(onboarding, "catalogue_count", lambda p: previewed.append(p["home"]) or 2)
    assert client.post("/start/keuzes/teller", data=data).json() == {"count": 2, "place_known": True}
    assert previewed[0]["transit_minutes"] == 45
    assert client.post("/profile/zoek", data=data, follow_redirects=False).status_code == 303
    prefs = profile.read_preferences()
    assert prefs["home"] == previewed[0]
    assert prefs["tracks"][0]["name"] == "Planner"
    assert "Nieuw." in profile.read_profile() and "Behouden." in profile.read_profile()


def test_unknown_place_does_not_save_other_changes_or_discard_them(client):
    before = profile.write_preferences({"home": onboarding.proposed_home("Amsterdam", 45, ["ov"])})
    data = {"place": "Onbekend dorp", "roles": "Planner", "car_minutes": "15", "remote": "remote"}
    response = client.post("/profile/zoek", data=data)
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("#home-place")["aria-invalid"] == "true"
    for field in ("place", "roles", "car_minutes"):
        assert page.select_one(f"input[name={field}]")["value"] == data[field]
    assert page.select_one("input[name=remote][checked]")["value"] == "remote"
    assert profile.read_preferences() == before


def test_stale_wishes_cannot_replace_newer_profile_text(client):
    profile.write_profile("## Zoekprofiel\nEerder.", "test")
    form = BeautifulSoup(client.get("/profile?tab=zoek").text, "html.parser")
    token = form.select_one("input[name=original_words]")["value"]
    profile.write_profile("## Zoekprofiel\nLater.", "test")
    response = client.post("/profile/zoek", data={"original_words": token, "words_0": "Oud."})
    assert response.status_code == 409
    assert "Later." in profile.read_profile()


def test_repeated_roles_and_colliding_ids_keep_existing_tracks(client):
    profile.write_preferences({"tracks": [{"id": "planner", "name": "Coördinator", "weight": 3.5}]})
    roles = "Planner, Coördinator, COÖRDINATOR, Overig"
    assert client.post("/profile/zoek", data={"roles": roles}, follow_redirects=False).status_code == 303
    tracks = profile.read_preferences()["tracks"]
    assert len({t["id"] for t in tracks}) == len(tracks) == 3
    assert tracks[1]["id"] == "planner" and tracks[1]["weight"] == 3.5
    assert all(t["id"] != "overig" for t in tracks)
