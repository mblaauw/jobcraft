"""All maintenance uses disposable workspaces, synthetic evidence and offline archives."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile
import zipfile
from contextlib import closing

import pytest
from docx import Document

from app import account_data, config, feedback, runtime, runtime_lock, store
from deploy import backup, privacy
from tests.factories import add_job
from tests.test_audit_recovery import two_accounts  # noqa: F401

SECRET = "private content unique to this synthetic test"


def _file(root, name, text=SECRET):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _restore(archive, directory):
    with tarfile.open(archive) as tar:
        assert all(not x.mode & 0o077 for x in tar)
        tar.extractall(directory, filter="data")
    return directory


@pytest.fixture
def historical(two_accounts):  # noqa: F811
    data = two_accounts
    for name in (
        "vacancy-readings/" + "a" * 64 + ".json", "index/vacancies.npz", "index/vacancies.tmp.npz",
        "users/member/jobs/vacancy-readings/member.json", "users/member/ai-log/previous.jsonl",
        "ai-log/old.jsonl", "users/member/activity/old.jsonl", "users/member/profile/feedback.json",
        "profile/feedback.json", "jobs/application/resume-v1-p2.png", "users/member/jobs/app/test-p1.png",
        "profile/drafts/consolidation-old.txt", "users/member/profile/drafts/consolidation-old.txt",
        "users/member/jobs/nested.zip", "profile/history/recovery.tar.gz",
        "users/member/jobs/archive.db", "profile/old.log", "users/member/templates/bootstrap-accounts.json",
        "runtime/bootstrap-accounts.json", "backups/private.txt", "runtime/http-cache/page.json",
    ):
        _file(data, name)
    _file(data, "users/member/seed/cv.docx", "owner source")
    _file(data, "profile/history/profile-a.md", "old profile")
    _file(data, "users/member/profile/drafts/consolidation-a.json", '{"status":"pending"}')
    with store.connect() as con:
        con.execute("UPDATE jobs SET vote=1, status='saved', match_score=74, match_reason='paid verdict'")
        con.execute("INSERT OR REPLACE INTO job_states(owner,job_id,vote,status) VALUES('legacy',1,0,'new')")
        con.execute("INSERT INTO tasks(owner,kind,status,created_at) VALUES(NULL,'scan','done','then')")
        con.execute("INSERT INTO jobs(id, source_id, vote, status) VALUES(2, 'public', -1, 'ignored')")
        con.execute("INSERT INTO jobs(id, source_id) VALUES(3, 'import:member')")
        con.execute("INSERT INTO user_meta VALUES('legacy','digest_email','canonical')")
        con.execute("INSERT INTO user_meta VALUES('legacy','taste_wish',?)", (SECRET,))
        con.execute("INSERT INTO user_meta VALUES('member','consolidation_draft',"
                    "'/old/data/users/member/profile/drafts/consolidation-a.json')")
        con.execute("INSERT INTO profile_versions(owner,created_at,path) VALUES"
                    "('legacy','then','/old/data/profile/history/profile-a.md')")
        con.execute("INSERT INTO tasks(owner,kind,status,created_at,error,payload_json,result_json) "
                    "VALUES('member','document','error','then',?,?,?)", (SECRET, SECRET, SECRET))
        con.execute("INSERT INTO feedback_profiles VALUES('member',?,'then')", (SECRET,))
        con.execute("INSERT INTO token_df VALUES(?,1)", (SECRET,))
        con.execute("INSERT INTO usage_log(kind, created_at, owner, cost_usd) VALUES('paid','then','member',0.15)")
        con.execute("INSERT INTO auth_sessions(token_hash,csrf_token,created_at,last_seen_at,expires_at)"
                    " VALUES('session',?,'then','then','later')", (SECRET,))
        con.executemany("INSERT INTO meta VALUES (?,?)", [
            ("token_df_total", "5"), ("digest_email", SECRET), ("invite:old", SECRET),
            ("job_facts:1", "public"), ("job_facts:3", '{"answers":{"yes":true}}'), ("job_facts:99", SECRET),
        ])
    return data


@pytest.mark.parametrize("version", [8, 9])
def test_clean_archive_is_reversible_and_repeatable_without_losing_paid_or_user_state(historical, tmp_path, version):
    with store.connect() as con:
        con.execute(f"PRAGMA user_version={version}")
    _file(historical, "jobs/2020-01-01-other-3/job.json")
    _file(historical, "users/member/jobs/archive/unregistered.docx")
    _file(historical, "jobs/application/resume-v1.json")
    original = config.DB_PATH.read_bytes()
    target = tmp_path / "offline.tgz"
    result = privacy.clean_copy(historical, target)
    assert result["documents"] == 2 and target.stat().st_mode & 0o777 == 0o600
    assert config.DB_PATH.read_bytes() == original
    assert (historical / "profile/feedback.json").read_text() == SECRET
    assert (historical / "index/vacancies.npz").exists()
    for attempt in range(2):
        restored = _restore(target, tmp_path / str(attempt))
        assert not any(SECRET.encode() in p.read_bytes() for p in restored.rglob("*") if p.is_file())
        assert (restored / "users/member/seed/cv.docx").read_text() == "owner source"
        assert (restored / "profile/history/profile-a.md").read_text() == "old profile"
        with closing(sqlite3.connect(restored / "app.db")) as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == version
            assert not con.execute("PRAGMA foreign_key_check").fetchall()
            assert con.execute("SELECT vote,status,match_reason FROM job_states WHERE owner='legacy' "
                               "ORDER BY job_id").fetchall() == [(0, "new", "paid verdict"), (-1, "ignored", None)]
            assert con.execute("SELECT path FROM profile_versions").fetchone()[0] == "profile/history/profile-a.md"
            shared = dict(con.execute("SELECT * FROM meta"))
            assert "digest_email" not in shared and shared["job_facts:1"] == "public"
            assert "job_facts:3" not in shared
            member = dict(con.execute("SELECT key,value FROM user_meta WHERE owner='member'"))
            assert member["consolidation_draft"] == "profile/drafts/consolidation-a.json"
            assert json.loads(member["job_facts:3"])["answers"]["yes"]
            assert con.execute("SELECT cost_usd FROM usage_log").fetchone()[0] == 0.15
            assert con.execute("SELECT value FROM user_meta WHERE key='digest_email'").fetchone()[0] == "canonical"
            assert con.execute("SELECT status FROM tasks WHERE kind='document'").fetchone()[0] == "error"
            assert not any(v for k, v in privacy._database(con).items() if k != "schema")
        if not attempt:
            target = tmp_path / "again.tgz"
            privacy.clean_copy(restored, target)


def test_dry_run_no_side_effects_or_identifiers_and_skips_links(historical, tmp_path, capsys):
    (historical / "link").symlink_to(tmp_path)
    before = {p: p.stat().st_mtime_ns for p in historical.rglob("*")}
    assert privacy.main(["--data", str(historical)]) == 0
    captured = capsys.readouterr()
    assert not captured.err and all(x not in captured.out for x in ("member", SECRET, str(tmp_path), "session_id"))
    data = json.loads(captured.out)["data"]
    assert data["files"]["shared_readings"] == 1 and data["files"]["legacy_indexes"] == 2
    assert data["files"]["linked_or_special"] == 1 and data["files"]["failed_replies"] == 2
    assert data["database"]["shared_import_facts"] == data["database"]["shadow_metadata"] == 1
    assert {p: p.stat().st_mtime_ns for p in historical.rglob("*")} == before


@pytest.mark.parametrize("problem", [
    "unassigned-file", "no-original", "no-member", "orphan-row", "null-owner", "private-plan",
    "busy-web", "busy-worker", "queued", "running", "unknown", "shadow", "unowned", "ambiguous",
    "foreign", "existing", "nested", "link", "hardlink", "lock-link", "bad-history", "broken-doc", "orphan-folder", "missing-profile",
])
def test_unsafe_cleanup_never_publishes_or_overwrites(historical, problem, tmp_path, capsys):
    from contextlib import nullcontext

    output = tmp_path / "new.tgz"
    if problem == "unassigned-file":
        _file(historical, "users/unknown.json")
    unsafe = {
        "no-original": "DELETE FROM users WHERE id='legacy'",
        "no-member": "DELETE FROM users WHERE id='member'",
        "null-owner": "INSERT INTO profiles VALUES(NULL,'private','then')",
        "orphan-row": "INSERT INTO profiles VALUES('orphan','private','then')",
        "private-plan": "INSERT INTO user_meta VALUES('legacy','plan:3','foreign')",
        "queued": "INSERT INTO tasks(status,kind,created_at) VALUES('queued','match','now')",
        "running": "INSERT INTO tasks(status,kind,created_at) VALUES('running','match','now')",
        "unknown": "PRAGMA user_version=42",
        "shadow": "INSERT INTO user_meta VALUES ('member','job_facts:3','conflict')",
        "unowned": "UPDATE jobs SET source_id='import:absent' WHERE id=3",
        "ambiguous": "UPDATE jobs SET vote=1 WHERE id=3",
        "foreign": "INSERT INTO feedback(owner,job_id,vote,created_at) VALUES('legacy',3,1,'now')",
        "bad-history": "UPDATE profile_versions SET path='/old/users/member/profile/history/profile-a.md'",
    }
    if problem in unsafe:
        with store.connect() as con:
            con.execute(unsafe[problem])
    if problem == "nested":
        output = historical / "nested.tgz"
    if problem == "existing":
        output.write_text(SECRET)
    if problem == "orphan-folder":
        _file(historical, "users/unknown/profile/history/old.md")
    if problem == "missing-profile":
        (historical / "profile/history/profile-a.md").unlink()
    if problem == "broken-doc":
        (historical / "jobs/application/resume-v1.pdf").unlink()
    if problem in ("link", "lock-link"):
        (historical / (".jobcraft.lock" if problem == "lock-link" else "alias")).symlink_to(config.DB_PATH)
    if problem == "hardlink":
        os.link(config.DB_PATH, historical / "hardlink")
    lock = runtime_lock.exclusive_data_dir(historical, problem[5:]) if problem.startswith("busy-") else nullcontext()
    original = config.DB_PATH.read_bytes()
    with lock:
        assert privacy.main(["--data", str(historical), "--clean-copy", str(output)]) == 1
    assert config.DB_PATH.read_bytes() == original
    assert output.read_text() == SECRET if problem == "existing" else not output.exists()
    assert not list(tmp_path.glob(".migration-*"))
    captured = capsys.readouterr()
    assert SECRET not in captured.err + captured.out and str(tmp_path) not in captured.err


def test_dry_run_marks_wal_and_clean_copy_uses_committed_snapshot(historical, tmp_path):
    with closing(sqlite3.connect(config.DB_PATH)) as live:
        live.execute("UPDATE jobs SET title='WAL title' WHERE id=1")
        live.commit()
        assert privacy.inventory(historical)["database"] == {"needs_snapshot": 1}
        output = tmp_path / "wal.tgz"
        privacy.clean_copy(historical, output)
    data = _restore(output, tmp_path / "new")
    with closing(sqlite3.connect(data / "app.db")) as con:
        assert con.execute("SELECT title FROM jobs WHERE id=1").fetchone()[0] == "WAL title"


def test_normal_backup_also_excludes_caches_and_expired_diagnostics_but_keeps_live_state(historical, tmp_path):
    target = backup.backup(historical, tmp_path / "daily", "unit", 2)
    restored = _restore(target, tmp_path / "restore")
    assert not any(SECRET.encode() in p.read_bytes() for p in restored.rglob("*") if p.is_file() and p.name != "app.db")
    with closing(sqlite3.connect(restored / "app.db")) as con:
        for table in ("auth_sessions", "token_df"):
            assert not con.execute(f"SELECT * FROM {table}").fetchall()
        assert not con.execute("SELECT * FROM meta WHERE key GLOB 'invite:*'").fetchall()
    with store.connect() as con:
        assert con.execute("SELECT count(*) FROM auth_sessions").fetchone()[0] == 1


def test_exact_line_audit_uses_private_sections_and_never_prints_a_hit(historical, capsys):
    _file(historical, "profile/history/old.md", "## Werk\n### Privé\n" + SECRET)
    _file(historical, "profile/profile.md", "## Werk\n" + SECRET)
    document = Document()
    document.add_paragraph(SECRET.upper())
    document.save(historical / "jobs/history.docx")
    _file(historical, "jobs/broken.docx")
    assert privacy.main(["--data", str(historical), "--check-text"]) == 0
    raw = capsys.readouterr().out
    assert SECRET not in raw
    report = json.loads(raw)["data"]["overlap"]
    assert report["private_lines"] == 1 and report["public_projections_with_overlap"] == 1
    assert report["outputs_with_overlap"] and report["unreadable"]


def test_export_omits_old_previews_failed_replies_and_hardlinks(historical):
    os.link(config.DB_PATH, historical / "jobs/secret")
    with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
        assert not any(name.endswith(("secret", "-p2.png", "consolidation-old.txt")) for name in archive.namelist())


def test_legacy_feedback_cache_cannot_reintroduce_imports():
    add_job()
    old = {"reason_aware": True, "liked_keywords": [SECRET]}
    store.set_feedback_profile(old)
    _file(config.DATA_DIR, "profile/feedback.json", json.dumps(old))
    assert feedback.load()["liked_keywords"] == []
    assert json.loads((config.PROFILE_DIR / "feedback.json").read_text()) == old


def test_service_lifetime_owner_only_permissions_and_restoration(tmp_path):
    original = os.umask(0o022)
    try:
        with runtime._private_files():
            path = _file(tmp_path, "profile/answers")
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.parent.stat().st_mode & 0o777 == 0o700
        assert _file(tmp_path, "next").stat().st_mode & 0o777 == 0o644
    finally:
        os.umask(original)


def test_unassigned_files_nested_archives_and_linked_secrets_do_not_travel(historical, tmp_path):
    from app import tenancy

    _file(historical, "users/orphan.json")
    outside = _file(tmp_path, "credentials", "credentials")
    os.link(outside, historical / "profile/linked.json")
    restored = _restore(backup.backup(historical, tmp_path / "daily", "unit", 1), tmp_path / "restored")
    assert not (restored / "users/orphan.json").exists()
    assert not (restored / "profile/linked.json").exists()
    for owner in ("legacy", "member"):
        with tenancy.scope({"id": owner}), zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
            files = [x for x in archive.namelist() if x.startswith("bestanden/")]
            assert not any(SECRET.encode() in archive.read(x) for x in files)
            assert any(x.endswith("resume-v1.pdf") for x in files)


@pytest.mark.parametrize("status", ["queued", "running"])
def test_online_backup_never_replays_potentially_charged_work(historical, tmp_path, status):
    with store.connect() as con:
        con.execute("INSERT INTO tasks(kind,owner,status,created_at) VALUES('match','legacy',?,'then')", (status,))
    restored = _restore(backup.backup(historical, tmp_path / "daily", "unit", 1), tmp_path / "restored")
    with closing(sqlite3.connect(restored / "app.db")) as con:
        assert con.execute("SELECT status FROM tasks WHERE kind='match'").fetchone()[0] == "interrupted"
    with store.connect() as con:
        assert con.execute("SELECT status FROM tasks WHERE kind='match'").fetchone()[0] == status


def _retry():
    with store.connect() as con:
        con.execute("INSERT OR REPLACE INTO meta VALUES('scan_status','running')")
        con.execute("INSERT INTO tasks(kind,status,attempts,dedupe_key,created_at,finished_at) "
                    "VALUES('scan','interrupted',1,'scan','2001-02-01','2001-02-02')")
        con.execute("INSERT INTO tasks(kind,status,attempts,dedupe_key,created_at) "
                    "VALUES('scan','queued',1,'scan','2001-02-02')")


def test_offline_retry_cleanup_is_explicit_keeps_history_and_unblocks_migration(historical, tmp_path, capsys):
    _retry()
    args = ["--data", str(historical)]
    assert privacy.main(args) == 0
    assert json.loads(capsys.readouterr().out)["data"]["database"]["stale_scan_retries"] == 1
    with pytest.raises(ValueError):
        privacy.clean_copy(historical, tmp_path / "blocked.tgz")
    assert privacy.main([*args, "--cancel-stale-scan-retry"]) == 0
    out = capsys.readouterr().out
    assert SECRET not in out and "member" not in out
    with store.connect() as con:
        assert [r[0] for r in con.execute("SELECT status FROM tasks WHERE kind='scan' ORDER BY id")] == [
            "done", "interrupted", "cancelled",
        ]
        assert con.execute("SELECT finished_at FROM tasks WHERE status='cancelled'").fetchone()[0]
        assert con.execute("SELECT value FROM meta WHERE key='scan_status'").fetchone()[0] == "interrupted"
        assert not privacy._database(con)["unfinished_tasks"]
    assert privacy.main([*args, "--cancel-stale-scan-retry"]) == 1
    assert privacy.clean_copy(historical, tmp_path / "ok.tgz")["documents"] == 2


@pytest.mark.parametrize("change", [
    "UPDATE tasks SET status='running' WHERE status='queued'",
    "UPDATE tasks SET kind='match' WHERE status='queued'",
    "UPDATE tasks SET owner='member' WHERE status='queued'",
    "UPDATE tasks SET attempts=0 WHERE status='queued'",
    "UPDATE tasks SET dedupe_key='other' WHERE status='queued'",
    "UPDATE tasks SET payload_json='private' WHERE status='queued'",
    "UPDATE tasks SET started_at='then' WHERE status='queued'",
    "UPDATE tasks SET heartbeat_at='then' WHERE status='queued'",
    "UPDATE tasks SET finished_at='then' WHERE status='queued'",
    "UPDATE tasks SET error='then' WHERE status='queued'",
    "UPDATE tasks SET created_at='bad' WHERE status='queued'",
    "UPDATE tasks SET finished_at='2001-01-01' WHERE status='interrupted'",
    "UPDATE tasks SET status='done' WHERE status='interrupted'",
    "UPDATE tasks SET created_at=datetime('now'),finished_at=CASE WHEN status='interrupted' THEN datetime('now') END",
    "INSERT INTO tasks(kind,status,created_at) VALUES('match','running','then')",
    "INSERT INTO tasks(kind,status,created_at) VALUES('document','queued','then')",
    "INSERT INTO tasks(kind,status,created_at) VALUES('rerank','done','then')",
    "CREATE TRIGGER unexpected AFTER UPDATE ON tasks BEGIN DELETE FROM tasks; END",
    "PRAGMA user_version=11",
    "web", "worker", "link",
])
def test_retry_cleanup_refuses_ambiguous_live_or_non_scan_work(historical, change, tmp_path):
    from contextlib import nullcontext

    _retry()
    if change == "link":
        (historical / "alias").symlink_to(tmp_path)
    elif change not in runtime_lock.LOCK_FILES:
        with store.connect() as con:
            con.execute(change)
    locks = runtime_lock.exclusive_data_dir(historical, change) if change in runtime_lock.LOCK_FILES else nullcontext()
    before = config.DB_PATH.read_bytes()
    with locks, pytest.raises((ValueError, RuntimeError)):
        privacy.cancel_stale_scan_retry(historical)
    assert config.DB_PATH.read_bytes() == before
