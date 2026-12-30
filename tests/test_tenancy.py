"""Cross-account isolation and legacy preservation using synthetic data only."""

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from bs4 import BeautifulSoup
from docx import Document
from fastapi.testclient import TestClient

from app import (
    account_data,
    auth,
    config,
    docs,
    feedback,
    geo,
    main,
    matching,
    profile,
    ranking,
    standards,
    store,
    systemone,
    tenancy,
)

A = {"id": "owner-a", "username": "a", "display_name": "Account A", "role": "user"}
B = {"id": "owner-b", "username": "b", "display_name": "Account B", "role": "user"}


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    for name, value in {
        "DATA_DIR": tmp_path,
        "DB_PATH": tmp_path / "app.db",
        "PROFILE_DIR": tmp_path / "profile",
        "JOBS_DIR": tmp_path / "jobs",
        "RUNTIME_DIR": tmp_path / "runtime",
        "SEED_DIR": tmp_path / "seed",
    }.items():
        monkeypatch.setattr(config, name, value)
    for module, names, section in [
        (
            profile,
            [
                "PROFILE_FILE",
                "PREFERENCES_FILE",
                "ANSWER_LOG_FILE",
                "INTERVIEW_PLAN_FILE",
                "HISTORY_DIR",
                "DRAFTS_DIR",
            ],
            "profile",
        ),
        (feedback, ["FEEDBACK_FILE"], "profile"),
        (docs, ["CV_TEMPLATE", "IDENTITY_FILE"], "templates"),
    ]:
        for name in names:
            monkeypatch.setattr(module, name, tmp_path / section / getattr(module, name).name)
    monkeypatch.setattr(config, "APP_USER", "owner")
    monkeypatch.setattr(config, "APP_PASSWORD", "local-fixture-password")
    store.init_db()
    auth.init_auth()
    return tmp_path


def job():
    return store.upsert_job(
        {
            "url": "https://example.test/public",
            "title": "Public job",
            "description": "A public description",
            "company": "Public employer",
            "content_hash": "public",
        }
    )[0]


def test_catalog_shared_but_votes_matches_status_and_documents_are_private(isolated):
    jid = job()
    with tenancy.scope(A):
        store.set_job_vote(jid, 1)
        store.update_job_status(jid, "saved")
        store.update_job_match(jid, 88, "A_ONLY_REASON", "digest-a")
        store.update_job_signals(jid, 77, '{"fit":90}', "signals-a", 0.9)
        doc_id = store.add_document(jid, "resume", 1, "a.docx", "a.pdf", "{}")
        assert store.get_job(jid)["vote"] == 1
    with tenancy.scope(B):
        row = store.get_job(jid)
        assert row["description"] == "A public description"
        assert row["vote"] == 0 and row["status"] == "new"
        assert row["match_score"] is None and row["typed_signals"] is None
        assert store.get_document(doc_id) is None
        assert store.list_documents(jid) == []
        assert store.list_votes() == {"up": [], "down": []}
        assert store.count_documents() == 0
        store.add_document(jid, "resume", 1, "b.docx", "b.pdf", "{}")
    with tenancy.scope(A):
        assert store.get_job(jid)["match_reason"] == "A_ONLY_REASON"
        assert len(store.list_documents(jid)) == 1


def test_signal_cache_tracks_own_preferences_but_not_votes(isolated):
    jid = job()
    with tenancy.scope(A):
        row = store.get_job(jid)
        original = systemone.signals_key(row, "Own public profile")
        store.set_job_vote(jid, 1)
        assert systemone.signals_key(row, "Own public profile") == original
        profile.write_preferences({"hard_filters": {"no_phone_main": True}})
        assert systemone.signals_key(row, "Own public profile") != original
    with tenancy.scope(B):
        assert systemone.signals_key(row, "Own public profile") == original


def test_sessions_messages_usage_versions_and_meta_private(isolated):
    with tenancy.scope(A):
        # Legacy chat is retired. Real exports must still preserve and isolate its history.
        with store.connect() as con:
            con.execute(
                "INSERT INTO sessions(id,title,created_at,updated_at,owner) VALUES ('session-a','A private title','1','1',?)",
                (A["id"],),
            )
            con.execute(
                "INSERT INTO messages(session_id,role,text,created_at,owner) VALUES ('session-a','user','A_SECRET','1',?)",
                (A["id"],),
            )
        store.set_interview_state({"topic": "one"})
        store.record_usage("session-a", "interview", 10, 5, 1)
        store.add_profile_version("a-history.md", "private")
        store.meta_set("consolidation_draft", "a-draft.json")
    with tenancy.scope(B):
        with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
            for table in ("sessions", "messages", "interview_state"):
                assert not json.loads(archive.read(f"gegevens/{table}.json"))
        assert store.usage_total()["calls"] == 0
        assert store.list_profile_versions() == []
        assert store.meta_get("consolidation_draft") is None
    store.init_db()
    with tenancy.scope(A):
        assert store.get_interview_state() == {"topic": "one"}
        with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
            assert json.loads(archive.read("gegevens/sessions.json"))[0]["title"] == "A private title"
            assert json.loads(archive.read("gegevens/messages.json"))[0]["text"] == "A_SECRET"


