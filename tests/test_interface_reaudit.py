"""Public inputs control reuse of paid results. Rendering a stale one must never start work."""

import json

import pytest

from app import insights, profile, runtime, store
from tests.test_jobs_page import add_job, client, soup  # noqa: F401
from tests.test_phases_3_5 import GAP, FakeManager, _run_insights


@pytest.mark.parametrize(
    ("kind", "reply", "shown"),
    [
        ("gap", GAP, "Noem je cursus"),
        ("prep", json.dumps({"questions": [{"question": "Wat plan je?"}]}), "Wat plan je?"),
    ],
)
def test_public_profile_edit_expires_paid_results_without_new_spend(client, monkeypatch, kind, reply, shown):  # noqa: F811
    manager = FakeManager(reply)
    monkeypatch.setattr(runtime, "manager", manager)
    profile.merge_sections({"Over mij": "Planner", "Privé": "Geheim", "Open vragen": "Navragen"})
    job_id = add_job()
    detail = f"/jobs/{job_id}"
    request = f"{detail}/inzicht/{kind}"
    client.post(request)
    waiting = soup(client.get(detail))
    assert waiting.select_one('#inzicht [data-auto-refresh]')
    assert waiting.select_one('[data-job-detail]')["data-document-state"] != "running"
    _run_insights()

    profile.merge_sections({"Privé": "Ander geheim", "Open vragen": "Meer vragen"})
    assert shown in soup(client.get(detail)).select_one("#inzicht").get_text()
    client.post(request)
    _run_insights()
    assert len(manager.calls) == 1

    profile.merge_sections({"Over mij": "Adviseur"})
    for _ in range(2):
        section = soup(client.get(detail)).select_one("#inzicht")
        assert shown not in section.get_text()
        assert "mogelijk verouderd" in section.get_text()
        assert section.select_one(f'form[action="{request}"]')
        assert not section.select_one("[data-auto-refresh]")
    _run_insights()
    assert len(manager.calls) == 1

    client.post(request)
    _run_insights()
    assert len(manager.calls) == 2
    assert "Adviseur" in manager.calls[-1][0]
    assert shown in soup(client.get(detail)).select_one("#inzicht").get_text()


def test_input_fingerprint_uses_the_profile_sent_even_if_changed_while_waiting(client, monkeypatch):  # noqa: F811
    class EditingManager(FakeManager):
        def generate(self, prompt, *, agent):
            profile.merge_sections({"Over mij": "Adviseur"})
            return super().generate(prompt, agent=agent)

    monkeypatch.setattr(runtime, "manager", EditingManager(GAP))
    profile.merge_sections({"Over mij": "Planner"})
    job = store.get_job(add_job())
    result = insights.generate("gap", job)
    assert result and insights.load("gap", job) is None
    profile.merge_sections({"Over mij": "Planner"})
    assert insights.load("gap", job) == result
    legacy = {key: value for key, value in result.items() if key != "input_hash"}
    store.meta_set(f"insight:gap:{job['id']}", json.dumps(legacy))
    assert insights.load("gap", job) is None


def test_assessment_and_fragment_identify_the_same_job(client):  # noqa: F811
    job_id = add_job()
    for path in (f"/jobs/{job_id}", f"/jobs/{job_id}/oordeel"):
        assert soup(client.get(path)).select_one("#detail-assessment")["data-assessment-job"] == str(job_id)
