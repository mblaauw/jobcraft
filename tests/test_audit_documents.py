"""Release gates for the audit. Exercise actual documents and shared storage."""
import io
import json
import os
import subprocess
import sys
import zipfile

import pytest
from docx import Document
from test_cv import READ
from test_jobs_page import add_job, client  # noqa: F401
from test_studio import CV, GOOD, JOB, LETTER, PROFILE, _manager, _plan

from app import (
    application_plan,
    config,
    cv_ai,
    cv_model,
    docs,
    document_contact,
    document_pipeline,
    profile,
    profile_check,
    store,
    tenancy,
)


@pytest.mark.parametrize("heading", ["## Privé", "# Privé", "## Open vragen", "## Werkervaring\n### Privé"])
def test_private_contacts_never_reach_files_or_prompts(heading, monkeypatch):
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    secret = "private@example.invalid"
    profile.write_profile(f"{heading}\n{secret}\n\n## Over mij\nPlanner", "test")
    store.meta_set("digest_email", "digest@example.invalid")
    assert not document_contact.load()["email"]
    assert not profile_check.contact_apart(profile.read_profile())[1].get("email")
    assert secret not in application_plan.person_source()
    document_contact.suggest({"name": "Test Persoon", "email": "suggested@example.invalid"})
    job = dict(store.get_job(add_job()))
    for kind, content in (("motivatie", LETTER), ("resume", CV)):
        document_pipeline.save_version(job, kind, content)
    for row in store.list_documents(job["id"]):
        with zipfile.ZipFile(config.DATA_DIR / row["docx_path"]) as doc:
            assert b"@example.invalid" not in doc.read("word/document.xml")


def test_contact_suggestions_wait_for_confirmation_and_name_is_redacted(client):  # noqa: F811
    doc = Document()
    for line in ["Noor Testpersoon", "test@example.invalid", "Werkervaring", "Adviseur bij Testbedrijf. " * 7]:
        doc.add_paragraph(line)
    out = io.BytesIO()
    doc.save(out)
    page = client.post("/start/cv", files={"cv": ("cv.docx", out.getvalue())}, data={"terug": "account"})
    assert "Annuleren" in page.text
    assert not store.meta_get(document_contact.SUGGESTED)
    text = cv_ai.source_text("bestand", raw=out.getvalue(), filename="cv.docx")
    assert "Testpersoon" not in text and "@example" not in text
    assert not store.meta_get(document_contact.SUGGESTED)
    assert "SECRET" not in cv_ai.source_text("tekst", "Adviseur met ervaring. " * 8 + "\n## Privé\nSECRET")


def test_account_update_then_language_edit_preserves_new_experience(client):  # noqa: F811
    cv_model.save(cv_model.from_read(READ), "initial")
    client.post("/start/cv/confirm", data={"terug": "account", "section_experience": "Nieuw werk als gids"})
    assert cv_model.load()["roles"][0]["title"] == "Nieuw werk als gids"
    client.post("/profile/cv/lijst/languages", data={"tekst": "Duits"})
    assert "Nieuw werk als gids" in profile.read_profile() and "Voorbeeldbedrijf" not in profile.read_profile()
    original = next(row for row in store.list_profile_versions() if row["note"] == "snelle start")
    client.post(f"/profile/restore/{original['id']}")
    client.post("/profile/cv/lijst/languages", data={"tekst": "Engels"})
    assert "Voorbeeldbedrijf" in profile.read_profile() and "Nieuw werk als gids" not in profile.read_profile()


def test_stale_pending_import_cannot_write_after_edit(client):  # noqa: F811
    store.meta_set(cv_ai.DRAFT_KEY, json.dumps({"base": cv_model.profile_digest(), "data": cv_model.from_read(READ)}))
    profile.merge_sections({"Werkervaring": "Recente baan"})
    client.post("/profile/cv/omzetting", data={"wat": "overnemen"})
    assert "Recente baan" in profile.read_profile() and cv_model.load() is None


def test_processes_contending_for_same_number_publish_distinct_documents(tmp_path):
    job_id = add_job()
    script = """
import sys, time
from pathlib import Path
from app import store, docs, document_pipeline, tenancy
root, marker = Path(sys.argv[1]), sys.argv[2]
original = docs._next_document_version
def overlap(*args):
    minimum = original(*args)
    (root / marker).touch()
    for i in range(500):
        if (root / 'A').exists() and (root / 'B').exists():
            return minimum
        time.sleep(.01)
    raise RuntimeError("writers failed to overlap")
docs._next_document_version = overlap
docs.convert_pdf = lambda path: None
with tenancy.legacy_scope():
    document_pipeline.save_version(dict(store.get_job(int(sys.argv[3]))), "motivatie",
        {"salutation": "Beste lezer,", "paragraphs": ["Unieke versie " + marker, "Groet."]})
"""
    env = {**os.environ, "APP_DATA_DIR": str(config.DATA_DIR), "APP_RUNTIME_DIR": str(config.RUNTIME_DIR),
           "APP_SEED_DIR": str(config.SEED_DIR)}
    children = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), marker, str(job_id)], env=env)
                for marker in ("A", "B")]
    try:
        assert [child.wait(timeout=20) for child in children] == [0, 0]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    rows = store.list_documents(job_id)
    assert [row["version"] for row in rows] == [2, 1]
    for row in rows:
        path = config.DATA_DIR / row["docx_path"]
        meta = json.loads(row["meta_json"])
        assert json.loads(path.with_suffix(".json").read_text()) == meta
        assert meta["content"]["paragraphs"][0] in Document(path).element.xml