def test_private_files_and_geo_cache_never_reuse_another_owner(isolated):
    with tenancy.scope(A):
        profile.write_profile("## Werk\nA_ONLY_PROFILE", "fixture")
        profile.write_preferences({"home": {"label": "A home", "lat": 1, "lon": 2}})
        profile.append_answer("Question", "A_ONLY_ANSWER")
        assert geo.home()["label"] == "A home"
    with tenancy.scope(B):
        assert profile.read_profile() == ""
        assert profile.read_answer_log() == ""
        assert not profile.seed_available()
        assert "A_ONLY" not in str(profile.read_preferences())
        assert geo.home()["label"] == "Nog niet ingesteld"
        assert geo.assess("Amsterdam")["in_range"] is None
        profile.write_preferences({})
        prefs = profile.read_preferences()
        assert prefs["home"]["lat"] == 0
        assert not prefs["hard_filters"]["no_phone_main"]
        block = standards.standards_block(("cv-brief-standaarden",))
        assert "24-32" not in block
        assert "A_ONLY" not in profile.build_consolidation_prompt()


def test_background_workers_capture_owner_without_cross_account_leak(isolated):
    previous = tenancy.current()
    with tenancy.scope(A):
        worker_a = tenancy.capture(lambda: (tenancy.user_id(), store.meta_set("fixture", "A")))
    with tenancy.scope(B):
        worker_b = tenancy.capture(lambda: (tenancy.user_id(), store.meta_set("fixture", "B")))
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda f: f(), [worker_a, worker_b]))
    assert [r[0] for r in results] == ["owner-a", "owner-b"]
    with tenancy.scope(A):
        assert store.meta_get("fixture") == "A"
    with tenancy.scope(B):
        assert store.meta_get("fixture") == "B"
    assert tenancy.current() is previous


def test_migration_is_idempotent_and_keeps_legacy_state(isolated):
    jid = job()
    store.set_job_vote(jid, -1)
    store.update_job_match(jid, 42, "LEGACY_REASON", "original_digest")
    store.meta_set("profile_bootstrapped_at", "partially_bootstrapped")
    profile.write_profile("## Werk\nORIGINAL_LEGACY_PROFILE", "fixture")
    before = profile.PROFILE_FILE.read_bytes()
    store.init_db()
    store.init_db()
    assert profile.PROFILE_FILE.read_bytes() == before
    assert store.get_job(jid)["vote"] == -1
    assert store.get_job(jid)["profile_hash"] == "original_digest"
    assert store.meta_get("profile_bootstrapped_at") == "partially_bootstrapped"
    with tenancy.scope(A):
        assert store.get_job(jid)["match_score"] is None
        assert store.meta_get("profile_bootstrapped_at") is None
        assert profile.read_profile() == ""


def test_recovery_repairs_all_owners_not_just_legacy(isolated):
    for owner in [A, B]:
        with tenancy.scope(owner):
            store.meta_set("match_status", "running")
            store.meta_set("doc_status:1", '{"state":"running"}')
    store.recover_interrupted_work()
    for owner in [A, B]:
        with tenancy.scope(owner):
            assert store.meta_get("match_status") == "interrupted"
            assert json.loads(store.meta_get("doc_status:1"))["state"] == "error"


class FakeGenerator:
    def __init__(self, text="not valid json", usage=None):
        self.text = text
        self.usage = usage or {"input_tokens": 120, "output_tokens": 8, "cost_usd": 0.01}

    def generate(self, *args, **kwargs):
        return self.text, self.usage


def test_missing_account_cannot_spend_through_captured_identity(isolated):
    from app import ai_budget

    with tenancy.scope(A):
        assert ai_budget.budget_reached()
        with pytest.raises(ai_budget.BudgetExceeded):
            ai_budget.reserve("matcher")
        assert store.usage_total()["calls"] == 0


