"""Owner-bound history, document and preview checks after a restore."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import (
    config,
    docs,
    document_contact,
    document_edits,
    profile,
    profile_check,
    profile_versions,
    store,
    tasks,
    tenancy,
    workflows,
)
from app.routers import jobs, studio
from app.routers import profile as profile_routes
from app.workspace_paths import profile_reference
from tests.factories import FakeLLM, add_job


@pytest.mark.parametrize("owner", ["legacy", "member"])
def test_profile_versions_and_drafts_survive_relocation_in_both_layouts(owner, monkeypatch):
    with tenancy.scope({"id": owner}):
        profile.write_profile("## Kern\nBefore", "initial")
        profile.write_profile("## Kern\nAfter", profile_check.MANUAL_NOTE)
        draft = profile.save_draft("## Kern\nProposal", {})
        row = store.list_profile_versions()[0]
        history = config.workspace_dir() / row["path"]
        assert Path(row["path"]).parent == Path("profile/history")
        assert Path(store.meta_get("consolidation_draft")).parent == Path("profile/drafts")
        assert "Before" in profile_check.previous_version()
        assert profile.pending_draft()[0] == draft

        # A previous installation used absolute pointers. Never read its files.
        old = config.DATA_DIR.parent / "previous"
        old_history = old / history.relative_to(config.DATA_DIR)
        old_draft = old / draft.relative_to(config.DATA_DIR)
        old_history.parent.mkdir(parents=True)
        old_history.write_text("obsolete")
        old_draft.parent.mkdir(parents=True)
        old_draft.write_text("{}")
        with store.connect() as con:
            con.execute("UPDATE profile_versions SET path=? WHERE id=?", (str(old_history), row["id"]))
        store.meta_set("consolidation_draft", str(old_draft))
        assert profile.pending_draft()[0] == draft
        assert "Before" in profile_check.previous_version()
        assert profile_versions.history()[0]["removed"] == 1
        monkeypatch.setattr(profile_routes, "_assess_soon", lambda: None)
        assert profile_routes.profile_restore(row["id"]).status_code == 303
        assert profile.read_profile() == "## Kern\nBefore\n"
        assert old_history.read_text() == "obsolete"


@pytest.mark.parametrize("owner", ["legacy", "member"])
@pytest.mark.parametrize("attack", ["other", "traversal", "symlink", "hardlink", "linked_directory", "missing"])
def test_invalid_profile_paths_cannot_be_restored_or_selected(owner, attack):
    with tenancy.scope({"id": owner}):
        profile.ensure_dirs()
        for folder, name in (("history", "old.md"), ("drafts", "consolidation-old.json")):
            local = config.profile_dir() / folder / name
            other = config.DATA_DIR / "users" / "other" / "profile" / folder / name
            other.parent.mkdir(parents=True)
            data = '{"status":"pending","profile_md":"unrelated"}'
            other.write_text(data)
            ref = str(local)
            if attack == "other":
                local.write_text(data)
                ref = str(other)
            elif attack == "traversal":
                local.write_text(data)
                ref = f"../profile/{folder}/{name}"
            elif attack == "linked_directory":
                local.parent.rmdir()
                local.parent.symlink_to(other.parent)
            elif attack == "symlink":
                local.symlink_to(other)
            elif attack == "hardlink":
                local.hardlink_to(other)
            if folder == "history":
                store.add_profile_version(ref, profile_check.MANUAL_NOTE)
            else:
                store.meta_set("consolidation_draft", ref)
        assert profile.pending_draft() is None
        assert not profile_check.previous_version()
        version = profile_versions.history()[0]
        assert not version["lines"]
        with pytest.raises(HTTPException) as exc:
            profile_routes.profile_restore(version["id"])
        assert exc.value.status_code == 400
        assert not profile.read_profile()


def test_repeated_edits_keep_distinct_history_even_within_one_second(monkeypatch):
    stamp = profile.datetime.now()
    monkeypatch.setattr(profile, "datetime", SimpleNamespace(now=lambda tz: stamp))
    for text in ("One", "Two", "One", "Three"):
        profile.write_profile(text, "fixture")
    assert len({row["path"] for row in store.list_profile_versions()}) == 3


def _document(directory):
    relative = directory.relative_to(config.DATA_DIR)
    return store.add_document(add_job(), "resume", 1, str(relative / "v1.docx"), str(relative / "v1.pdf"), '{"format":2}')


@pytest.mark.parametrize("attack", ["foreign", "root_link", "parent_link", "symlink", "hardlink", "missing"])
def test_historical_documents_cannot_escape_through_reads_previews_or_removal(monkeypatch, attack):
    target = config.DATA_DIR / "users" / "other" / "jobs" / "vacancy"
    target.mkdir(parents=True)
    for ext in ("pdf", "docx", "json"):
        (target / f"v1.{ext}").write_bytes(b"private")
    local = config.jobs_dir() / "vacancy"
    if attack == "foreign":
        local = target
    elif attack == "root_link":
        config.jobs_dir().symlink_to(target.parent)
        with pytest.raises(ValueError):
            docs._job_dir({"id": 8, "company": "test", "title": "role"})
    elif attack == "parent_link":
        local.parent.mkdir()
        local.symlink_to(target)
    else:
        local.mkdir(parents=True)
        for ext in ("pdf", "docx"):
            if attack == "symlink":
                (local / f"v1.{ext}").symlink_to(target / f"v1.{ext}")
            elif attack == "hardlink":
                (local / f"v1.{ext}").hardlink_to(target / f"v1.{ext}")
    document = _document(local)
    monkeypatch.setattr(studio.shutil, "which", lambda _: "pdftoppm")
    monkeypatch.setattr(studio.subprocess, "run", lambda *a, **k: pytest.fail("rendered foreign PDF"))
    monkeypatch.setattr(document_contact, "Document", lambda *a: pytest.fail("read foreign text"))
    assert not document_contact.export_check(store.get_document(document))["lines"]
    with pytest.raises(HTTPException) as exc:
        studio.preview(1, document, 1)
    assert exc.value.status_code == 404
    for fmt in ("pdf", "docx"):
        with pytest.raises(HTTPException) as exc:
            jobs.download_document(None, 1, document, fmt, checked=str(document))
        assert exc.value.status_code == 404
    document_edits.remove(1, document)
    assert {file.name for file in target.iterdir()} == {"v1.pdf", "v1.docx", "v1.json"}


@pytest.mark.parametrize("linked", [False, True])
def test_previews_use_the_owned_pdf_without_reading_or_writing_disk_cache(linked, monkeypatch):
    with tenancy.scope({"id": "member"}):
        folder = config.jobs_dir() / "vacancy"
        folder.mkdir(parents=True)
        document = _document(folder)
        pdf = folder / "v1.pdf"
        pdf.write_bytes(b"pdf")
        old = folder / "v1-p1.png"
        if linked:
            old.symlink_to(config.DATA_DIR / "other.png")
        old.write_bytes(b"other")
        png = b"\x89PNG\r\n\x1a\nfresh"

        def render(args, **kwargs):
            assert args[-1] == str(pdf) and kwargs["capture_output"]
            return SimpleNamespace(stdout=png)

        monkeypatch.setattr(studio.shutil, "which", lambda _: "pdftoppm")
        monkeypatch.setattr(studio.subprocess, "run", render)
        response = studio.preview(1, document, 1)
        assert response.body == png and response.headers["cache-control"] == "no-store"
        assert old.read_bytes() == b"other"
        monkeypatch.setattr(studio.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=b""))
        with pytest.raises(HTTPException) as exc:
            studio.preview(1, document, 1)
        assert exc.value.status_code == 404


def test_missing_document_can_still_clear_its_own_metadata_and_previews():
    folder = config.jobs_dir() / "vacancy"
    folder.mkdir(parents=True)
    document = _document(folder)
    for name in ("v1.json", "v1-p2.png", "v1-personal.png"):
        (folder / name).write_bytes(b"fixture")
    document_edits.remove(1, document)
    assert list(folder.iterdir()) == [folder / "v1-personal.png"]


def test_malformed_consolidation_is_not_saved_or_logged_but_usage_is_counted(monkeypatch, caplog):
    monkeypatch.delenv("AI_LOG_CONTENT", raising=False)
    monkeypatch.setattr(workflows, "_budget_reached", lambda: False)
    response = '{"profile_md":"private","preferences":{"tracks":"SENSITIVE"}}'
    fake = FakeLLM([(response, {"input_tokens": 123})])
    monkeypatch.setattr(workflows, "get_manager", lambda: fake)
    result = workflows._run_bootstrap()
    assert isinstance(result, tasks.Failed)
    assert store.daily_usage_tokens() == 123
    assert "consolidation failed" in caplog.text and "SENSITIVE" not in caplog.text
    assert not list(profile.DRAFTS_DIR.glob("*"))


@pytest.mark.parametrize(("raw", "owner"), [
    ("profile/history/old.md", "../other"),
    ("profile/history/sub/old.md", "legacy"),
    ("profile/history/.hidden.md", "member"),
    ("profile/history/a\\b.md", "member"),
    ("profile/history/./old.md", "member"),
    ("profile/history/a\0b.md", "member"),
    ("profile/history/old.md", ""),
    ("/backup/profile/history/old.md", "member"),
    ("/backup/users/member/profile/history/old.md", "legacy"),
])
def test_migration_cannot_rebind_unsafe_paths(raw, owner):
    assert profile_reference(raw, owner, "history") is None


@pytest.mark.parametrize("filename", ["profile.md", "preferences.json", "answer-log.md"])
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_old_profile_inputs_never_read_or_overwrite_foreign_files(filename, link):
    from app.migrations import m0003_files_to_db
    from app.store.jobs import _preferences

    other = config.DATA_DIR / "users/member/profile" / filename
    other.parent.mkdir(parents=True)
    other.write_text('{"notes":"sensitive"}')
    profile.ensure_dirs()
    path = config.PROFILE_DIR / filename
    if link == "symlink":
        path.symlink_to(other)
    else:
        path.hardlink_to(other)
    operations = {
        "profile.md": [profile.read_profile, lambda: profile.write_profile("mine", "change")],
        "preferences.json": [profile.read_preferences, _preferences, lambda: profile.write_preferences({})],
        "answer-log.md": [profile.read_answer_log, profile.new_answer_log, lambda: profile.append_answer("a", "b")],
    }
    for operation in operations[filename]:
        with pytest.raises(ValueError):
            operation()
    with store.connect() as con, pytest.raises(ValueError):
        m0003_files_to_db._insert(con, "legacy", config.PROFILE_DIR)
    assert other.read_text() == '{"notes":"sensitive"}'
    assert not store.list_profile_versions() and not store.list_answers()


@pytest.mark.parametrize("owner", ["legacy", "member"])
@pytest.mark.parametrize("link", ["symlink", "hardlink", "directory"])
def test_seed_cannot_copy_or_replace_another_accounts_cv(owner, link):
    from app import cv_uploads
    from tests.test_flexible_cv import cv_bytes

    with tenancy.scope({"id": owner}):
        other = config.DATA_DIR / "users/other/seed/cv.docx"
        other.parent.mkdir(parents=True)
        raw = cv_bytes()
        other.write_bytes(raw)
        source = config.seed_dir() / "cv.docx"
        if link == "directory":
            source.parent.parent.mkdir(parents=True, exist_ok=True)
            source.parent.symlink_to(other.parent)
        else:
            source.parent.mkdir(parents=True, exist_ok=True)
            if link == "symlink":
                source.symlink_to(other)
            else:
                source.hardlink_to(other)
        with pytest.raises(ValueError):
            docs.ensure_templates()
        with pytest.raises(ValueError):
            cv_uploads.create_generated({"Werkervaring": "Mine"})
        staged = cv_uploads.stage(raw, "CV.docx", "session")
        store.meta_set(cv_uploads.GENERATED_FLAG, "1")
        with pytest.raises(ValueError):
            cv_uploads.confirm(staged["token"], "session")
        assert other.read_bytes() == raw
        assert not config.user_path(docs.CV_TEMPLATE, "templates").exists()
        assert not config.user_path(docs.IDENTITY_FILE, "templates").exists()


def test_linked_seed_notes_cannot_enter_new_prompts(tmp_path):
    target = tmp_path / "outside.md"
    target.write_text("private")
    config.seed_dir().mkdir()
    (config.seed_dir() / "dossier.md").symlink_to(target)
    with pytest.raises(ValueError):
        profile.build_consolidation_prompt(full=True)