def test_failed_render_and_orphans_do_not_overwrite(monkeypatch):
    job = dict(store.get_job(add_job()))
    directory = docs._job_dir(job)
    original = directory / "resume-v1.docx"
    original.write_bytes(b"existing")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("conversion interrupted")
        patch.setattr(document_pipeline, "_render_fitted", fail)
        with pytest.raises(OSError):
            document_pipeline.save_version(job, "resume", CV)
    assert not store.list_documents(job["id"])
    assert not list(directory.glob(".pending-*"))
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    assert document_pipeline.save_version(job, "resume", CV)["version"] == 3
    assert original.read_bytes() == b"existing"


def test_vacancy_does_not_substantiate_candidate_claims():
    role = {**CV["experience"][0], "role": "Teamleider", "organisation": "Fabriek", "bullets": ["Ik stuurde 25 mensen aan."]}
    employer = "Teamleider bij Fabriek. Je stuurt 25 mensen aan."
    problems = document_pipeline._hard_problems("resume", {**CV, "experience": [role]}, PROFILE, employer)
    assert all(any(value in problem for problem in problems) for value in ("Teamleider", "Fabriek", "25"))
    letter = {**LETTER, "paragraphs": ["Ik stuurde 25 mensen aan.", "Groet."]}
    assert any("25" in p for p in document_pipeline._hard_problems("motivatie", letter, PROFILE, employer))


def test_rewrite_never_displays_previous_review(monkeypatch):
    profile.write_profile(PROFILE, "test")
    budget = iter([False, False, True])
    monkeypatch.setattr(document_pipeline, "budget_reached", lambda: next(budget))
    manager = _manager([LETTER, {**GOOD, "score": 65}, LETTER])
    _, review = document_pipeline.write_reviewed(manager, JOB, "motivatie", {})
    assert review == {"score": None, "warnings": []}


def test_deleted_story_invalidates_derived_evidence_on_other_jobs():
    first, other = add_job("A"), add_job("B")
    _plan(first)
    application_plan.choose(first, "a", {"q1": "Geheim project"}, "")
    plan = _plan(other)
    plan["strategy"] = {**plan["strategy"], "evidence": [{"proof": "Geheim project"}]}
    application_plan.save(other, plan)
    application_plan.remove_story(0)
    for job_id in (first, other):
        plan = application_plan.load(job_id)
        assert plan["needs_strategy"]
        assert "Geheim project" not in document_pipeline._write_prompt("resume", JOB, plan)


def test_stale_snapshot_merges_only_its_changes_and_refuses_same_section_conflict():
    cv_model.save(cv_model.from_read(READ), "initial")
    first = cv_model.load()
    second = cv_model.load()
    profile.merge_sections({"Werkervaring": "Nieuwe functie"})
    first["languages"] = ["Duits"]
    cv_model.save(first, "one field")
    assert "Nieuwe functie" in profile.read_profile()
    second["languages"] = ["Frans"]
    with pytest.raises(cv_model.StaleEdit):
        cv_model.save(second, "conflict")
    assert cv_model.load()["languages"] == ["Duits"]


def test_stale_form_and_cancelled_preview_cannot_publish(client):  # noqa: F811
    from bs4 import BeautifulSoup

    from app import cv_uploads

    cv_model.save(cv_model.from_read(READ), "initial")
    base = cv_model.digest(cv_model.load())
    profile.merge_sections({"Over mij": "Mijn nieuwe profiel"})
    page = client.post("/profile/cv/over-mij", data={"tekst": "Oud", "base": base})
    assert "intussen gewijzigd" in page.text and "Mijn nieuwe profiel" in profile.read_profile()
    pasted = "Noor Kandidaat\nnoor@example.invalid\n" + "Adviseur bij het waterschap. " * 7
    response = client.post("/profile/cv/inlezen", data={"tekst": pasted})
    token = BeautifulSoup(response.text, "html.parser").select_one('[name="contact_token"]')["value"]
    assert token and "Kandidaat" not in response.text and not store.meta_get(cv_ai.TEXT_KEY)
    client.post("/profile/cv/inlezen", data={"actie": "annuleren", "contact_token": token})
    assert not (cv_uploads._directory() / ".contact").exists()
    assert not store.meta_get(document_contact.SUGGESTED)