def test_failed_verdict_still_records_paid_provider_usage(isolated, monkeypatch):
    from app.auth.users import _insert_user

    _insert_user(A["id"], A["username"], A["display_name"], A["role"], "local-fixture-password")
    with tenancy.scope(A):
        jid = job()
        profile.write_profile("## Werk\nPublic profile", "fixture")
        monkeypatch.setattr(systemone, "enabled", lambda: False)
        monkeypatch.setattr(
            feedback,
            "load",
            lambda: {"counts": {"up": 0, "down": 0}, "liked_keywords": [], "disliked_keywords": []},
        )
        monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: 0)
        monkeypatch.setattr(
            ranking, "escalation_candidates", lambda *args, **kwargs: [store.get_job(jid)]
        )
        monkeypatch.setattr(ranking, "queue_depth", lambda *args: 0)
        summary = matching.match_jobs(FakeGenerator(), limit=1)
        assert summary["failed"] == 1
        assert summary["cost_usd"] == 0.01
        assert store.usage_total()["cost"] == 0.01
        assert store.usage_total()["calls"] == 1


def test_failed_document_still_records_usage_and_never_overwrites_orphan(isolated, monkeypatch):
    with tenancy.scope(A):
        jid = job()
        profile.write_profile("## Werk\nPublic profile", "fixture")
        directory = docs._job_dir(store.get_job(jid))
        orphan = directory / "resume-v1.docx"
        orphan.write_bytes(b"ORIGINAL_UNREGISTERED_DOCUMENT")
        monkeypatch.setattr(docs, "ensure_templates", lambda: None)
        from app import document_edits, runtime

        monkeypatch.setattr(docs, "parse_cv_tailoring", lambda *args: {})
        monkeypatch.setattr(docs, "render_cv", lambda job, data, path, **kwargs: path.write_bytes(b"NEW"))
        monkeypatch.setattr(docs, "convert_pdf", lambda path: None)
        monkeypatch.setattr(document_edits, "_budget_reached", lambda: False)
        manager = FakeGenerator('{"ok": true}')
        manager.client = object()
        monkeypatch.setattr(runtime, "manager", manager)
        content = {"strong_points": ["a"] * 5}
        assert document_edits.rewrite(store.get_job(jid), "resume", content, "korter") == 2
        assert orphan.read_bytes() == b"ORIGINAL_UNREGISTERED_DOCUMENT"
        assert store.usage_total()["cost"] == 0.01
        manager.text = "bad"
        with pytest.raises(ValueError):
            document_edits.rewrite(store.get_job(jid), "resume", content, "korter")
        assert store.usage_total()["cost"] == 0.02
        assert store.usage_total()["calls"] == 2


def test_quality_helper_reads_owner_scoped_scores(isolated):
    with tenancy.scope(A):
        jid = job()
        store.update_job_match(jid, 80, "A only", "digest")
        store.set_rank_scores({jid: 77})
        assert [row["rank_score"] for row in store.list_scored_jobs()] == [77]
    with tenancy.scope(B):
        assert store.list_scored_jobs() == []


def test_coach_only_reads_owners_public_profile(isolated):
    with tenancy.scope(A):
        profile.write_profile("## Werk\nOTHER_OWNER_SECRET", "fixture")
    with tenancy.scope(B):
        profile.write_profile(
            "## Werk\nPUBLIC_B\n## Privé\nPRIVATE_B_SENTINEL\n## Open vragen\nOPEN_B_SENTINEL",
            "fixture",
        )
        profile.append_answer("Private", "ANSWER_LOG_SENTINEL")
        from app import cv_ai

        sent = [cv_ai._other_sources()]
        assert "PUBLIC_B" in sent[0]
        assert all(
            secret not in sent[0]
            for secret in [
                "OTHER_OWNER_SECRET",
                "PRIVATE_B_SENTINEL",
                "OPEN_B_SENTINEL",
                "ANSWER_LOG_SENTINEL",
            ]
        )


def login(client, username, password):
    token = BeautifulSoup(client.get("/login").text, "html.parser").select_one(
        'input[name="_csrf"]'
    )["value"]
    result = client.post(
        "/login",
        data={"username": username, "password": password, "_csrf": token},
        follow_redirects=False,
    )
    assert result.status_code == 303
    html = BeautifulSoup(client.get("/account").text, "html.parser")
    client.headers["x-csrf-token"] = html.select_one('meta[name="csrf-token"]')["content"]


def _own_cv() -> bytes:
    document = Document()
    document.add_paragraph("Synthetic Test Person")
    document.add_paragraph("Own career direction")
    document.add_paragraph("test@example.test")
    document.add_paragraph("PROFIEL")
    document.add_paragraph("Original public experience from this user.")
    document.add_paragraph("STERKE PUNTEN")
    for i in range(5):
        document.add_paragraph(f"Own skill {i}", style="List Bullet")
    content = io.BytesIO()
    document.save(content)
    return content.getvalue()


