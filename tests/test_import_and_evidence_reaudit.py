"""Private vacancies, not-yet-seen listings and what counts as evidence."""

import pytest
from bs4 import BeautifulSoup
from test_jobs_page import client  # noqa: F401

from app import (
    account_data,
    application_plan,
    auth,
    config,
    digest,
    document_pipeline,
    job_import,
    store,
    tenancy,
    vacancy_reader,
)
from tests.factories import add_job


def test_reimport_keeps_the_application_and_original_fragment_link(client):  # noqa: F811
    fields = {"title": "Planner", "company": "Atlas", "description": "Plannen maken"}
    url = "https://example.test/portal/#/jobs/1"
    first = job_import.add(fields, url)
    store.update_job_status(first, "interview")
    second = job_import.add({**fields, "title": "Ingenieur"}, url[:-1] + "2")
    assert second != first and store.get_job(second)["status"] == "saved"
    assert job_import.add(fields, url) == first
    assert store.get_job(first)["status"] == "interview"
    assert store.get_job(first)["title"] == "Planner"
    page = BeautifulSoup(client.get(f"/jobs/{first}").text, "html.parser")
    assert page.select_one("#detail-original")["href"] == url
    third = job_import.add(fields, "https://example.test/other")
    page = BeautifulSoup(client.get(f"/jobs/{third}").text, "html.parser")
    assert any(a.get("href") == url for a in page.find_all("a"))
    assert page.select_one("#detail-original")["href"] == "https://example.test/other"


def test_readings_belong_to_input_employer_and_private_owner(client, monkeypatch):  # noqa: F811
    member = auth._get_user_by_username("test-user")["id"]
    fields = {"title": "Planner", "description": "Dezelfde vacaturetekst.", "company": "Atlas"}
    reading = {"summary": "Atlas", "sections": [{"kind": "role"}]}
    monkeypatch.setattr(application_plan, "call_json", lambda *args, **kwargs: reading)
    with tenancy.scope({"id": member}):
        job = dict(store.get_job(job_import.add(fields)))
        path = vacancy_reader._cache(job)
        assert not vacancy_reader.load(job)
        vacancy_reader.read_now(None, job)
        assert vacancy_reader.usable(job) == reading
        assert path.is_relative_to(config.workspace_dir()) and path.exists()
        assert not vacancy_reader.load({**job, "company": "Zephyr"})
    other = dict(store.get_job(job_import.add(fields)))
    assert other["content_hash"] == job["content_hash"]
    assert not vacancy_reader.load(other)
    with pytest.raises(ValueError):
        vacancy_reader.read_now(None, job)
    public = {**other, "source_id": "public"}
    assert not vacancy_reader.load(public)
    vacancy_reader.read_now(None, public)
    assert not vacancy_reader.load({**public, "company": "Delta"})
    with tenancy.scope({"id": member}):
        account_data.delete_account()
    assert not path.exists()
    assert vacancy_reader.usable(public) == reading


@pytest.mark.parametrize("remembered", [True, False])
def test_an_ai_question_cannot_supply_a_number_or_employer(remembered):
    question = "Was je bij Zephyron verantwoordelijk voor 25 mensen?"
    plan = {"strategy": {"questions": [{"id": "q1", "question": question}]}, "answers": {}}
    if remembered:
        application_plan.add_story(question, "Nee")
    else:
        plan["answers"]["q1"] = "Nee"
    source = application_plan.person_source(plan)
    assert "Nee" in source and "25" not in source and "Zephyron" not in source
    assert "Zephyron" not in application_plan.writing_brief(plan)
    claim = "Ik gaf bij Zephyron leiding aan 25 mensen."
    for kind, content in (("resume", {"profile": claim}), ("motivatie", {"paragraphs": [claim]})):
        warnings = document_pipeline._hard_problems(kind, content, source)
        assert any("25" in w for w in warnings)
        assert any("Zephyron" in w for w in warnings)


def test_digest_filters_before_limiting_even_with_fifty_older_top_jobs():
    scores = {add_job(i): 95 for i in range(50)}
    fresh = add_job(51)
    store.set_rank_scores({**scores, fresh: 12})
    with store.connect() as con:
        con.execute("UPDATE jobs SET first_seen='2000-01-01' WHERE id<>?", (fresh,))
    store.meta_set("digest_last_sent", "2001-01-01")
    assert [row["id"] for row in digest.top_jobs()] == [fresh]


def test_private_imports_cannot_reappear_in_another_accounts_source_counts_or_ingestion():
    public = add_job()
    with tenancy.scope({"id": "member"}):
        private = job_import.add({"title": "Eigen baan", "description": "Privétekst"})
        original = dict(store.get_job(private))
        assert store.count_jobs()["total"] == 2
    assert store.count_jobs()["total"] == store.count_jobs()["new"] == 1
    assert store.count_jobs_by_source() == {"fixture": 1}
    assert set(store.full_text_share_by_source()) == {"fixture"}
    with pytest.raises(ValueError):
        store.upsert_job({**original, "source_id": "fixture", "title": "Shared"})
    with pytest.raises(ValueError):
        store.upsert_job({**store.get_job(public), "source_id": store.import_source()})
    assert store.get_job(private) is None
    with tenancy.scope({"id": "member"}):
        assert store.get_job(private)["title"] == "Eigen baan"


def test_pasted_vacancies_with_boilerplate_keep_separate_application_history():
    fields = {"title": "Planner", "company": "Atlas", "description": "Zelfde algemene tekst"}
    first = job_import.add(fields)
    store.update_job_status(first, "applied")
    other = {**fields, "company": "Omega"}
    second = job_import.add(other)
    assert job_import.add(other) == second != first
    assert job_import.add(fields) == first
    assert store.get_job(first)["status"] == "applied"
    assert store.get_job(first)["company"] == "Atlas"
    assert store.get_job(second)["company"] == "Omega"


def test_private_match_prompt_omits_link_and_source_identity_while_detail_preserves_it():
    from app import matching

    url = "https://example.test/jobs/#/123?ref=PRIVATE"
    with tenancy.scope({"id": "owner-synthetic"}):
        job = store.get_job(job_import.add({"title": "Baan", "description": "Openbare tekst"}, url))
        prompt = matching.verdict_prompt(job, {}, "Voorbeeld")
        assert "Openbare tekst" in prompt
        assert "PRIVATE" not in prompt and "example.test" not in prompt
        assert "owner-synthetic" not in prompt and "jobcraft-" not in prompt
        assert job["url"].startswith(url)


def test_same_reading_queues_once_per_owner_employer_and_cache_namespace(monkeypatch):
    from types import SimpleNamespace

    from app import runtime, tasks

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    monkeypatch.setattr(vacancy_reader, "_room_left", lambda: True)
    job = dict(store.get_job(add_job(description="openbare tekst " * 40)), content_hash="abc123")
    for item in (job, {**job, "id": 2}, {**job, "company": "Atlas"}, {**job, "source_id": store.import_source()}):
        assert vacancy_reader.request(item)
    assert len(tasks.list_for_owner(tenancy.user_id())) == 3
