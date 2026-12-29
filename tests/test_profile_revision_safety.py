"""Profile privacy and consolidation revisions through signed forms and the real queue."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_jobs_page import add_job, soup

from app import (
    document_pipeline,
    matching,
    profile,
    profile_drafts,
    runtime,
    store,
    systemone,
    tasks,
    tenancy,
    workflows,
)


@pytest.mark.parametrize("heading", ["Privé", "Open vragen"])
def test_private_editor_keeps_pasted_headings_out_of_prompts(client, heading):
    profile.write_profile(f"## Kern\nVoorbeeldtekst\n## {heading}\nOud\n## Werk\nResttekst", "test")
    response = client.post(
        "/profile/sectie",
        data={"heading": heading, "text": "Test\r\n# Medisch\r\nGEHEIM1\u2028## Gezondheid\nGEHEIM2", "terug": "notities"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    sections = profile.split_sections(profile.read_profile())
    assert [s["heading"] for s in sections] == ["Kern", heading, "Werk"]
    assert "GEHEIM1" in sections[1]["text"] and "GEHEIM2" in sections[1]["text"]
    job = dict(store.get_job(add_job()))
    public = profile.read_public_excerpt()
    for prompt in (
        matching.verdict_prompt(job, profile.read_preferences(), public),
        systemone.compose_state(job, public),
        document_pipeline._write_prompt("resume", job, {}),
        document_pipeline._write_prompt("letter", job, {}),
        profile.build_consolidation_prompt(),
    ):
        assert "Voorbeeldtekst" in prompt and "Resttekst" in prompt
        assert "GEHEIM" not in prompt and "Medisch" not in prompt


def _key(http):
    page = soup(http.get("/profile?tab=notities"))
    keys = [field["value"] for field in page.select('#bijwerken input[name="draft_key"]')]
    assert len(keys) == 3 and len(set(keys)) == 1
    return keys[0]


def _post(http, action, key="", **edits):
    data = {"draft_key": key} if key else {}
    if action == "save-draft":
        data.update(profile_md="## Kern\nBewerkt", preferences="{}")
    return http.post(f"/profile/consolidate/{action}", data=data | edits, follow_redirects=False)


@pytest.mark.parametrize("action", ["accept", "save-draft", "discard"])
def test_form_cannot_mutate_an_unseen_or_revised_draft(client, action):
    first = profile.save_draft("## Kern\nVoorstel A", {})
    old = _key(client)
    assert "saved=discarded" in _post(client, "discard", old).headers["location"]
    second = profile.save_draft("## Kern\nVoorstel B", {})
    assert second != first
    seen = _key(client)
    for wrong in ("", old):
        assert "error=stale" in _post(client, action, wrong).headers["location"]
        assert _key(client) == seen
    assert "saved=draft" in _post(client, "save-draft", seen).headers["location"]
    revised = _key(client)
    assert revised != seen
    assert "error=stale" in _post(client, action, seen).headers["location"]
    assert _key(client) == revised
    assert not profile.read_profile()
    assert "saved=accepted" in _post(client, "accept", revised).headers["location"]
    assert "Bewerkt" in profile.read_profile()
    assert not profile.pending_draft()


@pytest.mark.parametrize("change", ["home", "wishes", "profile", "file", "row"])
def test_intervening_edits_block_stale_proposal(client, change):
    profile.write_profile("## Kern\nTekst", "test")
    profile.append_answer("Vraag", "Oud")
    profile.save_draft("## Kern\nVoorstel", {})
    seen = _key(client)
    if change == "home":
        client.post("/profile/home", data={"place": "Utrecht"}, follow_redirects=False)
        assert profile.read_preferences()["home"]["label"] == "Utrecht"
    elif change == "wishes":
        client.post("/profile/zoek", data={"salary": "3000"}, follow_redirects=False)
        assert profile.read_preferences()["wishes"]["salary_min"] == 3000
    elif change == "profile":
        profile.merge_sections({"Kern": "Nu"})
    elif change == "file":
        path = profile.ANSWER_LOG_FILE
        path.write_text(path.read_text().replace("Oud", "And"))
    else:
        with store.connect() as con:
            con.execute("UPDATE answers SET answer='And' WHERE owner=?", (tenancy.LEGACY_ID,))
    before = profile.read_profile(), profile.read_preferences()
    for action in ("accept", "save-draft"):
        assert "error=stale" in _post(client, action, seen).headers["location"]
    assert profile.read_profile() == before[0]
    assert profile.read_preferences()["home"] == before[1]["home"]
    assert profile.read_preferences()["wishes"] == before[1]["wishes"]
    assert not store.meta_get("answer_log_offset")
    assert "saved=discarded" in _post(client, "discard", seen).headers["location"]


@pytest.mark.parametrize("mode", ["full", "incremental", "changed"])
def test_worker_binds_snapshot_before_generation(client, monkeypatch, mode):
    profile.write_profile("## Kern\nTekst", "test")
    if mode == "incremental":
        profile.append_answer("Vraag", "Al verwerkt")
        store.meta_set("answer_log_offset", str(profile.answer_log_size()))
    profile.append_answer("Vraag", "Eén")
    boundary = profile.answer_log_size()

    def generate(prompt, **kwargs):
        assert "Eén" in prompt and "Al verwerkt" not in prompt
        if mode == "changed":
            profile.merge_sections({"Kern": "Gewijzigd"})
        else:
            profile.append_answer("Vraag", "Later")
        return json.dumps({"profile_md": "## Kern\nVoorstel", "preferences": {}}), {}

    monkeypatch.setattr(workflows, "get_manager", lambda: SimpleNamespace(generate=generate))
    task = tasks.enqueue("consolidate", owner=tenancy.LEGACY_ID)
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    result = tasks.get(task, owner=tenancy.LEGACY_ID)
    if mode == "changed":
        assert result["status"] == "error" and "gewijzigd" in result["error"]
        assert not profile.pending_draft() and not store.meta_get("answer_log_offset")
        assert "Gewijzigd" in profile.read_profile()
        return
    assert result["status"] == "done"
    key = _key(client)
    profile.append_answer("Vraag", "Daarna")
    assert "saved=accepted" in _post(client, "accept", key).headers["location"]
    assert store.meta_get("answer_log_offset") == str(boundary)
    pending = profile.new_answer_log()
    assert "Later" in pending and "Daarna" in pending and "Eén" not in pending


def test_pre_revision_drafts_are_readable_but_can_only_be_discarded(client):
    path = profile.save_draft("## Kern\nOud voorstel", {})
    old = json.loads(path.read_text())
    del old["source"]
    path.write_text(json.dumps(old))
    page = soup(client.get("/profile?tab=notities"))
    assert "verouderd" in page.text and "Oud voorstel" in page.text
    assert not page.select_one('form[action="/profile/consolidate/accept"]')
    assert not page.select_one('form[action="/profile/consolidate/save-draft"]')
    key = page.select_one('#bijwerken input[name="draft_key"]')["value"]
    assert "error=stale" in _post(client, "accept", key).headers["location"]
    assert "saved=discarded" in _post(client, "discard", key).headers["location"]
    assert not profile.pending_draft() and not profile.read_profile()


def test_invalid_preferences_keep_editable_text_and_reviewed_revision(client):
    profile.save_draft("## Kern\nOrigineel", {})
    seen = _key(client)
    page = soup(_post(client, "save-draft", seen, preferences="null"))
    assert "Controleer de voorkeuren" in page.text and "Bewerkt" in page.select_one("#draft_profile").text
    assert _key(client) == seen


def test_proposal_revision_and_source_belong_to_one_workspace():
    profile.save_draft("## Kern\nA", {})
    original = profile.pending_draft()[1]
    with tenancy.scope({"id": "test-account"}):
        profile.save_draft("## Kern\nB", {})
        assert not profile_drafts.current(original["source"])
        with pytest.raises(profile_drafts.StaleDraft):
            profile.accept_draft(original["draft_key"])
        assert "Kern\nB" in profile.pending_draft()[1]["profile_md"]
    assert profile.pending_draft()[1]["draft_key"] == original["draft_key"]


def test_invalid_whole_profile_edit_can_be_corrected(client):
    profile.write_profile("## Kern\nOorspronkelijk", "test")
    page = soup(client.post("/profile/save", data={"content": "Te kort"}))
    assert "leeg of te kort" in page.text and "Te kort" in page.select_one("#profile-editor").text
    editor = page.select_one("#profile-editor")
    assert editor["aria-invalid"] == "true"
    assert "leeg of te kort" in page.find(id=editor["aria-describedby"]).text
    assert "Oorspronkelijk" in profile.read_profile()


@pytest.mark.parametrize("heading", ["### Privé", "#### Open vragen", "Privé:"])
def test_accept_preserves_nested_private_material_without_exposing_it(heading):
    profile.write_profile(f"## Kern\nOpenbaar\n{heading}\nLOKAAL\n## Werk\nRest", "test")
    assert "LOKAAL" not in profile.build_consolidation_prompt()
    profile.save_draft("## Kern\nNieuwe tekst", {})
    profile.accept_draft(profile.pending_draft()[1]["draft_key"])
    assert profile.read_profile().count("LOKAAL") == 1
    assert "Nieuwe tekst" in profile.read_public_excerpt()
    assert "LOKAAL" not in profile.read_public_excerpt()
    assert "LOKAAL" not in profile.read_document_excerpt(10000)
    assert "LOKAAL" not in profile.build_consolidation_prompt()


@pytest.mark.parametrize("endpoint", ["/start/keuzes", "/profile/zoek"])
def test_clearing_roles_removes_public_prompt_text(client, endpoint):
    profile.write_profile("## Over mij\nErvaring\n", "test")
    store.meta_set("start_finished_at", "1")
    for value in ("Droomfunctie", ""):
        assert client.post(endpoint, data={"roles": value}, follow_redirects=False).status_code == 303
        assert ("Droomfunctie" in profile.read_public_excerpt(4000)) == bool(value)
    assert profile.read_preferences()["tracks"] == []
    assert "Ervaring" in profile.read_profile()


@pytest.mark.parametrize("place", ["", "Zelfgekozen plaats"])
def test_changed_place_cannot_reuse_hidden_coordinates_or_overwrite_a_new_home(client, place):
    def save(**fields):
        return client.post("/profile/home", data=fields, follow_redirects=False)

    assert save(place="Utrecht").status_code == 303
    page = soup(client.get("/profile?tab=zoek"))
    fields = {name: page.select_one(f"input[name={name}]")["value"] for name in ("original_home", "lat", "lon")}
    original = profile.read_preferences()["home"]
    response = save(place=place, **fields)
    assert ("error=place" in response.headers["location"]) == bool(place)
    home = profile.read_preferences()["home"]
    if place:
        assert home == original
        assert "error=place" in save(place=place).headers["location"]
        assert profile.read_preferences()["home"] == original
        save(place="Utrecht", bike_minutes=85)
        home = profile.read_preferences()["home"]
    else:
        assert home["lat"] == home["lon"] == 0
    assert "error=home_changed" in save(place="Amsterdam", **fields).headers["location"]
    assert profile.read_preferences()["home"] == home
    assert save(place="Mijn dorp", lat="52.21", lon="5.22").status_code == 303
    assert profile.read_preferences()["home"]["lat"] == 52.21


@pytest.mark.parametrize("endpoint", ["/start/keuzes", "/profile/zoek"])
def test_role_replacement_preserves_all_nested_private_notes(client, endpoint):
    profile.write_profile("## Gewenste functies\nOud A\n### Privé\nGeheim A\n"
                          "## Werk\nActueel\n## Gewenste functies\nOud B\n### Open vragen\nGeheim B", "test")
    store.meta_set("start_finished_at", "1")
    for value in ("Nieuw", ""):
        assert client.post(endpoint, data={"roles": value}, follow_redirects=False).status_code == 303
        assert profile.read_profile().count("Geheim") == 2
        public = profile.read_public_excerpt(4000)
        assert "Geheim" not in public and "Oud" not in public and "Actueel" in public
        assert ("Nieuw" in public) == bool(value)


def test_stale_commute_budget_cannot_replace_newer_limits_in_same_city(client):
    client.post("/profile/home", data={"place": "Utrecht", "bike_minutes": 10})
    original = soup(client.get("/profile?tab=zoek")).select_one("input[name=original_home]")["value"]
    data = {"place": "Utrecht", "original_home": original}
    client.post("/profile/home", data={**data, "bike_minutes": 50, "bike_kind": "fiets"})
    page = client.post("/profile/home", data={**data, "bike_minutes": 10})
    assert "intussen gewijzigd" in page.text
    home = profile.read_preferences()["home"]
    assert home["bike_minutes"] == 50 and home["bike_kind"] == "fiets"


def test_private_sibling_cannot_be_restored_or_edited_into_a_public_section(client):
    from app import profile_check

    previous = "## Privé\nA\n## Schulden\nGEHEIM"
    profile.write_profile(previous, "test")
    client.post("/profile/sectie", data={"heading": "Schulden", "text": "B\n## Werkervaring\nGEHEIM"})
    assert "GEHEIM" not in profile.read_public_excerpt()
    assert "GEHEIM" not in profile_check.lost_back("## Werk\nOpenbaar", previous)
    profile.merge_sections({"Gewenste functies": "Planner", "Aanvullend": "Buiten"})
    assert "Planner" in profile.read_public_excerpt()
    assert "Buiten" in profile.read_public_excerpt()
    assert "GEHEIM" not in profile.read_public_excerpt()


@pytest.mark.parametrize("heading", ["_Open vragen_", "__Persoonsgegevens__", "_Contactgegevens_", "_Adres_"])
def test_emphasized_labels_hide_profile_sections_and_flattened_answers(heading):
    assert "GEHEIM" not in profile.public_excerpt(f"## {heading}\nGEHEIM")
    assert "GEHEIM" not in profile.public_excerpt(f"## Uit het gesprek\nAntwoord {heading} GEHEIM")


def test_generated_profile_updates_leave_private_namesakes_editable(client):
    from app import onboarding

    profile.write_profile("# Privé\nA\n## Over mij\nGEHEIM\n## Gewenste functies\nLOKAAL", "test")
    profile.merge_sections({"Over mij": "Openbare samenvatting"})
    onboarding.save_roles(["Planner"], True, "test")
    profile.merge_sections({"Over mij": "Nieuw"})
    onboarding.save_roles(["Beheerder"], True, "test")
    public = profile.read_public_excerpt()
    assert "Nieuw" in public and "Beheerder" in public
    assert "GEHEIM" not in public and "LOKAAL" not in public
    assert "GEHEIM" in profile.read_profile() and "LOKAAL" in profile.read_profile()
    page = soup(client.get("/profile?tab=notities"))
    form = page.select_one('input[name=heading][value="Over mij"]').find_parent("form")
    fields = {"heading": "Over mij", "original": form.select_one("input[name=original]")["value"], "text": "ANDERS"}
    assert client.post("/profile/sectie", data=fields, follow_redirects=False).status_code == 303
    assert "ANDERS" in profile.read_profile() and "GEHEIM" not in profile.read_profile()
    assert profile.read_public_excerpt() == public
    assert client.post("/profile/sectie", data=fields).status_code == 409


def test_generated_summary_preserves_private_subheading():
    profile.write_profile("## Over mij\nOud\n### Privé\nGEHEIM", "test")
    profile.merge_sections({"Over mij": "Nieuw"})
    assert "GEHEIM" in profile.read_profile()
    assert profile.read_public_excerpt() == "## Over mij\nNieuw"
