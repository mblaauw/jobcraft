"""Regression cases for Word structures and changes made while the studio is open."""
import io
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from docx import Document
from test_flexible_cv import cv_bytes
from test_jobs_page import add_job
from test_studio import CV, LETTER, PROFILE, _manager, _plan

from app import (
    application_plan,
    config,
    cv_ai,
    docs,
    document_contact,
    document_content,
    document_pipeline,
    profile,
    runtime,
    store,
)


def raw(doc):
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


@pytest.mark.parametrize("part", ["header", "footer", "first_page_header", "even_page_footer"])
def test_word_margins_are_rejected_on_import_and_render_and_visible_on_existing_versions(part):
    doc = Document(io.BytesIO(cv_bytes()))
    getattr(doc.sections[0], part).paragraphs[0].text = "old@example.invalid"
    with pytest.raises(ValueError, match="kop- en voetteksten"):
        docs.prepare_template(raw(doc))
    prepared, _ = docs.prepare_template(cv_bytes())
    doc = Document(io.BytesIO(prepared))
    getattr(doc.sections[0], part).paragraphs[0].text = "old@example.invalid"
    template = config.user_path(docs.CV_TEMPLATE, "templates")
    template.parent.mkdir(parents=True, exist_ok=True)
    doc.save(template)
    document_contact.save({"email": "confirmed@example.invalid", "name": "Test Naam"})
    job = dict(store.get_job(add_job()))
    with pytest.raises(ValueError, match="kop- en voetteksten"):
        document_pipeline.save_version(job, "resume", CV, design=document_pipeline.OWN_LAYOUT)
    assert not store.list_documents(job["id"])
    legacy = config.jobs_dir() / "earlier.docx"
    doc.save(legacy)
    check = document_contact.export_check({"docx_path": str(legacy.relative_to(config.DATA_DIR)), "meta_json": "{}"})
    assert check["stale"] and "old@example.invalid" in check["margins"]


@pytest.mark.parametrize("heading", ["Privé", "Open vragen:", "PRIVE", "Prive\u0301"])
def test_plain_word_privacy_heading_survives_flattening(heading):
    doc = Document(io.BytesIO(cv_bytes()))
    doc.add_heading(heading)
    doc.add_paragraph("VERBORGEN123 private@example.invalid")
    contact = {}
    text = cv_ai.source_text("bestand", raw=raw(doc), filename="test.docx", contact=contact)
    assert "Experience stays unchanged" in text and "VERBORGEN123" not in text
    assert "private@example.invalid" not in str(contact)


@pytest.mark.parametrize("label", ["Privé", "Prive\u0301:", "Open vragen"])
@pytest.mark.parametrize("column", [0, 1])
def test_flattened_word_row_is_private_in_both_imports(client, label, column):
    doc = Document(io.BytesIO(cv_bytes()))
    doc.add_heading("Werkervaring")
    doc.add_paragraph("Openbare werkervaring als adviseur. " * 5)
    cells = doc.add_table(rows=1, cols=3).rows[0].cells
    cells[0].text = "Notitie"
    cells[column].text = label
    cells[2].text = "VERBORGEN123 private@example.invalid"
    doc.add_paragraph("VERBORGEN456")
    data = raw(doc)
    contact = {}
    text = cv_ai.source_text("bestand", raw=data, filename="test.docx", contact=contact)
    preview = client.post("/start/cv", files={"cv": ("test.docx", data)}, data={"terug": "account"})
    assert preview.status_code == 200 and "Annuleren" in preview.text
    for value in (preview.text, text):
        assert "Openbare werkervaring" in value and "VERBORGEN" not in value
        assert "private@example.invalid" not in value
    assert "private@example.invalid" not in str(contact)


@pytest.mark.parametrize("claim", ["Ik was teamleider bij Fabriek.", "Ik gaf leiding bij Fabriek."])
def test_employer_in_letter_does_not_establish_prior_employment(claim):
    content = {**LETTER, "paragraphs": [claim]}
    assert document_content.letter_evidence(content, "Adviseur", "Fabriek zoekt iemand.")
    assert not document_content.letter_evidence(content, "Teamleider bij Fabriek", "")


@pytest.mark.parametrize("mode", ["retone", "layout"])
def test_removal_before_publication_discards_staged_files(monkeypatch, mode):
    job = dict(store.get_job(add_job()))
    _plan(job["id"])
    application_plan.choose(job["id"], "b", {"q1": "Verwijderd voorbeeld"}, "")
    manager = _manager([LETTER])
    monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
    if mode == "retone":
        generate = manager.generate

        def delayed(*args, **kwargs):
            result = generate(*args, **kwargs)
            application_plan.remove_story(0)
            return result

        monkeypatch.setattr(manager, "generate", delayed)
    else:
        render = document_pipeline._render_fitted

        def rendering(*args, **kwargs):
            result = render(*args, **kwargs)
            application_plan.remove_story(0)
            return result

        monkeypatch.setattr(document_pipeline, "_render_fitted", rendering)
        monkeypatch.setattr(document_pipeline, "write_reviewed", lambda *args, **kwargs: (LETTER, {}))
    with pytest.raises(ValueError, match="verwijderd verhaal"):
        if mode == "retone":
            document_pipeline.retone(manager, job, "motivatie", LETTER, {"profile_key": application_plan.profile_key()}, "warmer")
        else:
            document_pipeline.create(manager, job, "motivatie")
    assert not application_plan.stories()
    assert not store.list_documents(job["id"])
    assert not list(config.jobs_dir().rglob("*.docx"))


@pytest.mark.parametrize("action", ["schrijven", "plan", "gegevens"])
def test_stale_tab_cannot_reintroduce_a_deleted_answer(client, monkeypatch, action):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    profile.write_profile(PROFILE, "test")
    job = add_job()
    _plan(job)
    application_plan.choose(job, "b", {"q1": "Oud antwoord"}, "")
    url = f"/jobs/{job}/sollicitatie"
    page = BeautifulSoup(client.get(url).text, "html.parser")
    key = page.select_one("#plan-form [name=plan_key]")["value"]
    application_plan.remove_story(0)
    _plan(job)
    form = {"plan_key": key, "antwoord_q1": "Oud antwoord", "toelichting": ""}
    response = client.post(f"{url}/{action}", data=form)
    assert "plan is intussen gewijzigd" in response.text
    assert not application_plan.stories() and not application_plan.load(job)["answers"]
    assert not store.meta_get(f"doc_status:{job}")
