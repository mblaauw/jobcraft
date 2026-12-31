"""Private login failures, isolated account controls and single-use account links."""

from __future__ import annotations

import asyncio
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from test_auth_events import _bootstrap_password, _full_app_client, events

from app import auth, main, store, tenancy
from app.auth import invites, rate_limit, resets, security, sessions, users
from tests.auth_helpers import _db, csrf_of, login, user_id


def test_failed_login_keeps_no_readable_username_in_logs_responses_or_rate_keys(env, caplog, monkeypatch):
    attempted = "accidentally-typed-secret"
    answers = [login(env.client, attempted, "bad-password")]
    monkeypatch.setattr(auth.routes, "_rate_limit_wait", lambda _: 10)
    answers.append(login(env.client, attempted, "bad-password"))
    answers.append(env.client.post("/login", data={"username": attempted, "_csrf": "wrong"}))
    assert [r.status_code for r in answers] == [401, 429, 403]
    assert all(attempted not in response.text for response in answers)
    assert attempted not in caplog.text
    assert attempted not in str(events(env)) and attempted not in str(rate_limit._failures)
    # Previously recorded names also stay off the activity page.
    with _db(env) as con:
        con.execute("UPDATE auth_events SET username=?", (attempted,))
        con.commit()
    assert attempted not in str(store.list_auth_events())


def test_admin_can_withdraw_one_open_invite_without_affecting_other_links(client):
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    csrf = csrf_of(admin.get("/users").text)
    response = admin.post("/users/uitnodiging", data={"_csrf": csrf})
    url = BeautifulSoup(response.text, "html.parser").select_one("#invite-value pre").get_text()
    token = url.rsplit("/", 1)[1]
    reference = invites._key(token).split(":")[1]
    untouched = invites.create_invite()
    page = admin.get("/users")
    assert token not in page.text and reference in page.text
    browser = TestClient(main.app)
    form = browser.get(url)
    assert form.headers["referrer-policy"] == "no-referrer"
    withdraw = "/users/uitnodiging/intrekken"
    assert client.post(withdraw, data={"reference": reference}).status_code == 403
    assert admin.post(withdraw, data={"reference": reference}).status_code == 403
    assert invites.invite_open(token)
    data = {"reference": reference, "_csrf": csrf}
    assert admin.post(withdraw, data=data).status_code == 200
    assert admin.post(withdraw, data=data).status_code == 404
    assert not invites.invite_open(token) and invites.invite_open(untouched)
    answer = browser.post(url, data={"_csrf": csrf_of(form.text), "username": "unused", "password": "long-enough"})
    assert answer.status_code == 404 and auth._get_user_by_username("unused") is None


def test_reset_is_account_specific_expires_and_cannot_be_used_as_a_session(env):
    target = user_id(env, "test-user")
    prior = auth._get_user_by_id(target)["password_hash"]
    first = resets.issue_reset(target)
    assert env.password("test-user") is None
    last = resets.issue_reset(target)
    assert resets._owner(first) is None and resets._owner(last) == target
    assert not resets._consume(last, "legacy", "bad-overwrite")
    assert not users._session_count(target) and target not in users._sessions_by_user()
    assert sessions._create_session(target, 60, expected_hash=prior) is None
    assert users._set_password(target, "new-overwrite", prior, "unused") is None
    with _db(env) as con:
        rows = con.execute("SELECT token_hash FROM auth_sessions").fetchall()
        assert all(last not in row["token_hash"] for row in rows)
    env.client.cookies.set(auth.COOKIE_NAME, last)
    assert env.client.get("/account", follow_redirects=False).status_code == 303
    with _db(env) as con:
        con.execute("UPDATE auth_sessions SET expires_at='2000-01-01' WHERE token_hash=?", (resets._key(last),))
        con.commit()
    assert not resets._consume(last, target, "must-never-work")
    assert env.client.get(f"/wachtwoord-herstellen/{last}").status_code == 404
    assert login(env.other_client(), "owner", "test-password").status_code == 303


def test_invitation_and_account_creation_roll_back_together_on_failed_session(client, monkeypatch):
    browser = TestClient(main.app)
    token = invites.create_invite()
    url = f"/uitnodiging/{token}"
    csrf = csrf_of(browser.get(url).text)

    def failed(*args, **kwargs):
        raise RuntimeError("session unavailable")

    monkeypatch.setattr(invites, "_create_session", failed)
    with pytest.raises(RuntimeError, match="session unavailable"):
        browser.post(url, data={"_csrf": csrf, "username": "unused", "password": "long-enough"})
    assert invites.invite_open(token) and auth._get_user_by_username("unused") is None


