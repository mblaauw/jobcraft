"""Regression cases for closing dates, application history and board accessibility."""

from datetime import timedelta

from test_jobs_page import add_job, client, soup  # noqa: F401

from app import applications, store, today
from app.util import now_local


def update(browser, job, status, **changes):
    response = browser.post(
        f"/sollicitaties/{job}", data={"status": status, **changes}, follow_redirects=False
    )
    assert response.status_code == 303


def test_rejection_does_not_erase_a_talk_and_offer_is_not_a_current_interview(client):  # noqa: F811
    jobs = [add_job(f"Functie {n}") for n in range(5)]
    for job in jobs:
        update(client, job, "applied")
    update(client, jobs[0], "interview")
    assert applications.funnel(applications.board())["rate"] == 20
    update(client, jobs[0], "rejected")
    assert applications.funnel(applications.board()) == {"sent": 5, "talks": 1, "rate": 20}
    update(client, jobs[1], "interview")
    update(client, jobs[1], "offer")
    update(client, jobs[2], "interview")
    week = today.week(applications.board())
    assert (week["talks"], week["waiting"], week["sent_week"], week["rate"]) == (1, 2, 5, 60)
    assert "60%" in client.get("/sollicitaties").text


def test_saved_deadlines_come_before_training_even_with_five_interviews(client):  # noqa: F811
    for i in range(5):
        update(client, add_job(f"Gesprek {i}"), "interview")
    update(client, add_job("Voorstel"), "offer")
    for day, title in enumerate(("Sluit nu", "Sluit morgen")):
        deadline = (now_local().date() + timedelta(days=day)).isoformat()
        update(client, add_job(title), "saved", deadline=deadline)
    add_job("Nog te beoordelen")
    page = soup(client.get("/"))
    assert "Sluit nu" in page.select_one(".next-step").get_text()
    assert "vandaag" in page.select_one(".next-step .kicker").get_text().lower()
    assert "Sluit morgen" in page.select_one(".task-list li").get_text()
    assert page.select_one(".task-list").find_next(id="vijf")
    assert "Vacature 1 van 1" in page.get_text()
    assert "Vijf voor vandaag" not in page.get_text()


def test_dated_offers_interviews_and_applied_cards_precede_undated_practice(client):  # noqa: F811
    for i in range(5):
        update(client, add_job(f"Gesprek {i}"), "interview")
    now = now_local().date()
    offer, applied = add_job("Voorstel"), add_job("Navraag")
    update(client, offer, "offer", deadline=now.isoformat())
    update(client, applied, "applied", deadline=(now + timedelta(days=1)).isoformat())
    update(client, add_job("Intake"), "interview", deadline=(now + timedelta(days=10)).isoformat())
    tasks = today.tasks(applications.board())
    assert [task["tag"] for task in tasks[:3]] == [
        "Deadline vandaag", "Deadline morgen", f"Deadline {today.when(10, now + timedelta(days=10))}",
    ]
    assert tasks[0]["urgent"] and tasks[0]["href"] == f"/sollicitaties#sollicitatie-{offer}"
    assert tasks[1]["href"] == f"/sollicitaties#sollicitatie-{applied}"
    assert not tasks[2]["urgent"]
    assert tasks[3]["tag"] == "Gesprek"


def test_board_links_land_on_visible_sections_and_controls_have_spoken_states(client):  # noqa: F811
    job = add_job("Onderzoeker")
    update(client, job, "rejected", note="Navraag doen")
    store.add_document(job, "resume", 1, "test.docx", None, "{}")
    page = soup(client.get("/sollicitaties"))
    links = page.select(".pipeline a")
    assert len(links) == 1
    section = page.select_one(links[0]["href"])
    assert section.name == "section" and section.select_one(".app-row")
    label = section.select_one(".app-edit summary")["aria-label"]
    assert label.startswith("Bijwerken") and "Onderzoeker" in label
    states = section.select_one(".app-marks").get_text(" ", strip=True)
    assert "CV klaar" in states and "Brief ontbreekt" in states


