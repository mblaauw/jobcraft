"""Global source controls are separate from an owner's personal selection."""

from test_admin_overview import _admin
from test_auth_events import csrf_of
from test_jobs_page import soup

from app import profile, sources, store, tasks
from app.adapters.common import make_job


def setup_catalogue():
    source = {"id": "test-feed", "kind": "rss", "name": "Proef", "enabled": True}
    store.save_source_config(source)
    store.sync_sources([source])
    return source["id"]


def test_global_switch_uses_sqlite_and_replaying_a_form_cannot_invert_it(
    client, monkeypatch, tmp_path
):
    key = setup_catalogue()
    first, _ = store.upsert_job(make_job(key, "https://example.test/1", "New"))
    second, _ = store.upsert_job(make_job(key, "https://example.test/2", "Saved"))
    store.update_job_status(second, "saved")
    store.set_user_source(key, True)
    admin = _admin()
    monkeypatch.setattr(sources, "DATA_FILE", tmp_path)  # SQLite is authoritative
    html = admin.get("/sources").text
    form = soup(admin.get("/sources")).select_one(f'form[action="/sources/{key}/toggle"]')
    assert form.select_one("input[name=enabled]")["value"] == "0"
    for _ in range(2):
        page = admin.post(f"/sources/{key}/toggle", data={"enabled": "0", "_csrf": csrf_of(html)})
        assert "Voor iedereen aanzetten" in page.text
        assert not next(item for item in sources.load_sources() if item["id"] == key)["enabled"]
        for read in (store.list_jobs, store.list_jobs_for_matching):
            assert [row["id"] for row in read()] == [second]
    admin.post(f"/sources/{key}/toggle", data={"enabled": "1", "_csrf": csrf_of(html)})
    assert {row["id"] for row in store.list_jobs()} == {first, second}


def test_dual_role_owner_has_a_separate_personal_mode(client, monkeypatch):
    key = setup_catalogue()
    admin = _admin()
    monkeypatch.setattr(profile, "profile_exists", lambda: True)
    link = soup(admin.get("/account")).select_one('[aria-labelledby="sources-title"] a')
    page = admin.get(link["href"])
    form = soup(page).select_one(f'form[action="/sources/{key}/preference"]')
    assert form and not soup(page).select('form[action$="/toggle"]')
    button = form.select_one("button")
    assert button.get_text(strip=True) in button["aria-label"]
    result = admin.post(form["action"], data={i["name"]: i["value"] for i in form.select("input")})
    assert (
        soup(result).select_one(f'form[action="{form["action"]}"] button')["aria-pressed"]
        == "false"
    )
    assert next(item for item in sources.load_sources() if item["id"] == key)["enabled"]
    assert store.list_user_sources() == {}


def test_preference_invalidates_route_counts_and_follows_running_free_rank(client):
    key = setup_catalogue()
    store.meta_set("queue_depth_digest", "old")
    client.post(f"/sources/{key}/preference", data={"enabled": "0"})
    assert not store.meta_get("queue_depth_digest")
    task = tasks.claim_next()
    assert task["kind"] == "rerank"
    client.post(f"/sources/{key}/preference", data={"enabled": "1"})
    tasks.finish(task["id"])
    assert tasks.claim_next()["kind"] == "rerank"
