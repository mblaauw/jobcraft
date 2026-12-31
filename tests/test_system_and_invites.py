"""Operator views, source health, invitation links and document rewrites."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import auth, config, document_edits, profile, runtime, sources, store, tasks, tenancy
from app.auth import invites
from app.main import app
from tests.test_jobs_page import add_job, soup
from tests.test_sources_and_applications import _letter


def _anonymous_form(path):
    browser = TestClient(app, base_url="https://testserver")
    page = browser.get(path)
    if page.status_code != 200:
        return browser, page, ""
    return browser, page, soup(page).select_one(f'input[name="{auth.CSRF_FIELD}"]')["value"]


def _submit(browser, path, csrf, **fields):
    return browser.post(
        path, data={auth.CSRF_FIELD: csrf, **fields}, follow_redirects=False
    )


# ---------------------------------------------------------------- invitations


def test_invitation_creates_one_normal_account_once(client):
    token = invites.create_invite()
    path = f"/uitnodiging/{token}"
    browser, page, csrf = _anonymous_form(path)
    assert page.status_code == 200
    response = _submit(browser, path, csrf, username="nieuwe.gebruiker", password="lang-genoeg-wachtwoord")
    assert response.status_code == 303
    assert response.headers["location"] == "/"  # logged in: no second time typing the new password
    assert browser.get("/account", follow_redirects=False).status_code == 200
    with store.connect() as con:
        row = con.execute("SELECT role FROM users WHERE username='nieuwe.gebruiker'").fetchone()
    assert row["role"] == auth.ROLE_USER
    _again, page, _none = _anonymous_form(path)
    assert page.status_code == 404
    assert "verlopen of al gebruikt" in page.text
    other, _login, other_csrf = _anonymous_form("/login")
    assert _submit(other, path, other_csrf, username="tweede.poging", password="lang-genoeg-wachtwoord").status_code == 404


def test_a_rejected_form_does_not_use_up_the_invitation(client):
    token = invites.create_invite()
    path = f"/uitnodiging/{token}"
    browser, _page, csrf = _anonymous_form(path)
    assert _submit(browser, path, csrf, username="ok.naam", password="kort").status_code == 400
    assert invites.invite_open(token)


def test_invitation_needs_the_session_token(client):
    token = invites.create_invite()
    browser, _page, _csrf = _anonymous_form(f"/uitnodiging/{token}")
    response = _submit(browser, f"/uitnodiging/{token}", "fout", username="ok.naam", password="lang-genoeg-wachtwoord")
    assert response.status_code == 403
    assert invites.invite_open(token)


def test_expired_and_unknown_invitations_are_refused(client):
    token = invites.create_invite()
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with store.connect() as con:
        con.execute(
            "UPDATE meta SET value=? WHERE key=?", (json.dumps({"expires": past}), invites._key(token))
        )
    assert not invites.invite_open(token)
    assert not invites.consume_invite(token)
    assert not invites.invite_open("bestaat-niet")


def test_only_a_hash_of_the_invitation_is_stored(client):
    token = invites.create_invite()
    with store.connect() as con:
        rows = con.execute("SELECT key, value FROM meta WHERE key LIKE 'invite:%'").fetchall()
    assert rows and all(token not in row["key"] + row["value"] for row in rows)


# ---------------------------------------------------------------- source health


def _round(items, status="ok"):
    return {"finished_at": "2026-11-02", "sources": {"a": {"status": status, "items": items}}}


def test_a_sudden_drop_is_flagged_and_failures_do_not_change_normal(client):
    for _ in range(3):
        sources._record_health(_round(100))
    health = json.loads(store.meta_get("source_health"))["a"]
    assert health["dropped"] is False
    sources._record_health(_round(0, "error"))
    assert json.loads(store.meta_get("source_health"))["a"]["history"] == [100, 100, 100]
    sources._record_health(_round(10))
    health = json.loads(store.meta_get("source_health"))["a"]
    assert health["dropped"] is True
    assert health["history"] == [100, 100, 100, 10]


def test_history_stays_bounded(client):
    for _ in range(sources.HEALTH_ROUNDS + 5):
        sources._record_health(_round(5))
    assert len(json.loads(store.meta_get("source_health"))["a"]["history"]) == sources.HEALTH_ROUNDS


def test_full_text_share_is_per_source(client):
    for url, text in (("https://a.test/1", "x" * 600), ("https://a.test/2", "kort")):
        store.upsert_job(
            {"source_id": "s", "url": url, "title": "T", "description": text, "content_hash": url}
        )
    assert store.full_text_share_by_source()["s"] == 50


def test_job_seekers_do_not_see_source_failures(client):
    store.sync_sources([{"id": "kapot", "name": "Kapot", "kind": "rss", "enabled": True}])
    store.update_source_status("kapot", "error")
    text = client.get("/sources").text
    assert "Kapot" in text
    assert "mislukt" not in text


# ---------------------------------------------------------------- system view


def test_usage_overview_covers_all_accounts_without_naming_them(client):
    store.record_usage("s", "match", 10, 5, 0.5)
    with store.connect() as con:
        con.execute("UPDATE usage_log SET owner='ander'")
    store.record_usage("s", "match", 1, 1, 0.25)
    overview = store.usage_overview()
    assert overview["kinds"] == [{"kind": "match", "calls": 2, "tokens": 17, "cost": 0.75, "unpriced": 0, "held": 0}]
    assert overview["days"][0]["calls"] == 2
    assert "owner" not in overview["days"][0]


def test_failure_overview_has_no_error_text_or_owner(client):
    task = tasks.enqueue("digest", owner=None, dedupe_key="x")
    tasks.claim_next()
    tasks.fail(task, "geheime tekst van iemand")
    rows = tasks.failures_overview()
    assert rows[0]["kind"] == "digest" and rows[0]["n"] == 1
    assert "geheime" not in json.dumps(rows)
    assert set(rows[0]) == {"kind", "n", "last"}


# ---------------------------------------------------------------- documents


def _prepare(monkeypatch):
    from app import docs

    monkeypatch.setattr(docs, "convert_pdf", lambda path: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(docs, "ensure_templates", lambda: None)
    monkeypatch.setattr(docs, "cv_identity", lambda: {"name": ["Test"], "contact": []})


def _fake_manager(monkeypatch, answer, prompts):
    def generate(prompt, **_):
        prompts.append(prompt)
        return answer, {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.01}

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object(), generate=generate))


def test_rewrite_makes_a_new_version_from_the_document_only(client, monkeypatch):
    _prepare(monkeypatch)
    job_id = add_job()
    _letter(job_id)
    document = store.list_documents(job_id)[0]
    prompts = []
    _fake_manager(monkeypatch, json.dumps({"paragraphs": ["Korte tekst."]}), prompts)
    response = client.post(
        f"/jobs/{job_id}/documents/{document['id']}/herschrijven",
        data={"style": "korter"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not prompts and "rewrite=" in response.headers["location"]
    duplicate = client.post(f"/jobs/{job_id}/documents/{document['id']}/herschrijven",
                            data={"style": "korter"}, follow_redirects=False)
    assert duplicate.headers["location"] == response.headers["location"]
    assert tasks.run_one(resolve_owner=lambda uid: {"id": uid})
    assert len(prompts) == 1
    assert sorted(item["version"] for item in store.list_documents(job_id)) == [1, 2]
    assert "Eerste alinea." in prompts[0]
    newest = next(item for item in store.list_documents(job_id) if item["version"] == 2)
    page = client.get(f"/jobs/{job_id}/documents/{newest['id']}/verschil")
    html = soup(page)
    assert "Korte tekst." in html.select_one(".diff .add").get_text()
    assert "Eerste alinea." in html.select_one(".diff .del").get_text()


def test_a_bad_rewrite_keeps_the_document_and_explains(client, monkeypatch):
    _prepare(monkeypatch)
    job_id = add_job()
    _letter(job_id)
    document = store.list_documents(job_id)[0]
    _fake_manager(monkeypatch, "geen json", [])
    response = client.post(
        f"/jobs/{job_id}/documents/{document['id']}/herschrijven",
        data={"style": "formeler"},
        follow_redirects=False,
    )
    assert "rewrite=" in response.headers["location"]
    assert tasks.run_one(resolve_owner=lambda uid: {"id": uid})
    assert "Herschrijven is niet gelukt" in client.get(response.headers["location"]).text
    assert len(store.list_documents(job_id)) == 1


def test_rewrite_without_ai_changes_nothing(client, monkeypatch):
    _prepare(monkeypatch)
    job_id = add_job()
    _letter(job_id)
    document = store.list_documents(job_id)[0]
    monkeypatch.setattr(runtime, "manager", None)
    response = client.post(
        f"/jobs/{job_id}/documents/{document['id']}/herschrijven",
        data={"style": "korter"},
        follow_redirects=False,
    )
    assert "rewrite=" in response.headers["location"]
    assert tasks.run_one(resolve_owner=lambda uid: {"id": uid})
    assert "Herschrijven is niet gelukt" in client.get(response.headers["location"]).text
    assert len(store.list_documents(job_id)) == 1


def test_first_version_has_nothing_to_compare(client, monkeypatch):
    _prepare(monkeypatch)
    job_id = add_job()
    _letter(job_id)
    document = store.list_documents(job_id)[0]
    assert client.get(f"/jobs/{job_id}/documents/{document['id']}/verschil").status_code == 404


def test_static_files_revalidate_and_fonts_stay_cached(client):
    assert client.get("/static/app.css").headers["cache-control"] == "no-cache"
    assert "max-age" in client.get(
        "/static/fonts/schibsted-grotesk-latin-wght-normal.woff2"
    ).headers["cache-control"]


def test_invitation_link_follows_the_proxy(client):
    request = SimpleNamespace(
        headers={"x-forwarded-proto": "https", "x-forwarded-prefix": "/jobcraft"},
        url=SimpleNamespace(scheme="http", netloc="example.test"),
    )
    assert invites._public_base(request) == "https://example.test/jobcraft"
    request.headers = {"x-forwarded-proto": "ftp", "x-forwarded-prefix": "//evil\\"}
    assert invites._public_base(request) == "http://example.test"


def test_a_name_taken_at_the_last_moment_keeps_the_invitation(client, monkeypatch):
    token = invites.create_invite()
    path = f"/uitnodiging/{token}"
    browser, _page, csrf = _anonymous_form(path)

    def taken(*_):
        raise sqlite3.IntegrityError

    monkeypatch.setattr(invites, "_insert_user", taken)
    response = _submit(browser, path, csrf, username="ok.naam", password="lang-genoeg-wachtwoord")
    assert response.status_code == 400
    assert invites.invite_open(token)


def test_only_versions_with_earlier_saved_text_are_comparable():
    def row(id_, kind, version, content):
        return {"id": id_, "kind": kind, "version": version, "meta_json": json.dumps({"content": content} if content else {})}

    documents = [row(1, "motivatie", 1, None), row(2, "motivatie", 2, {"a": 1}), row(3, "motivatie", 3, {"a": 2}), row(4, "resume", 2, {"a": 1})]
    assert document_edits.comparable_ids(documents) == {3}


# ---------------------------------------------------------------- end-to-end findings


def test_answers_for_matching_stay_out_of_documents(client):
    profile.write_profile("## Over mij\nBeleidsadviseur.\n\n## Uit het gesprek\nWil minder vergaderen.", note="test")
    assert "minder vergaderen" in profile.read_public_excerpt()
    assert "minder vergaderen" not in profile.read_document_excerpt()
    assert "Beleidsadviseur" in profile.read_document_excerpt()


def test_prompts_do_not_contain_the_account_name(client, monkeypatch):
    from app import document_pipeline, matching

    monkeypatch.setattr(tenancy, "display_name", lambda: "Unieke Naam")
    profile.write_profile("# Profiel Unieke Naam\n\n## Over mij\nUnieke Naam is beleidsadviseur.\n", note="test")
    job = {"id": 1, "title": "T", "company": "C", "description": "D", "location": "", "lat": None, "lon": None}
    assert "beleidsadviseur" in document_pipeline._write_prompt("resume", job, {})
    assert "Unieke Naam" not in document_pipeline._write_prompt("resume", job, {})
    assert "Unieke Naam" not in document_pipeline._write_prompt("motivatie", job, {})
    source = (config.BASE_DIR / "app" / "matching.py").read_text()
    assert matching and "display_name" not in source
    assert "display_name" not in (config.BASE_DIR / "app" / "llm.py").read_text()


def test_token_limit_stops_ai_when_no_prices_are_reported(client, monkeypatch):
    from app import workflows

    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "100")
    assert not workflows._budget_reached()
    store.record_usage("s", "matching", 90, 20, 0.0)
    assert store.daily_usage_tokens() == 110
    assert workflows._budget_reached()
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "0")
    assert not workflows._budget_reached()


def test_an_invalid_address_gives_a_friendly_page(client):
    response = client.get("/jobs?per_page=abc", headers={"accept": "text/html"})
    assert response.status_code == 400
    assert "klopt niet helemaal" in response.text
    assert "int_parsing" not in response.text


def test_plain_http_behind_the_proxy_goes_to_https(client, monkeypatch):
    monkeypatch.setenv("APP_COOKIE_SECURE", "1")
    response = client.get(
        "/login?next=%2Fjobs",
        headers={"x-forwarded-proto": "http", "x-forwarded-prefix": "/pad", "host": "example.test"},
        follow_redirects=False,
    )
    assert response.status_code == 308
    assert response.headers["location"] == "https://example.test/pad/login?next=%2Fjobs"
    safe = client.get("/healthz", headers={"x-forwarded-proto": "https"}, follow_redirects=False)
    assert safe.status_code == 200 and "max-age" in safe.headers["strict-transport-security"]


def test_without_secure_cookies_http_keeps_working(client, monkeypatch):
    monkeypatch.setenv("APP_COOKIE_SECURE", "0")
    assert client.get("/healthz", headers={"x-forwarded-proto": "http"}).status_code == 200