def test_reset_link_is_consumed_atomically(env):
    target = user_id(env, "test-user")
    token = resets.issue_reset(target)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda value: resets._consume(token, target, value), ["first-secret", "second-secret"]))
    assert sorted(results) == [False, True]


def test_admin_cannot_lock_themselves_out_or_create_a_link_for_an_inactive_user(env):
    admin = env.client
    login(admin, "admin", env.password("admin"))
    data = {"_csrf": csrf_of(admin.get("/users").text), "bevestig": "1"}
    assert admin.post(f"/users/{user_id(env, 'admin')}/reset-password", data=data).status_code == 400
    target = user_id(env, "test-user")
    stale = resets.issue_reset(target)
    assert admin.post(f"/users/{target}/deactivate", data=data).status_code == 200
    assert admin.post(f"/users/{target}/reset-password", data=data).status_code == 400
    assert admin.post(f"/users/{target}/activate", data=data).status_code == 200
    assert resets._owner(stale) is None


def test_member_can_edit_and_clear_contact_details_and_only_delete_their_own_account(client):
    password = _bootstrap_password("test-user")
    member = _full_app_client("test-user", password)
    answer = client.post("/account/contact", data={"email": "other@example.org"})
    assert answer.status_code == 200 and "other@example.org" in answer.text
    page = member.get("/account")
    assert "Privacy en accountgegevens" in page.text and "other@example.org" not in page.text
    data = {"_csrf": csrf_of(page.text), "email": "mistake", "name": "Member Example", "owner": "legacy"}
    bad = member.post("/account/contact", data=data)
    assert bad.status_code == 400 and "Member Example" in bad.text and 'aria-invalid="true"' in bad.text
    assert "mistake" not in member.get("/account").text
    ok = member.post("/account/contact", data={**data, "email": "member@example.org"})
    assert "member@example.org" in ok.text and "other@example.org" not in ok.text
    cleared = member.post("/account/contact", data={"_csrf": data["_csrf"]})
    assert "member@example.org" not in cleared.text
    deleted = member.post(
        "/account/verwijderen",
        data={"_csrf": data["_csrf"], "password": password, "confirm": "VERWIJDER", "user_id": "legacy"},
        follow_redirects=False,
    )
    assert deleted.status_code == 303 and auth._get_user_by_username("test-user") is None
    assert "other@example.org" in client.get("/account").text


def test_job_seeking_administrator_lands_on_today_and_other_admin_keeps_existing_policy(client):
    admin = auth._get_user_by_username("admin")
    password = _bootstrap_password("admin")
    browser = TestClient(main.app)
    assert login(browser, "admin", password).headers["location"] == "/admin"
    assert browser.get("/").url.path == "/admin"
    assert '/account/contact' not in browser.get("/account").text
    store.set_profile("Synthetic profile", owner=admin["id"])
    returning = TestClient(main.app)
    home = login(returning, "admin", password).headers["location"]
    assert home == "/"
    today = returning.get(home, follow_redirects=False)
    assert today.status_code == 200 and "Vandaag" in today.text
    assert '/account/contact' in browser.get("/account").text
    # A job-seeking administrator has separate personal and shared source controls.
    assert browser.get("/", follow_redirects=False).status_code == 200
    account = browser.get("/account").text
    assert 'href="/sources">Beheer de vacaturesites voor iedereen' in account
    assert 'href="/sources?scope=personal">Kies zelf' in account


def test_authentication_and_activity_db_calls_leave_event_loop_but_keep_owner(env, monkeypatch):
    login(env.client, "test-user", env.password("test-user"))
    target = user_id(env, "test-user")
    calls = []

    def watch(module, name):
        original = getattr(module, name)

        def wrapped(*args, **kwargs):
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            calls.append(name)
            if name == "record":
                assert tenancy.user_id() == target
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    watch(security, "_session_for_request")
    watch(security, "_session_row")
    watch(security.activity, "record")
    assert env.client.get("/account").status_code == 200
    assert calls == ["_session_for_request", "_session_row", "record"]