def test_hand_edits_share_the_immutable_sequence_and_cleanup(monkeypatch):
    from app import document_edits, document_versions

    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    monkeypatch.setattr(docs, "ensure_templates", lambda: None)
    monkeypatch.setattr(docs, "cv_identity", lambda: {"name": ["Test"], "contact": []})
    job = dict(store.get_job(add_job()))
    assert document_versions.reserve(job["id"], "motivatie", 1) == 1
    assert document_edits.save_edited_version(job, "motivatie", LETTER) == 2
    path = config.DATA_DIR / store.list_documents(job["id"])[0]["docx_path"]
    original = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("database unavailable")

        patch.setattr(store, "add_document", fail)
        with pytest.raises(OSError):
            document_edits.save_edited_version(job, "motivatie", LETTER)
    assert not list(path.parent.glob("motivatie-v3.*"))
    assert path.read_bytes() == original


def test_review_does_not_follow_changed_text_or_deleted_story(monkeypatch):
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    job = dict(store.get_job(add_job()))
    _plan(job["id"])
    application_plan.add_story("Project?", "Een tuin")
    meta = document_pipeline.save_version(job, "motivatie", LETTER, review=GOOD)["meta"]
    changed = {**LETTER, "salutation": "Beste collega's"}
    assert not document_pipeline.checked_review(changed, meta["review"])
    assert document_pipeline.can_rewrite(meta)
    application_plan.remove_story(0)
    with pytest.raises(ValueError, match="verwijderd verhaal"):
        document_pipeline.retone(None, job, "motivatie", LETTER, meta, "korter")


def test_a_rewrite_keeps_the_doubt_about_a_phrase_that_is_still_there(monkeypatch):
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    job = dict(store.get_job(add_job()))
    _plan(job["id"])
    doubts = ['"Beste team" staat niet in de gegevens.', '"tien jaar ervaring" staat niet in de gegevens.']
    meta = document_pipeline.save_version(job, "motivatie", LETTER, review={**GOOD, "unsupported": doubts})["meta"]
    monkeypatch.setattr(application_plan, "call_json", lambda *args, **kwargs: LETTER)
    again = document_pipeline.retone(None, job, "motivatie", LETTER, meta, "korter")["meta"]
    assert again["review"]["unsupported"] == doubts[:1]


def test_private_word_template_is_rejected_even_if_prepared_before_the_guard(monkeypatch):
    from test_flexible_cv import cv_bytes

    doc = Document(io.BytesIO(cv_bytes()))
    doc.add_paragraph("## Privé")
    doc.add_paragraph("private@example.invalid")
    out = io.BytesIO()
    doc.save(out)
    with pytest.raises(ValueError, match="Privé"):
        docs.prepare_template(out.getvalue())

    prepared, _ = docs.prepare_template(cv_bytes())
    doc = Document(io.BytesIO(prepared))
    doc.add_paragraph("Open vragen")
    doc.add_paragraph("private@example.invalid")
    path = config.user_path(docs.CV_TEMPLATE, "templates")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    job = dict(store.get_job(add_job()))
    assert not document_pipeline.own_layout_available()
    with pytest.raises(ValueError, match="Privé"):
        document_pipeline.save_version(job, "resume", CV, design=document_pipeline.OWN_LAYOUT)
    assert not store.list_documents(job["id"])


def test_download_reviews_the_actual_old_header_after_an_edit(client, monkeypatch):  # noqa: F811
    from test_flexible_cv import cv_bytes, install

    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    install(cv_bytes())
    document_contact.save({"name": "Test Naam", "email": "first@example.invalid"})
    job = dict(store.get_job(add_job()))
    version = document_pipeline.save_version(job, "resume", CV, design=document_pipeline.OWN_LAYOUT)
    document_contact.save({"name": "Andere Naam", "email": "later@example.invalid"})
    path = f"/jobs/{job['id']}/documents/{version['id']}/docx"
    page = client.get(path).text
    assert "first@example.invalid" in page and "later@example.invalid" not in page
    assert "kunnen afwijken" in page and "Synthetic Person" not in page
    assert "Gecontroleerd" in client.get(path + "?checked=0").text
    download = client.get(path + f"?checked={version['id']}")
    assert download.content.startswith(b"PK")
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        xml = archive.read("word/document.xml")
    assert b"first@example.invalid" in xml and b"Synthetic Person" not in xml


