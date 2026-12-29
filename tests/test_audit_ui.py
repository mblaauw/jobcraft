"""Cross-page audit checks. See scripts/browser_regression.cjs for interaction and layout."""

from types import SimpleNamespace
from urllib.parse import urlsplit

from test_jobs_page import add_job, client, soup  # noqa: F401

from app import profile, runtime, store


def test_without_ai_a_person_can_add_shortlist_apply_and_close(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=None))
    profile.write_profile("## Over mij\nPlanner", "offline")
    page = client.get("/jobs?welkom=1").text
    assert "AI is niet ingesteld" in page and "vanzelf aangevuld" not in page
    assert "Alle uitgebreide beoordelingen zijn bij" not in page
    response = client.post("/jobs/toevoegen", data={"title": "Eigen baan", "description": "Plannen en organiseren."},
                           follow_redirects=False)
    assert response.status_code == 303
    link = response.headers["location"]
    job_id = int(urlsplit(link).path.split("/")[-1])
    assert store.get_job(job_id)["status"] == "saved"
    client.post(link + "/status", data={"status": "new"})
    page = soup(client.get(link))
    assert page.select_one("#detail-ignore").text.strip() == "Verberg vacature"
    assert page.select_one("#detail-jump")["href"] == "#detail-text-title"
    assert "AI is niet ingesteld" in page.select_one("#detail-assessment").text
    studio = client.get(link + "/sollicitatie").text
    assert "Zelf je sollicitatie voorbereiden" in studio and "studio-make-plan" not in studio
    client.post(link + "/sollicitatie/plan")
    assert store.get_job(job_id)["status"] == "new"
    client.post(link + "/status", data={"status": "saved"})
    assert store.get_job(job_id)["status"] == "saved"
    for status in ("applied", "interview", "offer", "accepted"):
        client.post(f"/sollicitaties/{job_id}", data={"status": status})
        assert store.get_job(job_id)["status"] == status


def test_list_explains_score_and_keys_before_rows_and_restores_daily_round(client):  # noqa: F811
    job_id = add_job()
    store.meta_set("match_status", "error: partial")
    page = client.get("/jobs?status=new").text
    assert "geslaagde beoordelingen blijven bewaard" in page
    assert page.index("Hoe komt de matchscore") < page.index('class="vacancy-list"')
    assert page.index("Sneller met het toetsenbord") < page.index('class="vacancy-list"')
    assert "resultaat · Nieuw" in page
    for target, expected in (("/#vijf", "/#vijf"), ("/#elders", "/jobs"), ("//elsewhere.invalid", "/jobs")):
        detail = soup(client.get(f"/jobs/{job_id}", params={"return_to": target}))
        assert detail.select_one(".detail-back a")["href"] == expected


def test_disclosure_is_available_before_deciding_what_to_share(client):  # noqa: F811
    page = client.get("/profile?tab=cv").text
    assert "Privénotities blijven erbuiten" in page
    assert page.index("PDF of DOCX") < page.index('id="cv-file"')
    assert page.index("Pas als je akkoord gaat") < page.index('id="cv-file"')
    choices = soup(client.get("/start/keuzes"))
    for group in choices.select("fieldset.choice-group"):
        assert ("Meerdere keuzes mogelijk" in group.legend.text) == bool(group.select_one('input[type="checkbox"]'))
    assert "Ik heb al een vacature" in client.get("/start").text


def test_shortlist_explains_a_missing_requirement_without_making_one_up(client):  # noqa: F811
    from app.scoring import reasons

    job = dict(store.get_job(add_job()))
    assert not reasons.check_next(job, {})
    assert "maandsalaris" in reasons.check_next(job, {"wishes": {"salary_min": 3000}})
    job["match_reason"] = '{"concerns":["Ook avondwerk."]}'
    assert reasons.check_next(job, {}) == "Ook avondwerk."