def test_own_cv_upload_cannot_read_or_replace_owners_template(isolated):
    credentials = json.loads((config.RUNTIME_DIR / "bootstrap-accounts.json").read_text())[
        "accounts"
    ]
    client = TestClient(main.app)
    login(client, "test-user", credentials["test-user"]["password"])
    token = client.headers.pop("x-csrf-token")
    response = client.post(
        "/start/cv",
        data={"_csrf": token, "terug": "account"},
        files={"cv": ("own.docx", _own_cv(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        follow_redirects=False,
    )
    assert response.status_code == 200
    html = BeautifulSoup(response.text, "html.parser")
    assert html.select_one('input[name="terug"]')["value"] == "account"
    preview_token = html.select_one('input[name="cv_token"]')["value"]
    uid = auth._get_user_by_username("test-user")["id"]
    with tenancy.scope({"id": uid, "username": "test-user"}):
        assert not (config.seed_dir() / "cv.docx").exists()
    denied = client.post("/start/cv/confirm", data={"cv_token": preview_token, "terug": "account"})
    assert denied.status_code == 403
    saved = client.post(
        "/start/cv/confirm",
        data={"_csrf": token, "cv_token": preview_token, "terug": "account"},
        follow_redirects=False,
    )
    assert saved.status_code == 303 and saved.headers["location"] == "/account?uploaded=1"
    with tenancy.scope({"id": uid, "username": "test-user"}):
        assert (config.seed_dir() / "cv.docx").exists()
        assert "Synthetic Test Person" in docs.cv_identity()["name"]
        assert store.meta_get("start_stage") is None
    assert not docs.CV_TEMPLATE.exists()
    assert not (config.SEED_DIR / config.SEED_FILES["cv"]).exists()
    client.close()


def test_account_offers_one_readable_cv_upload(isolated):
    credentials = json.loads((config.RUNTIME_DIR / "bootstrap-accounts.json").read_text())[
        "accounts"
    ]
    client = TestClient(main.app)
    login(client, "test-user", credentials["test-user"]["password"])
    html = BeautifulSoup(client.get("/account").text, "html.parser")
    form = html.select_one('form[action="/start/cv"]')
    assert form.select_one('input[name="terug"]')["value"] == "account"
    assert ".pdf" in form.select_one('input[type="file"]')["accept"]
    assert "Je cv is ingelezen" not in client.get("/account").text
    assert "Je cv is ingelezen" in client.get("/account?uploaded=1").text
    client.close()


def test_routes_deny_cross_account_ids_and_admin_privileges(isolated):
    with tenancy.scope({"id": "legacy"}):
        jid = job()
        doc_id = store.add_document(jid, "resume", 1, "jobs/private.docx", "jobs/private.pdf", "{}")
        profile.write_profile("## Werk\nLEGACY_PRIVATE_PROFILE", "fixture")
    credentials = json.loads((config.RUNTIME_DIR / "bootstrap-accounts.json").read_text())[
        "accounts"
    ]
    client = TestClient(main.app)
    login(client, "test-user", credentials["test-user"]["password"])
    assert client.get(f"/jobs/{jid}/documents/{doc_id}/pdf").status_code == 404
    assert client.get("/users").status_code == 403 and client.get("/admin").status_code == 403
    assert client.post("/sources/scan").status_code == 403
    for tab in ("cv", "positie", "meer"):
        assert "LEGACY_PRIVATE_PROFILE" not in client.get(f"/profile?tab={tab}").text
    assert client.get("/jobs").status_code == 200
    assert client.post("/profile/restore/1").status_code == 404
    assert (
        client.post(
            "/jobs/1/vote", data={"vote": "up"}, headers={"x-csrf-token": "incorrect"}
        ).status_code
        == 403
    )
    admin = TestClient(main.app)
    login(admin, "admin", credentials["admin"]["password"])
    assert admin.get("/users").status_code == 200
    assert "LEGACY_PRIVATE_PROFILE" not in admin.get("/admin").text
    client.close()
    admin.close()


def test_admin_shows_tokens_and_the_daily_limit_when_no_prices_are_known(isolated, monkeypatch):
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "2000000")
    store.record_usage(None, "matching", 1_000_000, 108_960, 0.0, agent="matcher")
    credentials = json.loads((config.RUNTIME_DIR / "bootstrap-accounts.json").read_text())["accounts"]
    admin = TestClient(main.app)
    login(admin, "admin", credentials["admin"]["password"])
    page = admin.get("/admin/ai?tab=gebruik").text
    assert "1.108.960" in page and "2.000.000 tokens" in page
    assert "<th>Kosten</th>" not in page and "meldt geen prijzen" in page
    home = admin.get("/admin").text
    assert "1.108.960 tokens" in home and "55% van 2.000.000" in home
    admin.close()