def test_stale_review_and_story_forms_are_bound_to_what_was_shown(client):  # noqa: F811
    from bs4 import BeautifulSoup

    initial = {"data": cv_model.from_read(READ), "base": cv_model.profile_digest()}
    store.meta_set(cv_ai.DRAFT_KEY, json.dumps(initial))
    page = BeautifulSoup(client.get("/profile").text, "html.parser")
    key = page.select_one("input[name=draft_key]")["value"]
    store.meta_set(cv_ai.DRAFT_KEY, json.dumps({**initial, "contact": {"name": "Een Ander"}}))
    response = client.post("/profile/cv/omzetting", data={"wat": "overnemen", "draft_key": key})
    assert "voorstel is intussen gewijzigd" in response.text and not cv_model.load()
    job = add_job()
    _plan(job)
    for value in ("A", "B", "C"):
        application_plan.add_story("Project?", value)
    key = application_plan.story_id(application_plan.stories()[1])
    application_plan.remove_story(0)
    client.post(f"/jobs/{job}/sollicitatie/verhaal/1/verwijderen", data={"story_key": key})
    assert [s["answer"] for s in application_plan.stories()] == ["C"]


def test_parallel_same_section_edits_preserve_the_first_winner():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    cv_model.save(cv_model.from_read(READ), "original")
    barrier = threading.Barrier(2)

    def edit(language):
        data = cv_model.load()
        data["languages"] = [language]
        barrier.wait(timeout=5)
        try:
            cv_model.save(data, "edit")
        except cv_model.StaleEdit:
            return None
        return language

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(tenancy.capture(edit), ("Duits", "Frans")))
    assert [result for result in results if result] == cv_model.load()["languages"]


def test_import_interrupted_by_edit_cannot_appear_successful(client, monkeypatch):  # noqa: F811
    from app import tasks, tenancy

    store.meta_set(cv_ai.TEXT_KEY, json.dumps({"text": "old", "base": cv_model.profile_digest()}))
    monkeypatch.setattr(cv_ai, "get_manager", lambda: None)

    def read(*args):
        profile.merge_sections({"Over mij": "Recente wijziging"})
        return READ

    monkeypatch.setattr(cv_ai, "read", read)
    with tenancy.scope({"id": tenancy.LEGACY_ID}):
        outcome = cv_ai._task_import({"kind": "cv_import", "owner": tenancy.LEGACY_ID})
    assert isinstance(outcome, tasks.Failed)
    assert cv_ai.text_waiting()
    assert cv_ai.status()["state"] == "error" and "Recente wijziging" in profile.read_profile()


def test_no_contacts_in_the_brief_coach_or_actual_writing_request(monkeypatch):
    marker = "story@example.invalid"
    job = dict(store.get_job(add_job()))
    _plan(job["id"])
    plan = application_plan.choose(job["id"], "b", {"q1": marker}, marker)
    assert marker not in cv_ai._other_sources()
    assert marker not in document_pipeline._write_prompt("motivatie", job, plan)
    manager = _manager([LETTER, GOOD])
    document_pipeline.write_reviewed(manager, job, "motivatie", plan)
    assert marker not in json.dumps(manager.client.calls)


def test_implicit_experience_requires_support_but_employer_name_is_allowed():
    letter = {**LETTER, "paragraphs": ["Ik solliciteer bij Fabriek.", "Leidinggegeven aan 25 medewerkers."]}
    issues = document_pipeline._hard_problems("motivatie", letter, PROFILE, "Fabriek zoekt iemand voor 25 medewerkers.")
    assert any("25" in issue for issue in issues)
    assert not any("Fabriek" in issue for issue in issues)


def test_critic_retry_stops_at_budget(monkeypatch):
    limits = iter([False, True])
    monkeypatch.setattr(application_plan, "budget_reached", lambda: next(limits))
    manager = _manager(["bad json", GOOD])
    with pytest.raises(ValueError, match="daglimiet"):
        application_plan.call_json(manager, "read", agent="critic", model=document_pipeline.CriticReview, ref="")
    assert len(manager.client.calls) == 1


def test_deletion_during_generation_prevents_followup_prompts_and_publication(monkeypatch):
    job = dict(store.get_job(add_job()))
    _plan(job["id"])
    application_plan.choose(job["id"], "b", {"q1": "Verwijderd voorbeeld"}, "")
    manager = _manager([LETTER, GOOD])
    generate = manager.generate

    def first_call(*args, **kwargs):
        result = generate(*args, **kwargs)
        application_plan.remove_story(0)
        return result

    monkeypatch.setattr(manager, "generate", first_call)
    with pytest.raises(ValueError, match="gewijzigd"):
        document_pipeline.create(manager, job, "motivatie")
    assert len(manager.client.calls) == 1
    assert not store.list_documents(job["id"])
    assert "Verwijderd voorbeeld" not in application_plan.person_source(application_plan.load(job["id"]))
