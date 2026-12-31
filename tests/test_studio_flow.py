"""Studio edits, board hand-off and administrative screens with isolated accounts."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import (
    ai_log,
    application_plan,
    auth,
    docs,
    document_contact,
    document_pipeline,
    insights,
    job_verdict,
    main,
    profile,
    runtime,
    store,
    tasks,
)
from app.routers import admin_ai
from app.scoring.route import Route
from tests.auth_helpers import login
from tests.factories import add_job


def _page(response):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


@pytest.fixture()
def studio_job(client, monkeypatch):
    monkeypatch.setattr(docs, "convert_pdf", lambda _: None)
    job = add_job()
    profile.write_profile("## Over mij\nIk maak planningen voor een klein team.", "test")
    application_plan.save(job, {
        "research": {"language": "nl"}, "strategy": {}, "angle": "",
        "answers": {}, "note": "", "pages": [],
    })
    return dict(store.get_job(job))


def _letter(job):
    return document_pipeline.save_version(
        job, "motivatie", {"salutation": "Beste team,", "paragraphs": ["Mijn brief.", "Mijn afsluiting."]},
        review={"score": 90, "warnings": ["De brief is te kort."]},
    )


def test_studio_links_to_its_application_without_resetting_later_stages(client, studio_job):
    job_id = studio_job["id"]
    _letter(studio_job)
    link = f"/jobs/{job_id}/sollicitatie?tab=brief"
    page = _page(client.get(link))
    form = page.select_one("#studio-applied").find_parent("form")
    values = {field["name"]: field["value"] for field in form.select("input")}
    target = f"/sollicitaties#sollicitatie-{job_id}"
    assert values["next"] == target
    assert values["status"] == "applied"
    response = client.post(form["action"], data=values, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == target
    assert store.get_job(job_id)["status"] == "applied"
    page = _page(client.get(link))
    assert page.select_one(f'.desk-rail a[href="{target}"]') and not page.select_one("#studio-applied")
    store.update_job_status(job_id, "interview")
    client.post(form["action"], data=values)
    assert store.get_job(job_id)["status"] == "interview"


def test_board_marks_one_next_action_and_confirms_saves_on_the_same_card(client):
    jobs = [add_job(i) for i in range(3)]
    for job in jobs:
        store.update_job_status(job, "saved")
    result = client.post(f"/sollicitaties/{jobs[-1]}", data={"status": "saved", "note": "Bel morgen."})
    assert result.url.fragment == f"sollicitatie-{jobs[-1]}"
    page = _page(result)
    assert len(page.select(".button.primary")) == 1
    assert page.select_one(f'#sollicitatie-{jobs[-1]} [role="status"][autofocus]')
    assert len(page.select('textarea[name="note"][maxlength="2000"]')) == 3
    for job in jobs:
        store.update_job_status(job, "applied")
    assert len(_page(client.get("/sollicitaties")).select(".app-edit summary.primary")) == 1


def test_letter_editor_and_recovery_make_new_versions_without_stale_reviews(client, studio_job):
    original = _letter(studio_job)
    link = f"/jobs/{studio_job['id']}/sollicitatie?tab=brief"
    page = _page(client.get(link))
    assert page.select_one('[data-studio-panel="brief"] .desk-paper #studio-edits #e-text')
    assert page.select_one(".edit-save #letter-count").text == "4 woorden"
    assert "170 tot 270" in page.select_one("#letter-target").get_text()
    assert "cv-systemen" not in page.get_text()
    assert "Dit staat er wel" not in page.get_text()
    assert page.select_one(".swatch span:not(.visually-hidden)").text
    assert "nieuwe versie zonder AI" in page.select_one(".look-form").text
    assert page.select_one("#review-title")
    retry = page.select_one(".sheet-none form")
    assert retry["action"].endswith("/opmaak")
    values = {field["name"]: field["value"] for field in retry.select("input")}
    assert values["design"] == original["meta"]["design"]
    assert values["colour"] == original["meta"]["colour"]
    _page(client.post(retry["action"], data=values))
    updated = _page(client.post(
        page.select_one("#studio-edits")["action"],
        data={"aanhef": "Beste team,", "tekst": "Een nieuwe tekst.\n\nTweede alinea."},
    ))
    assert updated.select_one("#studio-unreviewed")
    assert not updated.select_one("#review-title")
    assert updated.select_one("#e-text").text.startswith("Een nieuwe tekst.")
    assert len(store.list_documents(studio_job["id"])) == 3


def test_cv_requires_explicit_omission_even_when_role_or_count_is_missing(client, studio_job):
    content = {
        "headline": "Planner", "profile": "Ik maak de planning. " * 4,
        "highlights": ["Teams", "Werk"], "experience": [
            {"role": "Planner", "organisation": "Bedrijf", "period": "2022", "bullets": ["Planning"]},
        ], "education": [], "skills": [], "languages": [],
    }
    result = document_pipeline.save_version(studio_job, "resume", content)
    page = _page(client.get(f"/jobs/{studio_job['id']}/sollicitatie?tab=cv"))
    assert page.select_one('.desk-paper input[name="weglaten_0"][data-omit-role]')
    endpoint = page.select_one("#studio-edits")["action"]
    values = {"kop": content["headline"], "profiel": content["profile"], "hoogtepunten": "Teams\nWerk"}
    for count in ("0", "1", "200000000"):
        refused = client.post(endpoint, data={**values, "rollen": count, "rol_0": " "}, follow_redirects=False)
        assert "probleem=" in refused.headers["location"]
        assert len(store.list_documents(studio_job["id"])) == 1
    updated = _page(client.post(endpoint, data={**values, "rollen": "1", "weglaten_0": "1"}))
    assert not updated.select_one(".edit-role")
    assert "Planner" in store.get_document(result["id"])["meta_json"]
    assert len(store.list_documents(studio_job["id"])) == 2


@pytest.mark.parametrize("endpoint", ["gegevens", "schrijven"])
def test_bad_contact_details_reopen_the_editor_with_associated_messages(client, studio_job, endpoint):
    link = f"/jobs/{studio_job['id']}/sollicitatie"
    response = client.post(
        link + "/" + endpoint, data={"name": "Sam Voorbeeld", "tab": "plan", "email": "oops", "linkedin": "invalid"},
    )
    assert response.status_code == 422
    page = BeautifulSoup(response.text, "html.parser")
    for field in ("email", "linkedin"):
        control = page.select_one(f'#c-{field}[aria-invalid="true"]')
        assert page.find(id=control["aria-describedby"]).text
    assert page.select_one("#c-name")["value"] == "Sam Voorbeeld"
    assert page.select_one(".studio-tabs a")["href"] == link + "?tab=plan"


def test_first_complete_contact_is_kept_on_write_even_when_ai_is_off(client, studio_job, monkeypatch):
    from app.routers import studio

    monkeypatch.setattr(studio, "ai_available", lambda: False)
    link = f"/jobs/{studio_job['id']}/sollicitatie"
    page = _page(client.get(link + "?tab=plan"))
    form = {i["name"]: i.get("value", "") for i in page.select("#contact-form input")}
    form.update(name="Test Naam", email="nieuw@example.org")
    response = client.post(link + "/schrijven", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert document_contact.for_document()["email"] == "nieuw@example.org"


def test_changed_contact_requires_confirmation_before_writing(client, studio_job, monkeypatch):
    from app.routers import studio

    link = f"/jobs/{studio_job['id']}/sollicitatie"
    old = {"name": "Test Naam", "email": "oud@example.org"}
    document_contact.save(old)
    called = []
    monkeypatch.setattr(studio, "_enqueue", lambda *args: called.append(args) or "")
    monkeypatch.setitem(studio.templates.env.globals, "ai_available", lambda: True)
    monkeypatch.setattr(studio, "ai_available", lambda: True)
    monkeypatch.setattr(studio, "budget_reached", lambda: False)
    original = _page(client.get(link + "?tab=plan"))
    form = {i["name"]: i.get("value", "") for i in original.select("#contact-form input")}
    form.update(email="nieuw@example.org", toelichting="Mijn plan", plan_key=application_plan.snapshot(studio_job["id"])[1])
    response = client.post(link + "/schrijven", data=form, follow_redirects=False)
    assert response.status_code == 422 and not called
    assert document_contact.for_document()["email"] == old["email"]
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one(".plan-contact-saved[open] #c-email")["value"] == "nieuw@example.org"
    assert "Gegevens opslaan" in page.select_one("[role=alert]").text
    assert page.select_one("#plan-note").text == "Mijn plan"
    assert page.select_one(".studio-tabs a")["href"] == link + "?tab=plan"
    saved = client.post(link + "/gegevens", data=form, follow_redirects=False)
    assert saved.status_code == 303 and document_contact.for_document()["email"] == "nieuw@example.org"
    assert application_plan.load(studio_job["id"])["note"] == "Mijn plan"
    current = _page(client.get(link + "?tab=plan"))
    ready = {i["name"]: i.get("value", "") for i in current.select("#contact-form input")}
    assert client.post(link + "/schrijven", data=ready, follow_redirects=False).status_code == 303
    assert len(called) == 1


@pytest.mark.parametrize("endpoint", ["gegevens", "schrijven"])
def test_stale_contact_cannot_repopulate_cleared_address(client, studio_job, endpoint):
    document_contact.save({"name": "Test Naam", "email": "oud@example.org"})
    link = f"/jobs/{studio_job['id']}/sollicitatie"
    page = _page(client.get(link + "?tab=plan"))
    form = {i["name"]: i.get("value", "") for i in page.select("#contact-form input")}
    document_contact.save({})
    response = client.post(link + "/" + endpoint, data=form, follow_redirects=False)
    assert response.status_code == 422 and "intussen" in response.text
    assert not document_contact.for_document()["email"]


def test_preview_only_embeds_available_pages_and_links_full_pdf(client, studio_job, monkeypatch):
    from app.routers import studio

    result = _letter(studio_job)
    original = studio._versions

    def long_letter(job_id, kind):
        rows = original(job_id, kind)
        for item in rows:
            item["row"] = dict(item["row"]) | {"pdf_path": "test.pdf"}
            item["meta"]["pages"] = 6
        return rows

    monkeypatch.setattr(studio, "_versions", long_letter)
    monkeypatch.setattr(studio.shutil, "which", lambda _: "pdftoppm")
    link = f"/jobs/{studio_job['id']}/sollicitatie"
    page = _page(client.get(link + "?tab=brief"))
    pages = page.select("img.sheet")
    assert len(pages) == 4 and pages[-1]["src"].endswith("/voorbeeld/4.png")
    assert "eerste 4 van 6" in page.select_one(".desk-paper").get_text()
    assert page.select_one("#studio-pdf")["href"].endswith(f"/documents/{result['id']}/pdf")
    assert client.get(link + f"/documenten/{result['id']}/voorbeeld/5.png").status_code == 404


@pytest.fixture()
def admin(client):
    auth._insert_user("admin-fixture", "beheer", "Beheer", auth.ROLE_ADMIN, "fixture-password")
    session = TestClient(main.app)
    assert login(session, "beheer", "fixture-password").status_code == 303
    yield session
    session.close()


def test_log_pages_preserve_filters_and_are_separate_from_models_and_usage(admin, monkeypatch):
    model = "team/a+b"
    for _ in range(admin_ai.LOG_PAGE_SIZE + 1):
        ai_log.record("cv_writer", model, [], "")
    ai_log.record("other", model, [], "")
    ai_log.record("cv_writer", "wrong", [], "")
    models = _page(admin.get("/admin/ai"))
    assert models.select_one(".model-save button[form=routes-form]")
    assert not models.select_one("#usage-title, #log-title")
    assert len(models.select(".route-group[open]")) == 1
    monkeypatch.setattr(admin_ai.model_routes, "available_models", lambda: pytest.fail("unnecessary model lookup"))
    usage = _page(admin.get("/admin/ai?tab=gebruik"))
    assert usage.select_one("#usage-title") and not usage.select_one("#routes-form, #log-title")
    filters = {"taak": "cv_writer", "model": model, "account": "legacy"}
    log = _page(admin.get("/admin/ai", params={**filters, "pagina": "-2"}))
    assert log.select_one("#log-title") and not log.select_one("#routes-form, #usage-title")
    assert len(log.select("tbody tr")) == admin_ai.LOG_PAGE_SIZE
    next_page = log.select_one('a[rel="next"]')["href"]
    assert dict(parse_qs(urlsplit(next_page).query)) == {
        "tab": ["logboek"], "pagina": ["2"], **{key: [value] for key, value in filters.items()},
    }
    last = _page(admin.get("/admin/ai" + next_page))
    assert len(last.select("tbody tr")) == 1 and last.select_one('a[rel="prev"]')
    assert not last.select_one('a[rel="next"]')
    assert last.select_one("tbody tr a")["href"] not in {a["href"] for a in log.select("tbody tr a")}


def test_user_menu_supports_dismissal_and_plurals(admin):
    second = TestClient(main.app)
    try:
        assert login(second, "beheer", "fixture-password").status_code == 303
        page = _page(admin.get("/users"))
        assert "2 apparaten" in page.get_text()
        assert page.select_one(".row-menu[data-menu] > summary")
    finally:
        second.close()


def test_explicit_assessment_retry_follows_original_route_and_cannot_replay(client, monkeypatch):
    job_id = add_job()
    job = store.get_job(job_id)
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    monkeypatch.setattr(job_verdict, "route_for", lambda *_: Route("wait", "no_signals", ""))
    monkeypatch.setattr(job_verdict, "budget_reached", lambda: False)
    assert job_verdict.request(job)
    failed = tasks.claim_next()
    tasks.fail(failed["id"], "synthetic")
    url = f"/jobs/{job_id}/oordeel"
    page = _page(client.get(url))
    form = page.select_one("#detail-retry").find_parent("form")
    values = {i["name"]: i["value"] for i in form.select("input")}
    assert page.select_one('#detail-assessment [role="alert"]')
    assert not tasks.claim_next()
    monkeypatch.setattr(job_verdict, "budget_reached", lambda: True)
    assert not _page(client.get(url)).select_one("#detail-retry")
    client.post(form["action"], data=values, follow_redirects=False)
    assert not tasks.claim_next()
    monkeypatch.setattr(job_verdict, "budget_reached", lambda: False)
    client.post(form["action"], data=values, follow_redirects=False)
    retry = tasks.claim_next()
    assert retry["kind"] == "verdict" and not job_verdict.wanted(job_id)
    tasks.fail(retry["id"], "synthetic")
    client.post(form["action"], data=values, follow_redirects=False)
    assert not tasks.claim_next()


@pytest.mark.parametrize("kind", ["gap", "prep"])
def test_insight_refusal_names_the_requested_action_and_keeps_retry_available(client, kind, monkeypatch):
    job_id = add_job()
    monkeypatch.setattr(runtime, "manager", None)
    failed = client.post(f"/jobs/{job_id}/inzicht/{kind}", data={"next": f"/jobs/{job_id}0#other"}, follow_redirects=False)
    location = urlsplit(failed.headers["location"])
    assert location.path == f"/jobs/{job_id}" and location.fragment == "inzicht"
    page = _page(client.get(failed.headers["location"]))
    alert = page.select_one(f"#insight-{kind}-title").find_parent(class_="insight").select_one('[role="alert"]')
    assert insights.FAILURES[kind] in alert.text and insights.PROBLEMS["ai"] in alert.text
    assert len(page.select('#inzicht [role="alert"]')) == 1
    assert not page.select_one(f"#detail-insight-{kind}")  # no AI: nothing to press
    assert not tasks.claim_next()
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    button = _page(client.get(failed.headers["location"])).select_one(f"#detail-insight-{kind}")
    monkeypatch.setattr(insights, "_budget_reached", lambda: False)
    for _ in range(2):
        client.post(button.find_parent("form")["action"], follow_redirects=False)
    kinds = []
    while task := tasks.claim_next():  # opening the page with AI on also asks for an assessment
        kinds.append(task["kind"])
    assert kinds.count("insight") == 1


def test_incomplete_contact_edit_is_retained_before_write(client, studio_job):
    link = f"/jobs/{studio_job['id']}/sollicitatie"
    response = client.post(link + "/schrijven", data={"name": "Test Naam"}, follow_redirects=False)
    assert response.status_code == 422
    assert BeautifulSoup(response.text, "html.parser").select_one("#c-name")["value"] == "Test Naam"
    assert not document_contact.for_document()["name"]