def test_expired_html_save_warns_at_login_and_preserves_return_address(env):
    login(env.client, "owner", "test-password")
    page = env.client.get("/account")
    tag = BeautifulSoup(page.text, "html.parser").select_one("script[data-session-expires]")
    assert tag and "session-expiry.js" in tag["src"]
    env.client.cookies.clear()
    response = env.client.post(
        "/account/password", headers={"accept": "text/html", "referer": "http://testserver/account"}
    )
    assert "niet opgeslagen" in response.text
    assert 'name="next" value="/account"' in response.text


def test_expiry_warns_before_deadline_and_keeps_text_when_submitting_or_polling():
    script = Path(__file__).resolve().parents[1] / "app/static/session-expiry.js"
    harness = """
const assert = require("node:assert/strict");
let time = 0, delay, tick, banner, prevented = false;
Date.now = () => time;
const handlers = {}, expiry = 360000;
const field = { value: "private draft", defaultValue: "", matches: () => false };
global.window = global;
global.setTimeout = (fn, ms) => { tick = fn; delay = ms; };
global.addEventListener = (name, fn) => { handlers[name] = fn; };
global.document = {
  currentScript: {dataset: {sessionExpires: new Date(expiry).toISOString()}},
  addEventListener, body: {append(node) { banner = node; }},
  createElement: () => ({style:{}, setAttribute(){}, replaceChildren(text){ this.message = text.textContent; }}),
  querySelectorAll: () => [field]
};
require(process.argv[1]);
assert.equal(delay, 60000);
time += delay;
tick();
assert.match(banner.message, /binnen vijf minuten/);
const submit = () => handlers.submit({ target: { method: 'post' },
  preventDefault: () => prevented = true, stopImmediatePropagation(){} });
submit();
assert.equal(prevented, false);
if (process.argv[2] === "poll") {
  assert.equal(window.jobcraftSessionExpired(), true);
} else {
  time = expiry;
}
submit();
assert.equal(prevented, true);
assert.match(banner.message, /niet opgeslagen/);
assert.equal(field.value, 'private draft');
"""
    for mode in ("timer", "poll"):
        subprocess.run(["node", "-e", harness, str(script), mode], check=True, timeout=10)


def test_a_password_reset_lifts_the_wait_after_wrong_guesses(env):
    target = user_id(env, "test-user")
    browser = env.other_client()
    token = csrf_of(browser.get("/login").text)
    for _ in range(auth._FAILURE_MAX):
        token = csrf_of(browser.post("/login", data={"username": "test-user", "password": "fout", "_csrf": token}).text)
    assert browser.post("/login", data={"username": "test-user", "password": "fout", "_csrf": token}).status_code == 429
    link = f"/wachtwoord-herstellen/{resets.issue_reset(target)}"
    form = csrf_of(browser.get(link).text)
    done = browser.post(link, data={"_csrf": form, "new_password": "een-nieuw-wachtwoord", "confirm_password": "een-nieuw-wachtwoord"},
                        follow_redirects=False)
    assert done.headers["location"] == "/login?reset=1"
    assert login(browser, "test-user", "een-nieuw-wachtwoord").status_code == 303


def test_a_reset_lifts_the_wait_from_every_address_and_on_the_account_forms(env):
    from app.auth import rate_limit

    target = user_id(env, "test-user")
    tag = rate_limit.failure_tag("test-user")
    for key in (f"203.0.113.7|{tag}", f"198.51.100.9|{tag}", f"account|{target}", f"203.0.113.7|{rate_limit.failure_tag('owner')}"):
        for _ in range(auth._FAILURE_MAX):
            rate_limit._record_failure(key)
    rate_limit.clear_account(target, "test-user")
    waits = {key: rate_limit._rate_limit_wait(key) for key in list(rate_limit._failures)}
    assert list(waits) == [f"203.0.113.7|{rate_limit.failure_tag('owner')}"]  # another account keeps its own wait


def test_wrong_current_passwords_on_account_forms_are_slowed_down_per_account(env):
    login(env.client, "test-user", env.password("test-user"))
    token = csrf_of(env.client.get("/account").text)
    form = {"_csrf": token, "current_password": "fout", "new_password": "een-nieuw-wachtwoord", "confirm_password": "een-nieuw-wachtwoord"}
    assert [env.client.post("/account/password", data=form).status_code for _ in range(auth._FAILURE_MAX)] == [400] * auth._FAILURE_MAX
    assert env.client.post("/account/password", data={**form, "current_password": env.password("test-user")}).status_code == 429
    other = env.other_client()  # the same address, another account: not held up
    assert login(other, "owner", "test-password").status_code == 303
