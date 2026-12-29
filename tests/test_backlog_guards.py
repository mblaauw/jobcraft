"""Cross-layer regressions for the December backlog."""

import subprocess
import sys
import tomllib

from bs4 import BeautifulSoup

from app import application_plan, background_work, config, insights
from tests.factories import add_job


def test_work_strip_distinguishes_recent_failures_from_success(client):
    job_id = add_job()
    insights._set_status("prep", job_id, "error")
    failure, = background_work.overview()["done"]
    assert failure["failed"] and "mislukt" in failure["verb"]
    assert failure["href"] == f"/jobs/{job_id}#inzicht"
    page = BeautifulSoup(client.get("/jobs").text, "html.parser")
    assert page.select(".work-item.is-failed") and not page.select(".work-item.is-done")
    insights._set_status("prep", job_id, "error", updated_at="2000-01-01T00:00:00+00:00")
    assert not background_work.overview()["done"]


def test_duplicate_question_ids_cannot_steal_a_saved_answer(client):
    job_id = add_job()
    questions = [{"id": key, "question": str(i)} for i, key in enumerate(["!", "q1", "q1", "", "q3"])]
    application_plan.save(job_id, {"strategy": {"questions": questions}, "answers": {"q1": "One"}})
    plan = application_plan.load(job_id)
    keys = [item["id"] for item in plan["strategy"]["questions"]]
    assert len(set(keys)) == len(keys) and all(key.isidentifier() for key in keys)
    assert keys[1] == "q1" and keys[4] == "q3"
    assert application_plan.load(job_id) == plan


def test_only_current_assets_get_immutable_cache_headers(client):
    page = BeautifulSoup(client.get("/jobs").text, "html.parser")
    url = page.select_one('link[href*="/static/app.css?v="]')["href"]
    icon = page.select_one('use[href*="/static/icons.svg?v="]')["href"]
    assert "#i-" in icon
    for asset in (url, icon):
        assert "immutable" in client.get(asset).headers["cache-control"]
    for path in ("/static/app.css", "/static/app.css?v=stale"):
        assert client.get(path).headers["cache-control"] == "no-cache"


def test_worker_import_leaves_web_stack_unloaded():
    subprocess.run(
        [sys.executable, "-c", "import app.worker, sys; assert 'fastapi' not in sys.modules"],
        cwd=config.BASE_DIR, check=True, timeout=30,
    )


def test_container_ci_covers_runtime_inputs_and_declared_numpy():
    workflow = (config.BASE_DIR / ".github/workflows/container.yml").read_text()
    assert "branches: [main]" in workflow
    for pattern in ("app/**", "seeds/**", "prompts/**", ".opencode/skills/**", "pyproject.toml", "uv.lock"):
        assert f"- {pattern}" in workflow
    package = tomllib.loads((config.BASE_DIR / "pyproject.toml").read_text())
    assert any(dep.startswith("numpy") for dep in package["project"]["dependencies"])


def test_retry_profile_proposal_keeps_mode_and_hides_provider_details(client):
    from app import store, workflows

    store.meta_set("consolidation_full", "1")
    for status in ("interrupted", "error: PRIVATE_RESPONSE", f"error: {workflows.AI_LIMIT}"):
        store.meta_set("bootstrap_status", status)
        page = BeautifulSoup(client.get("/profile").text, "html.parser")
        retry = page.select_one('[role=alert] form[action="/profile/consolidate"]')
        assert retry.select_one('input[name=full][value="1"]')
        assert "PRIVATE_RESPONSE" not in page.text
        assert (workflows.AI_LIMIT in page.text) == (workflows.AI_LIMIT in status)


def test_unavailable_ai_keeps_503_for_browser_and_json(client, monkeypatch):
    from app import profile, runtime, tasks

    monkeypatch.setattr(runtime, "manager", None)
    monkeypatch.setattr(profile, "needs_start", lambda: False)
    job_id = add_job()
    for path in ("/jobs/match", f"/jobs/{job_id}/documents", "/profile/consolidate"):
        for accept in ("application/json", "text/html"):
            response = client.post(path, headers={"Accept": accept}, data={"kind": "resume"})
            assert response.status_code == 503
            assert response.headers["content-type"].startswith(accept)
            assert "AI-hulp" in response.text
    assert not tasks.open_count()


def test_expired_results_offer_a_link_that_shows_them(client):
    from app import store

    job_id = add_job()
    with store.connect() as con:
        con.execute("UPDATE jobs SET last_seen='2000-01-01' WHERE id=?", (job_id,))
        con.execute("INSERT INTO sources(id,name,last_status,last_scan_at) VALUES('fixture','Test','ok','2001-01-01')")
    page = BeautifulSoup(client.get("/jobs").text, "html.parser")
    empty = page.select_one(".vacancy-list .empty-state")
    assert "reisbereik" not in empty.text
    assert "verlopen" in empty.text
    assert f'id="job-{job_id}"' in client.get(empty.a["href"]).text


def test_zero_results_can_relax_saved_limits_without_changing_preferences(client):
    from app import profile

    job_id = add_job()
    before = profile.write_preferences({"hard_filters": {"hours_min": 32, "hours_max": 40}})
    for path in ("/jobs", "/jobs?status=new"):
        page = BeautifulSoup(client.get(path).text, "html.parser")
        empty = page.select_one(".vacancy-list .empty-state")
        assert "uren en salaris" in empty.text
        target = empty.select_one('a[href*="ruimer=1"]')["href"]
        assert f'id="job-{job_id}"' in client.get(target).text
    assert profile.read_preferences() == before