def test_daily_feedback_does_not_claim_to_hide_a_vacancy(client):  # noqa: F811
    add_job("Planner")
    add_job("Adviseur")
    page = soup(client.get("/"))
    button = page.select_one('.pick-actions button[value="nee"]')
    assert button.get_text(strip=True) == "Minder passend"
    action = button.find_parent("form")["action"]
    job = int(action.rsplit("/", 1)[1])
    client.post(action, data={"answer": "nee"})
    row = store.get_job(job)
    assert row["vote"] == -1 and row["status"] == "new"


def test_bookmarks_are_optional_until_the_person_chooses_to_apply(client):  # noqa: F811
    job = add_job("Interessant")
    client.post(f"/jobs/{job}/status", data={"status": "saved"})
    assert not today.tasks(applications.board())
    update(client, job, "planned")
    assert store.get_job(job)["status"] == "saved"
    client.post(f"/jobs/{job}/status", data={"status": "saved"})
    assert "Interessant" in today.tasks(applications.board())[0]["title"]
    update(client, job, "saved")
    assert not today.tasks(applications.board())


def test_terminal_outcomes_leave_no_open_task_or_reminder(client):  # noqa: F811
    store.sync_sources([{"id": "test", "kind": "rss"}])
    deadline = now_local().date().isoformat()
    for stage, outcome in (("offer", "accepted"), ("offer", "declined"), ("applied", "withdrawn")):
        job = add_job(outcome)
        update(client, job, stage)
        update(client, job, outcome, deadline=deadline)
        client.post(f"/jobs/{job}/status", data={"status": "saved"})
        assert store.get_job(job)["status"] == outcome
    store.set_user_source("test", False)
    columns = applications.board()
    assert not today.tasks(columns)
    assert not applications.reminders()
    assert today.week(columns)["waiting"] == today.week(columns)["talks"] == 0
    assert applications.funnel(columns)["sent"] == 3
    page = soup(client.get("/sollicitaties"))
    assert [option["value"] for option in page.select('#fase-rejected [name="status"] [selected]')] == [
        "accepted", "declined", "withdrawn"
    ]
    assert "Aanbod aangenomen" in page.select_one("#fase-rejected").get_text()


def test_preparation_can_be_deferred_or_completed_only_for_its_stage(client):  # noqa: F811
    job = add_job("Actief")
    update(client, job, "interview")
    update(client, job, "interview", reminder="tomorrow")
    columns = applications.board()
    assert not today.tasks(columns)
    assert today.tasks(columns, now_local().date() + timedelta(days=1))
    page = soup(client.get("/sollicitaties"))
    assert page.select_one('[name="reminder"] option')["value"] == "keep"
    update(client, job, "interview", reminder="done")
    assert not today.tasks(applications.board(), now_local().date() + timedelta(days=1))
    update(client, job, "offer", reminder="done")
    assert today.tasks(applications.board())[0]["tag"] == "Aanbod"


def test_finished_follow_up_stays_quiet_even_after_non_status_edits(client, monkeypatch):  # noqa: F811
    job = add_job("Gebeld")
    update(client, job, "applied")
    later = now_local() + timedelta(days=10)
    monkeypatch.setattr(applications, "now_local", lambda: later)
    assert today.tasks(applications.board(), later.date())[0]["tag"] == "Nabellen"
    update(client, job, "applied", reminder="done")
    update(client, job, "applied", note="Gebeld")
    assert not today.tasks(applications.board(), later.date())
    assert "Voorbeeldbericht" not in client.get("/sollicitaties").text


def test_board_reads_milestones_even_without_application_metadata(client):  # noqa: F811
    job = add_job("Oud")
    for status in ("applied", "interview", "rejected"):
        store.update_job_status(job, status)
    assert applications.funnel(applications.board())["talks"] == 1


def test_correcting_an_old_stage_does_not_count_as_a_new_application(client):  # noqa: F811
    job = add_job("Historie")
    update(client, job, "applied")
    with store.connect() as con:
        con.execute(
            "UPDATE job_events SET at=? WHERE job_id=? AND kind='status'",
            ((now_local() - timedelta(days=8)).isoformat(), job),
        )
    update(client, job, "interview")
    update(client, job, "applied")
    assert today.week(applications.board())["sent_week"] == 0


def test_existing_stage_without_details_can_still_be_completed(client):  # noqa: F811
    job = add_job("Bestaand")
    store.update_job_status(job, "interview")
    assert today.tasks(applications.board())
    update(client, job, "interview", reminder="done")
    assert not today.tasks(applications.board())
