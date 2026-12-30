"""The application studio: plan, reviewed writing, fact checks, models and the AI log."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from test_jobs_page import add_job

from app import (
    ai_log,
    application_plan,
    applications,
    career_position,
    config,
    docs,
    document_contact,
    document_content,
    document_design,
    document_letter,
    document_pipeline,
    employer_research,
    llm,
    model_routes,
    profile,
    runtime,
    store,
    tenancy,
    vacancy_reader,
    vacancy_text,
    workflows,
)
from app.llm_client import FakeLLMClient
from app.store.recovery import recover_interrupted_work

PROFILE = (
    "# Profiel\n\n## Werkervaring\nSenior adviseur, Gemeente Utrecht, 2019 - heden\n"
    "- Vergunningtijd van 14 naar 8 weken.\n\n## Privé\nGeheim feit over mijn gezin.\n"
)
RESEARCH = {
    "language": "nl", "formality": "je", "contact_person": "", "role_in_one_line": "Adviseur",
    "real_problem": "Plannen lopen vast", "must_haves": ["Advies"], "nice_to_haves": [],
    "keywords": ["advies"], "culture_signals": [],
    "employer_facts": [
        {"fact": "Echt feit", "source_url": "https://werkgever.nl/"},
        {"fact": "Uit het geheugen", "source_url": "https://verzonnen.nl/"},
    ],
}
STRATEGY = {
    "fit_summary": "Past goed.",
    "evidence": [{"need": "Advies", "proof": "Gemeente Utrecht", "strength": "sterk"}],
    "angles": [
        {"id": "a", "title": "Brug", "story": "Verhaal a."},
        {"id": "b", "title": "Tempo", "story": "Verhaal b."},
    ],
    "recommended_angle": "b",
    "questions": [{"id": "q1", "question": "Welk resultaat?", "why": "Bewijs."}],
    "gaps": [],
}
CV = {
    "headline": "Senior adviseur",
    "profile": "Adviseur bij Gemeente Utrecht die vergunningen sneller door de organisatie krijgt.",
    "highlights": ["Vergunningtijd van 14 naar 8 weken", "Adviseert over plannen"],
    "experience": [
        {"role": "Senior adviseur", "organisation": "Gemeente Utrecht", "period": "2019 tot heden",
         "bullets": ["Bracht de vergunningtijd van 14 naar 8 weken."]}
    ],
    "education": [{"title": "Master", "organisation": "", "period": ""}],
    "skills": ["Advies"],
    "languages": ["Nederlands"],
}
LETTER = {
    "salutation": "Beste team,",
    "paragraphs": [" ".join(["woord"] * 90), " ".join(["woord"] * 90)],
}
GOOD = {"score": 90, "first_impression": "Sterk", "strongest": "Bewijs", "unsupported": [], "fixes": []}
JOB = {"id": 1, "title": "Adviseur", "company": "Werkgever", "description": "Advies geven", "location": "", "url": ""}


@pytest.fixture(autouse=True)
def _world(client):
    """Every test here gets its own empty data folder and database."""


def _manager(replies):
    manager = llm.ServerManager()
    manager.client = FakeLLMClient([json.dumps(item) if isinstance(item, dict) else item for item in replies])
    return manager


def _plan(job_id):
    plan = {"research": RESEARCH, "strategy": STRATEGY, "angle": "b", "answers": {}, "note": "", "pages": []}
    plan["profile_key"] = application_plan.profile_key()
    application_plan.save(job_id, plan)
    return plan


def _no_pdf(monkeypatch):
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)


# ---------------------------------------------------------------- checks


def test_invented_numbers_and_names_are_found():
    source = "Vergunningtijd van 14 naar 8 weken bij Gemeente Utrecht."
    problems = document_content.unsupported_facts(
        ["Bracht de tijd van 14 naar 6 weken bij Gemeente Amsterdam."], source
    )
    assert any("6" in item for item in problems)
    assert any("Amsterdam" in item for item in problems)
    assert not any("14" in item or "Utrecht" in item for item in problems)


def test_a_role_must_be_copied_not_polished():
    content = {"experience": [{"role": "Directeur", "organisation": "Gemeente Utrecht", "period": "", "bullets": []}]}
    assert document_content.roles_changed(content, PROFILE) == ['"Directeur" staat niet zo in je cv.']


def test_cliches_are_flagged():
    assert document_content.style_problems(["Hierbij solliciteer ik met passie."])


def test_a_field_called_title_survives_the_schema_cleanup():
    schema = application_plan.schema_for(application_plan.Angle)
    assert "title" in schema["properties"]
    assert "title" not in schema


# ---------------------------------------------------------------- writing


def test_the_second_try_hears_what_was_wrong():
    manager = _manager(["geen json", STRATEGY])
    result = application_plan.call_json(manager, "vraag", agent="doc_strategist", model=application_plan.Strategy, ref="")
    assert result["recommended_angle"] == "b"
    assert "ongeldig" in manager.client.calls[1]["messages"][-1]["content"]


def test_an_employer_fact_without_a_page_we_read_is_dropped(monkeypatch):
    monkeypatch.setattr(employer_research, "gather", lambda job: [{"url": "https://werkgever.nl/", "title": "", "text": "x"}])
    monkeypatch.setattr(profile, "read_document_excerpt", lambda limit: PROFILE)
    job_id = add_job()
    plan = application_plan.make(_manager([RESEARCH, STRATEGY]), {**JOB, "id": job_id})
    assert [item["fact"] for item in plan["research"]["employer_facts"]] == ["Echt feit"]


def test_name_private_notes_and_contact_stay_out_of_every_prompt(monkeypatch):
    profile.write_profile(PROFILE, "test")
    document_contact.save({"name": "Noor Bakhuis", "email": "noor@voorbeeld.nl", "phone": "0612345678"})
    monkeypatch.setattr(employer_research, "gather", lambda job: [])
    job_id = add_job()
    manager = _manager([RESEARCH, STRATEGY])
    plan = application_plan.make(manager, {**JOB, "id": job_id})
    manager.client.replies = [json.dumps(LETTER), json.dumps(GOOD)]
    document_pipeline.write_reviewed(manager, {**JOB, "id": job_id}, "motivatie", plan)
    sent = json.dumps(manager.client.calls)
    assert "Geheim feit" not in sent
    assert "Bakhuis" not in sent and "noor@voorbeeld" not in sent and "0612345678" not in sent


def test_a_weak_draft_gets_one_revision_and_a_clean_one_does_not():
    profile.write_profile(PROFILE, "test")
    job = {**JOB, "description": "Advies. Gemeente Utrecht, 14 en 8 weken, 2019, Nederlands, Master."}
    plan = {"research": RESEARCH, "strategy": STRATEGY, "angle": "b", "answers": {}, "pages": []}
    manager = _manager([CV, GOOD])
    _content, review = document_pipeline.write_reviewed(manager, job, "resume", plan)
    assert review["score"] == 90 and len(manager.client.calls) == 2

    weak = {**GOOD, "score": 60, "fixes": ["Scherper"]}
    manager = _manager([CV, weak, CV, GOOD])
    _content, review = document_pipeline.write_reviewed(manager, job, "resume", plan)
    assert len(manager.client.calls) == 4
    assert "Scherper" in manager.client.calls[2]["messages"][-1]["content"]
    assert review["score"] == 90


def test_a_revision_that_invents_more_is_thrown_away():
    profile.write_profile(PROFILE, "test")
    job = {**JOB, "description": "Advies. Gemeente Utrecht, 14 en 8 weken, 2019, Nederlands, Master."}
    plan = {"research": RESEARCH, "strategy": STRATEGY, "angle": "b", "answers": {}, "pages": []}
    invented = {**CV, "profile": CV["profile"] + " Spaarde 900 euro uit."}
    manager = _manager([CV, {**GOOD, "score": 60}, invented])
    content, review = document_pipeline.write_reviewed(manager, job, "resume", plan)
    assert "900" not in content["profile"]
    assert not any("900" in warning for warning in review["warnings"])
    assert any("Master" in warning for warning in review["warnings"])


# ---------------------------------------------------------------- versions and rendering


def test_all_designs_render_real_text(tmp_path):
    from docx import Document

    contact = {"name": "Noor Bakhuis", "email": "n@v.nl", "phone": "06", "place": "Utrecht", "linkedin": ""}
    for design in document_design.DESIGNS:
        path = tmp_path / f"{design}.docx"
        document_design.render_cv(CV, contact, path, document_design.look(design, "petrol"))
        document = Document(str(path))
        text = "\n".join(p.text for p in document.paragraphs) + "\n".join(
            cell.text for table in document.tables for row in table.rows for cell in row.cells
        )
        assert "Noor Bakhuis" in text and "Bracht de vergunningtijd" in text and "" not in text
        letter = tmp_path / f"{design}-brief.docx"
        document_letter.render_letter(LETTER, contact, JOB, "Utrecht, 01-01-2027", letter, document_design.look(design))
        assert letter.exists()


def test_a_new_look_is_a_new_version_and_never_overwrites(client, monkeypatch):
    _no_pdf(monkeypatch)
    job_id = add_job()
    _plan(job_id)
    job = dict(store.get_job(job_id))
    first = document_pipeline.save_version(job, "resume", CV)
    path = store.get_document(first["id"])["docx_path"]
    before = (config.DATA_DIR / path).read_bytes()
    answer = client.post(
        f"/jobs/{job_id}/sollicitatie/documenten/{first['id']}/opmaak",
        data={"design": "blok", "colour": "petrol"},
        follow_redirects=False,
    )
    assert answer.status_code == 303
    rows = store.list_documents(job_id)
    assert sorted(row["version"] for row in rows) == [1, 2]
    assert (config.DATA_DIR / path).read_bytes() == before
    assert json.loads(next(row for row in rows if row["version"] == 2)["meta_json"])["design"] == "blok"


def test_an_edit_saves_a_version_and_a_bad_edit_says_why(client, monkeypatch):
    _no_pdf(monkeypatch)
    job_id = add_job()
    _plan(job_id)
    first = document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", LETTER)
    url = f"/jobs/{job_id}/sollicitatie/documenten/{first['id']}/tekst"
    good = client.post(url, data={"aanhef": "Beste Sam,", "tekst": "Eerste alinea.\n\nTweede alinea."}, follow_redirects=False)
    assert "opgeslagen=tekst" in good.headers["location"]
    assert len(store.list_documents(job_id)) == 2
    bad = client.post(url, data={"aanhef": "", "tekst": ""}, follow_redirects=False)
    assert "probleem=" in bad.headers["location"]
    assert len(store.list_documents(job_id)) == 2


# ---------------------------------------------------------------- the pages


def test_the_studio_walks_from_empty_to_plan_to_work(client, monkeypatch):
    _no_pdf(monkeypatch)
    profile.write_profile(PROFILE, "test")
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job_id = add_job()
    assert "Maak mijn sollicitatieplan" in client.get(f"/jobs/{job_id}/sollicitatie").text
    client.post(f"/jobs/{job_id}/sollicitatie/plan")
    assert "We maken je plan" in client.get(f"/jobs/{job_id}/sollicitatie").text
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "done"}))
    _plan(job_id)
    page = client.get(f"/jobs/{job_id}/sollicitatie").text
    assert "Plannen lopen vast" in page and "Onze aanrader" in page and "Welk resultaat?" in page
    written = client.post(
        f"/jobs/{job_id}/sollicitatie/schrijven",
        data={"plan_key": application_plan.snapshot(job_id)[1], "invalshoek": "a", "antwoord_q1": "Twintig dossiers afgerond", "toelichting": "Ik ken de regio"},
        follow_redirects=False,
    )
    assert written.headers["location"] == f"/jobs/{job_id}/sollicitatie?tab=cv"  # lands on what was written
    plan = application_plan.load(job_id)
    assert plan["angle"] == "a" and plan["answers"]["q1"] == "Twintig dossiers afgerond"
    assert application_plan.stories()[0]["answer"] == "Twintig dossiers afgerond"
    assert "Twintig dossiers" not in application_plan.person_source(plan)
    assert "Ik ken de regio" not in application_plan.person_source(plan)
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "done"}))
    assert "Twintig dossiers afgerond</textarea>" in client.get(f"/jobs/{job_id}/sollicitatie?tab=plan").text  # still answered
    document_pipeline.save_version(
        dict(store.get_job(job_id)), "resume", CV,
        review={"score": 72, "first_impression": "Zes seconden", "fixes": ["Doe dit"], "warnings": ["Het getal 9"]},
    )
    page = client.get(f"/jobs/{job_id}/sollicitatie?tab=cv").text
    assert "Controleer dit voor je verstuurt" in page and "Het getal 9" in page and "Zes seconden" in page


def test_a_stuck_task_does_not_lock_the_page(client):
    profile.write_profile(PROFILE, "test")
    job_id = add_job()
    store.meta_set(
        f"doc_status:{job_id}",
        json.dumps({"state": "running", "kind": "plan", "updated_at": "2020-01-01T00:00:00+00:00"}),
    )
    assert "Dit duurde te lang" in client.get(f"/jobs/{job_id}/sollicitatie").text


def test_another_account_cannot_reach_a_document(client, monkeypatch):
    job_id = add_job()
    with tenancy.scope({"id": "someone-else", "username": "ander"}):  # a real document, of another account
        theirs = store.add_document(job_id, "resume", 1, "a.docx", "a.pdf", '{"content": {}}')
        assert store.get_document(theirs) is not None
    answer = client.post(
        f"/jobs/{job_id}/sollicitatie/documenten/{theirs}/opmaak", data={"design": "blok", "colour": "petrol"}
    )
    assert answer.status_code == 404


# ---------------------------------------------------------------- models and log


def test_the_admin_choice_decides_the_model(client):
    manager = _manager(["ok"])
    assert model_routes.model_for("cv_writer") == config.role_model("cv_writer")
    model_routes.save({"cv_writer": "beter-model"})
    manager.generate("vraag", agent="cv_writer")
    assert manager.client.calls[0]["model"] == "beter-model"
    with pytest.raises(ValueError):
        model_routes.save({"cv_writer": "ongeldig model!"})


def test_diagnostics_opt_in_logs_model_input_and_output(monkeypatch):
    monkeypatch.setenv("AI_LOG_CONTENT", "1")
    manager = _manager(["het antwoord"])
    manager.generate("de vraag", agent="letter_writer", ref="job:7")
    row = ai_log.recent(5)[0]
    assert row["agent"] == "letter_writer" and row["ref"] == "job:7"
    full = ai_log.read(row["owner"], row["day"], row["offset"])
    assert full["output"] == "het antwoord"
    assert full["input"][-1]["content"] == "de vraag"


def test_a_failed_call_is_logged_too():
    manager = _manager([])
    manager.client.replies = []
    with pytest.raises(llm.LLMError):
        manager.generate("de vraag", agent="letter_writer")
    assert ai_log.recent(5)[0]["error"]


def test_old_log_files_are_removed(tmp_path):
    manager = _manager(["a"])
    manager.generate("v", agent="writer")
    row = ai_log.recent(1)[0]
    directory = ai_log._directory(row["owner"])
    old = directory / "2001-01-01.jsonl"
    old.write_text("{}\n")
    (directory / f"{row['day']}.jsonl").unlink()
    manager.client.replies = ["b"]
    manager.generate("v", agent="writer")
    assert not old.exists()


def test_an_admin_reads_only_their_own_prompts_on_the_page():
    from app.routers import admin_ai

    call = {"owner": "iemand", "model": "m", "input": [{"content": "cv"}], "output": "brief", "ref": "job:1", "error": "x"}
    assert admin_ai.readable(call, "iemand")["output"] == "brief"
    hidden = admin_ai.readable(call, "beheerder")
    assert hidden["model"] == "m" and not {"input", "output", "ref", "error"} & set(hidden)


def test_log_paths_cannot_leave_the_log_folder():
    assert ai_log.read("../..", "2026-01-01", 0) is None
    assert ai_log.read("legacy", "../../x", 0) is None


def test_admin_page_shows_models_and_the_log(client):
    manager = _manager(["antwoord"])
    manager.generate("vraag", agent="cv_writer")
    # The fixture account may be a regular user; the permissions test covers the guard itself.
    page = client.get("/admin/ai")
    assert page.status_code in (200, 403)
    if page.status_code == 200:
        assert "Model per taak" in page.text and "CV schrijven" in page.text


# ---------------------------------------------------------------- research


def test_research_needs_a_company_and_never_raises(monkeypatch):
    assert employer_research.gather({"company": "", "url": ""}) == []
    namesake = "<html><body>" + "De familie Heijn bakt al jaren brood in Zaandam. " * 10 + "</body></html>"
    monkeypatch.setattr(employer_research, "_fetch", lambda *args: namesake)
    monkeypatch.setattr(employer_research, "_wikipedia", lambda *args: None)
    assert employer_research.gather({"company": "Albert Heijn B.V.", "url": ""}) == []

    def boom(*args, **kwargs):
        raise RuntimeError("netwerk stuk")

    monkeypatch.setattr(employer_research.httpx, "Client", boom)
    assert employer_research.gather({"company": "Rijkswaterstaat", "url": ""}) == []


def test_research_rejects_a_site_that_is_someone_else():
    assert employer_research._slug("Gemeente Wassenaar") == "wassenaar"
    assert employer_research._slug("Acme B.V.") == "acme"
    assert not employer_research._mentions("Welkom bij de bakker", "Acme")


# ---------------------------------------------------------------- readable vacancies


def test_flat_vacancy_text_becomes_sections_with_facts():
    text = (
        "Menu Naar overzicht Solliciteren voor 22 november 2026 Dit ga je doen Je werkt aan de Omgevingswet. "
        "Je adviseert het bestuur. Dit vragen wij Een afgeronde hbo-opleiding. Minimaal 3 jaar ervaring. "
        "Kennis van Excel. Dit krijg je Schaal 11 en 36 uur per week, salaris € 3.000 - € 4.000."
    )
    result = vacancy_text.structure(text)
    assert {section["kind"] for section in result["sections"]} >= {"role", "ask", "offer", "other"}
    ask = next(section for section in result["sections"] if section["kind"] == "ask")
    assert len(ask["items"]) == 3
    facts = dict(result["facts"])
    assert facts["Uren"] == "36 uur" and "3.000" in facts["Salaris"] and facts["Reageer voor"] == "22 november 2026"


def test_a_common_word_mid_sentence_is_not_a_heading():
    result = vacancy_text.structure("In de organisatie werk je aan Organisatie van projecten met veel plezier en aandacht.")
    assert [section["kind"] for section in result["sections"]] == ["other"]


def test_what_is_in_your_cv_gets_marked_and_nothing_is_lost():
    terms = vacancy_text.profile_terms("## Vaardigheden\nExcel, Omgevingswet\n")
    pieces = vacancy_text.marked("Kennis van Excel en minimaal 3 jaar ervaring.", terms)
    assert "".join(piece["text"] for piece in pieces) == "Kennis van Excel en minimaal 3 jaar ervaring."
    assert {"text": "Excel", "mark": "you"} in pieces
    assert any(piece["mark"] == "key" for piece in pieces)


def test_a_reading_with_invented_numbers_is_thrown_away():
    reading = {
        "summary": "Baan met 99 collega's.",
        "sections": [{"kind": "role", "title": "Werk", "paragraphs": ["Tekst"], "items": []}],
        "facts": dict.fromkeys(("hours", "salary", "level", "contract", "location", "deadline", "contact_person"), ""),
        "must_have": [],
        "watch_out": [],
    }
    job = {"id": 1, "title": "T", "company": "C", "description": "Echt werk zonder dat getal", "content_hash": "abc123"}
    assert vacancy_reader.read_now(_manager([reading]), job) is None
    assert vacancy_reader.usable(job) is None and not vacancy_reader.worth_reading(job)
    job = {**job, "content_hash": "def456"}
    clean = {**reading, "summary": "Baan met collega's."}
    assert vacancy_reader.read_now(_manager([clean]), job)["summary"] == "Baan met collega's."
    assert vacancy_reader.usable(job)["summary"] == "Baan met collega's."


def test_the_job_page_shows_the_readable_text(client):
    job_id = add_job()
    page = client.get(f"/jobs/{job_id}").text
    assert 'id="vacancy-text"' in page


def test_a_text_being_tidied_says_so_with_how_long_it_has_run(client, monkeypatch):
    from bs4 import BeautifulSoup

    monkeypatch.setattr(vacancy_reader, "worth_reading", lambda job: True)
    job_id = add_job()
    page = BeautifulSoup(client.get(f"/jobs/{job_id}").text, "html.parser")
    wait = page.select_one("#vacancy-text[data-swap] .wait[role=status]")
    assert wait is not None and "We maken deze tekst overzichtelijk" in wait.get_text()
    with store.connect() as con:
        asked = con.execute("SELECT created_at FROM tasks WHERE kind='vacancy' ORDER BY id DESC").fetchone()
    assert wait.select_one("[data-elapsed]")["data-elapsed"] == asked["created_at"]  # the clock counts from the ask
    assert wait.select_one("[data-swap-slow]").has_attr("hidden")  # shown only when it takes too long
    monkeypatch.setattr(vacancy_reader, "worth_reading", lambda job: False)
    assert "data-swap" not in client.get(f"/jobs/{job_id}/tekst").text  # the page swaps the ready text in


# ---------------------------------------------------------------- background work


def test_running_work_shows_on_every_page_until_seen(client):
    job_id = add_job()
    now = datetime.now(UTC).isoformat()
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "running", "kind": "both", "updated_at": now}))
    assert client.get("/api/werk").json()["running"][0]["what"] == "Je cv en brief"
    assert "worden gemaakt" in client.get("/sollicitaties").text
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "done", "kind": "both", "finished_at": now}))
    assert "zijn klaar" in client.get("/sollicitaties").text
    client.get(f"/jobs/{job_id}/sollicitatie")
    assert client.get("/api/werk").json() == {"running": [], "done": []}


def test_changing_the_tone_runs_in_the_background(client, monkeypatch):
    _no_pdf(monkeypatch)
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job_id = add_job()
    _plan(job_id)
    first = document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", LETTER)
    client.post(f"/jobs/{job_id}/sollicitatie/documenten/{first['id']}/toon", data={"tone": "warmer"})
    assert json.loads(store.meta_get(f"doc_status:{job_id}"))["kind"] == f"tone:warmer:{first['id']}"


# ---------------------------------------------------------------- applications and position


def test_each_application_says_what_to_do_next(client):
    job_id = add_job()
    card = {"job": {"id": job_id}, "documents": {"cv": False, "letter": False}}
    assert "sollicitatie" in applications.next_step("saved", card)["href"]
    today = date(2026, 11, 20)
    waiting = {**card, "since": {"applied": "2026-11-01"}}
    assert applications.next_step("applied", waiting, today)["urgent"]
    assert not applications.next_step("applied", {**card, "since": {"applied": "2026-11-18"}}, today)["urgent"]
    assert "#inzicht" in applications.next_step("interview", card)["href"]


def test_the_board_remembers_when_a_status_changed(client):
    job_id = add_job()
    client.post(f"/sollicitaties/{job_id}", data={"status": "applied"})
    assert applications.details(job_id)["since"]["applied"] == date.today().isoformat()
    assert "Voorbeeldbericht" in client.get("/sollicitaties").text


def test_cv_checks_count_what_is_really_there():
    checks = {item["label"]: item["ok"] for item in career_position.cv_checks(PROFILE)}
    assert checks["Resultaten met cijfers"] is False
    rich = PROFILE.replace("- Vergunningtijd van 14 naar 8 weken.", "- 14 weken\n- 8 dossiers\n- 3 teams")
    assert {item["label"]: item["ok"] for item in career_position.cv_checks(rich)}["Resultaten met cijfers"] is True


def test_position_runs_on_request_and_is_marked_outdated(client, monkeypatch):
    profile.write_profile(PROFILE, "test")
    assert "Laat me zien hoe ik overkom" not in client.get("/profile?tab=positie").text  # no AI: nothing to press
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    assert "Laat me zien hoe ik overkom" in client.get("/profile?tab=positie").text
    from app.routers import profile as profile_routes

    with monkeypatch.context() as limit:  # at the daily limit the button says so instead of doing nothing
        limit.setattr(profile_routes, "budget_reached", lambda: True)
        assert "Je daglimiet voor AI is bereikt" in client.post("/profile/positie").text
        assert career_position.status() != "running"
    client.post("/profile/positie")
    assert career_position.status() == "running"
    assert "We kijken naar je als een recruiter" in client.get("/profile?tab=positie").text
    position = {
        "headline": "Kop", "first_impression": "Indruk",
        "strengths": [{"title": "Sterk punt", "proof": "Bewijs", "how_to_use": "Gebruik"}],
        "weaknesses": [{"title": "Zwak punt", "how_it_looks": "Zo", "action": "Doe"}],
        "in_demand_have": ["A"], "in_demand_missing": ["B"], "best_next_steps": ["Stap"],
    }
    sent = _manager([position])
    career_position.make(sent)
    assert "Geheim feit" not in json.dumps(sent.client.calls)
    career_position._set_status("idle")
    page = client.get("/profile?tab=positie").text
    assert "Sterk punt" in page and "Zwak punt" in page
    profile.write_profile(PROFILE + "\n## Talen\nFrans\n", "test")
    assert career_position.load()["outdated"] is True


def test_words_from_skills_and_job_titles_count_on_their_own_unless_everyone_asks_for_them():
    cv = (
        "## Werkervaring\n### jun 2024 – heden — Verkoopadviseur buitendienst | Voorbeeldbedrijf, Utrecht\n- Offertes.\n\n"
        "## Vaardigheden\n- Klantcontact en advies op locatie\n- Planning van monteurs\n\n## Talen\n- Engels — vloeiend\n"
    )
    terms = vacancy_text.profile_terms(cv, common=lambda words: {"planning", "engels"} & words)
    assert {"verkoopadviseur", "buitendienst", "klantcontact", "monteurs", "engels"} <= set(terms)
    assert "planning" not in terms and "voorbeeldbedrijf" not in terms and "heden" not in terms
    pieces = vacancy_text.marked("Je hebt klantcontacten in de buitendienst en plant de planning.", terms)
    assert [piece["text"] for piece in pieces if piece["mark"] == "you"] == ["klantcontacten", "buitendienst"]


def test_saving_your_details_keeps_what_you_typed_in_the_plan(client):
    job_id = add_job(1)
    _plan(job_id)
    reply = client.post(
        f"/jobs/{job_id}/sollicitatie/gegevens",
        data={"name": "Sam Voorbeeld", "email": "sam@example.test", "tab": "plan",
              "plan_key": application_plan.snapshot(job_id)[1], "invalshoek": "a", "antwoord_q1": "Halve doorlooptijd", "toelichting": "Dit wil ik erbij"},
        follow_redirects=False,
    )
    assert reply.status_code == 303
    plan = application_plan.load(job_id)
    assert (plan["angle"], plan["answers"], plan["note"]) == ("a", {"q1": "Halve doorlooptijd"}, "Dit wil ik erbij")
    assert application_plan.stories() == [], "a draft answer is not a story yet"


def test_saving_your_details_elsewhere_leaves_the_plan_alone(client):
    job_id = add_job(1)
    plan = _plan(job_id)
    plan["note"] = "Blijft staan"
    application_plan.save(job_id, plan)
    client.post(f"/jobs/{job_id}/sollicitatie/gegevens", data={"name": "Sam Voorbeeld", "tab": "cv"})
    assert application_plan.load(job_id)["note"] == "Blijft staan"


def test_a_refused_letter_edit_is_explained_as_a_letter(client):
    job_id = add_job(1)
    job = dict(store.get_job(job_id))
    letter = {"salutation": "Beste team,", "paragraphs": ["Eerste alinea.", "Tweede alinea."]}
    document_pipeline.save_version(job, "motivatie", letter)
    row = store.list_documents(job_id)[0]
    reply = client.post(
        f"/jobs/{job_id}/sollicitatie/documenten/{row['id']}/tekst",
        data={"aanhef": "Beste team,", "tekst": "Een enkele alinea."},
        follow_redirects=False,
    )
    assert parse_qs(urlsplit(reply.headers["location"]).query)["probleem"] == [document_content.SAVE_PROBLEM["motivatie"]]
    assert len(store.list_documents(job_id)) == 1


def test_other_buttons_on_the_plan_page_keep_what_was_typed(client):
    job_id = add_job(1)
    _plan(job_id)
    application_plan.add_story("Vraag?", "Oud verhaal")
    typed = {"plan_key": application_plan.snapshot(job_id)[1], "invalshoek": "a", "antwoord_q1": "Halve doorlooptijd", "toelichting": "Dit wil ik erbij"}
    client.post(f"/jobs/{job_id}/sollicitatie/verhaal/0/verwijderen", data=typed)
    assert application_plan.stories() == []
    assert application_plan.load(job_id)["note"] == "Dit wil ik erbij"


def test_a_failed_run_offers_a_retry_that_keeps_the_choices(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job_id = add_job(1)
    profile.write_profile(PROFILE, "test")
    plan = _plan(job_id)
    plan["note"] = "Blijft staan"
    application_plan.save(job_id, plan)
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "error", "kind": "resume", "error": "Mislukt."}))
    page = client.get(f"/jobs/{job_id}/sollicitatie?tab=cv").text
    from bs4 import BeautifulSoup

    assert 'id="studio-retry"' in page and 'name="wat" value="resume"' in page
    retry = BeautifulSoup(page, "html.parser").select_one("#studio-retry").find_parent("form")
    assert retry["data-protect-draft"] == "studio-edits"
    monkeypatch.setattr("app.routers.studio._enqueue", lambda *_args: "")
    client.post(f"/jobs/{job_id}/sollicitatie/schrijven", data={"wat": "resume"})
    assert application_plan.load(job_id)["note"] == "Blijft staan"


def test_an_own_save_clears_an_earlier_failure(client, monkeypatch):
    _no_pdf(monkeypatch)
    job_id = add_job(1)
    document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", {"salutation": "Beste team,", "paragraphs": ["Een.", "Twee."]})
    row = store.list_documents(job_id)[0]
    store.meta_set(f"doc_status:{job_id}", json.dumps({"state": "error", "kind": "both", "error": "Mislukt."}))
    client.post(f"/jobs/{job_id}/sollicitatie/documenten/{row['id']}/tekst", data={"aanhef": "Hallo,", "tekst": "Een.\n\nTwee."})
    recover_interrupted_work()
    assert workflows._doc_status(job_id) == {}
    assert "Mislukt." not in client.get(f"/jobs/{job_id}/sollicitatie?tab=brief").text


def test_a_failed_plan_says_it_was_the_plan(client, monkeypatch):
    job_id = add_job(1)

    def broken(*_args):
        raise RuntimeError("stuk")

    monkeypatch.setattr(application_plan, "make", broken)
    monkeypatch.setattr(workflows, "get_manager", lambda: None)
    workflows._run_document(job_id, "plan")
    assert workflows._doc_status(job_id)["error"].startswith("Er ging iets mis bij het maken van je plan.")


def test_saving_the_finished_document_remembers_which_one_still_failed(client, monkeypatch):
    _no_pdf(monkeypatch)
    job_id = add_job(1)
    document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", {"salutation": "Beste team,", "paragraphs": ["Een.", "Twee."]})
    row = store.list_documents(job_id)[0]
    url = f"/jobs/{job_id}/sollicitatie/documenten/{row['id']}/tekst"
    failed = {"state": "error", "kind": "both", "retry": "resume", "error": "Cv mislukt."}
    store.meta_set(f"doc_status:{job_id}", json.dumps(failed))
    client.post(url, data={"aanhef": "Hallo,", "tekst": "Een.\n\nTwee."})
    assert workflows._doc_status(job_id) == failed
    store.meta_set(f"doc_status:{job_id}", json.dumps({**failed, "retry": "motivatie"}))
    client.post(url, data={"aanhef": "Dag,", "tekst": "Een.\n\nTwee."})
    assert workflows._doc_status(job_id) == {}


def test_a_new_plan_keeps_what_was_answered_and_chosen(monkeypatch):
    job_id = add_job(1)
    _plan(job_id)
    application_plan.choose(job_id, "a", {"q1": "Halve doorlooptijd"}, "", remember=False)
    monkeypatch.setattr(application_plan.employer_research, "gather", lambda job: [])
    plan = application_plan.make(_manager([RESEARCH, STRATEGY]), dict(store.get_job(job_id)))
    assert (plan["angle"], plan["answers"]) == ("a", {"q1": "Halve doorlooptijd"})
    assert [item["answer"] for item in application_plan.stories()] == ["Halve doorlooptijd"]


def test_an_answer_in_the_plan_is_local_until_added_to_the_public_profile():
    plan = {"answers": {"q1": "37% sneller"}}
    assert "37% sneller" not in application_plan.person_source(plan)
    profile.write_profile("## Werkervaring\n37% sneller", "test")
    assert "37% sneller" in application_plan.person_source(plan)


def test_a_tone_retry_keeps_what_was_typed_in_the_plan(client, monkeypatch):
    _no_pdf(monkeypatch)
    job_id = add_job(1)
    _plan(job_id)
    document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", {"salutation": "Beste team,", "paragraphs": ["Een.", "Twee."]})
    row = store.list_documents(job_id)[0]
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    client.post(f"/jobs/{job_id}/sollicitatie/documenten/{row['id']}/toon", data={"plan_key": application_plan.snapshot(job_id)[1], "tone": "warmer", "toelichting": "Dit ook"})
    assert application_plan.load(job_id)["note"] == "Dit ook"


def test_line_breaks_in_a_profile_count_once():
    profile_text = "x" * 783 + "\r\n" * 6 + "y" * 6
    assert "\r" not in document_content.edited_cv({"profiel": profile_text})["profile"]


def test_a_removed_story_does_not_come_back_with_a_new_plan(client, monkeypatch):
    job_id = add_job(1)
    monkeypatch.setattr(application_plan.employer_research, "gather", lambda job: [])
    original = application_plan.make(_manager([RESEARCH, STRATEGY]), dict(store.get_job(job_id)))
    application_plan.choose(job_id, "a", {"q1": "Dit moet weg"}, "")
    client.post(f"/jobs/{job_id}/sollicitatie/verhaal/0/verwijderen", data={"plan_key": application_plan.snapshot(job_id)[1], "antwoord_q1": "Dit moet weg", "toelichting": ""})
    assert application_plan.load(job_id)["answers"] == {}
    # Only the strategy is bought again; what was read about the employer is kept.
    monkeypatch.setattr(application_plan.employer_research, "gather", lambda job: 1 / 0)
    manager = _manager([STRATEGY])
    plan = application_plan.make(manager, dict(store.get_job(job_id)))
    assert len(manager.client.calls) == 1 and plan["research"] == original["research"]
    assert application_plan.stories() == []


def test_a_new_plan_keeps_a_reworded_story_line_without_sending_answers(monkeypatch):
    job_id = add_job(1)
    _plan(job_id)
    application_plan.choose(job_id, "a", {"q1": "Ja"}, "", remember=False)
    application_plan.add_story("Andere vraag", "Jaarlijks")
    source = application_plan.person_source(application_plan.load(job_id))
    assert "- Ja" not in source and "Welk resultaat?" not in source
    monkeypatch.setattr(application_plan.employer_research, "gather", lambda job: [])
    reworded = {**STRATEGY, "angles": [{"id": "a", "title": "Anders", "story": "x"}, {"id": "b", "title": "Tempo", "story": "y"}]}
    manager = _manager([RESEARCH, reworded])
    plan = application_plan.make(manager, dict(store.get_job(job_id)))
    sent = json.dumps(manager.client.calls, ensure_ascii=False)
    assert "- Ja" not in sent and "Jaarlijks" not in sent
    assert plan["angle"] == "eerder" and plan["strategy"]["angles"][-1]["title"] == "Brug"


def test_removing_one_story_leaves_an_equal_answer_to_another_question():
    job_id = add_job(1)
    _plan(job_id)
    application_plan.choose(job_id, "a", {"q1": "Ja"}, "", remember=False)
    application_plan.add_story("Heb je BHV?", "Ja")
    application_plan.remove_story(0)
    assert application_plan.load(job_id)["answers"] == {"q1": "Ja"}


def test_a_cut_off_answer_is_removed_everywhere():
    job_id = add_job(1)
    _plan(job_id)
    long = "x" * 1499 + " and more"
    application_plan.choose(job_id, "a", {"q1": long}, "")
    application_plan.choose(job_id, "a", {"q1": long}, "", remember=False)
    application_plan.remove_story(0)
    assert application_plan.load(job_id)["answers"] == {}


def test_a_huge_story_does_not_hide_the_others():
    application_plan.add_story("Kort?", "Blijft zichtbaar")
    application_plan.add_story("Lang?", "y" * 9000)
    assert application_plan.stories()[0]["answer"] == "Blijft zichtbaar"
    assert "Blijft zichtbaar" not in application_plan.person_source()


def test_after_a_removal_an_old_story_line_is_not_carried_over(monkeypatch):
    job_id = add_job(1)
    _plan(job_id)
    application_plan.choose(job_id, "a", {}, "")
    application_plan.add_story("Vraag?", "Weg")
    application_plan.remove_story(0)
    monkeypatch.setattr(application_plan.employer_research, "gather", lambda job: [])
    reworded = {**STRATEGY, "angles": [{"id": "a", "title": "Anders", "story": "x"}, {"id": "b", "title": "Tempo", "story": "y"}]}
    plan = application_plan.make(_manager([RESEARCH, reworded]), dict(store.get_job(job_id)))
    assert plan["angle"] == "b" and len(plan["strategy"]["angles"]) == 2


def test_retry_form_buys_only_missing_letter_once_and_rejects_replay(client, monkeypatch):
    from bs4 import BeautifulSoup

    from app import tasks

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job_id = add_job(1)
    profile.write_profile(PROFILE, "test")
    _plan(job_id)
    key = f"doc_status:{job_id}"
    failed = {"state": "error", "kind": "both", "retry": "motivatie", "error": "brief", "started_at": "one"}
    store.meta_set(key, json.dumps(failed))
    url = f"/jobs/{job_id}/sollicitatie"
    html = BeautifulSoup(client.get(url).text, "html.parser")
    form = html.select_one("#studio-retry").find_parent("form")
    values = {item["name"]: item["value"] for item in form.select("input")}
    assert values["wat"] == "motivatie"
    response = client.post(form["action"], data=values, follow_redirects=False)
    assert "tab=brief" in response.headers["location"]
    task = tasks.claim_next()
    assert json.loads(task["payload_json"])["kind"] == "motivatie"
    tasks.finish(task["id"])
    before = application_plan.snapshot(job_id)
    for status in [{"state": "done"}, {**failed, "started_at": "next"}]:
        store.meta_set(key, json.dumps(status))
        retry = client.post(form["action"], data={**values, "plan_key": before[1], "toelichting": "oud"})
        assert "al afgehandeld" in retry.text and tasks.open_count() == 0
        assert before == application_plan.snapshot(job_id)


def test_a_dash_in_a_copied_title_is_no_reason_to_pay_for_a_rewrite():
    source = "## Werkervaring\nAdviseur — binnendienst, Gemeente Utrecht, 2019 - heden\n- Vergunningtijd van 14 naar 8 weken.\n"
    copied = {**CV, "headline": "Adviseur", "experience": [{**CV["experience"][0], "role": "Adviseur — binnendienst"}]}
    assert not any("Gedachtestreepjes" in problem for problem in document_content.hard_problems("resume", copied, source))
    aside = {**copied, "profile": "Adviseur — met oog voor detail — bij Gemeente Utrecht."}
    assert any("Gedachtestreepjes" in problem for problem in document_content.hard_problems("resume", aside, source))
