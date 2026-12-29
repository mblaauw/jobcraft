"""Transactional boundaries for account exports and permanent self-removal."""

import sqlite3

import pytest

from app import account_data, config, store, tenancy
from app.auth import bootstrap, users
from app.store import account_records


def test_export_reads_a_single_snapshot_while_another_connection_writes():
    first = {}
    owner = tenancy.user_id()

    def emit(table, rows):
        if not first:
            # Commit on a second connection before the final table has been read.
            store.upsert_job({"source_id": store.import_source(owner), "url": "https://example.test/added"})
        first[table] = rows

    account_records.export_tables(owner, emit)
    assert first["jobs"] == []
    second = {}
    account_records.export_tables(owner, second.__setitem__)
    assert len(second["jobs"]) == 1


def test_a_failure_after_owned_rows_were_removed_rolls_them_back_and_keeps_files():
    bootstrap._ensure_schema()
    users._insert_user("member", "member", "Member", "user", "fixture")
    with tenancy.scope({"id": "member"}):
        workspace = config.workspace_dir()
        workspace.mkdir(parents=True, exist_ok=True)
        marker = workspace / "workspace.txt"
        marker.write_text("fixture")
        store.set_profile("Synthetic profile")
        job, _ = store.upsert_job({"source_id": store.import_source(), "url": "https://example.test/private"})
        other, _ = store.upsert_job({"source_id": "public", "url": "https://example.test/public"})
        with store.connect() as con:
            con.executemany("INSERT INTO meta VALUES (?, '{}')", [(f"job_facts:{i}",) for i in (job, other)])
            con.execute(
                "CREATE TRIGGER refuse BEFORE DELETE ON users BEGIN SELECT RAISE(ABORT, 'fixture'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="fixture"):
            account_data.delete_account()
        assert marker.read_text() == "fixture"
        assert store.get_profile() == "Synthetic profile"
        assert store.get_job(job) is not None
        assert users._get_user_by_id("member") is not None
        with store.connect() as con:
            assert con.execute("SELECT COUNT(*) FROM meta WHERE key GLOB 'job_facts:*'").fetchone()[0] == 2
            con.execute("DROP TRIGGER refuse")
        account_data.delete_account()
        with store.connect() as con:
            keys = {row[0] for row in con.execute("SELECT key FROM meta WHERE key GLOB 'job_facts:*'")}
            assert keys == {f"job_facts:{other}"}


def test_account_data_operations_refuse_another_owner_or_original_account_deletion():
    with pytest.raises(ValueError, match="scope"):
        account_records.export_tables("other", lambda *_: pytest.fail("unexpected data"))
    for target in ("other", tenancy.LEGACY_ID):
        with pytest.raises(ValueError, match="scope"):
            account_records.delete_rows(target, users.deactivation_problem)
