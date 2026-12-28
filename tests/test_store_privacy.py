"""Historical shared data and imported vacancies must not cross account boundaries."""

import io
import json
import zipfile

import pytest

from app import account_data, config, store, tenancy
from tests.factories import add_job


def _private(owner: str, i: int = 1) -> int:
    return store.upsert_job({
        "source_id": store.import_source(owner),
        "url": f"https://example.test/import/{i}",
        "title": f"Private {i}",
        "description": "Confidential",
        "content_hash": f"private-{i}",
    })[0]


def test_import_facts_use_only_owner_namespace_even_with_an_old_shared_key():
    private = _private("alice")
    public = add_job()
    with store.connect() as con:
        con.execute("INSERT INTO meta(key,value) VALUES (?,?)",
                    (f"job_facts:{private}", '{"key":"old","answers":{"secret":true}}'))
    with tenancy.scope(None):
        store.save_job_facts(public, "public", {"fact": 1})
    with tenancy.scope({"id": "alice"}):
        assert store.get_job_facts(private) is None
        store.save_job_facts(private, "alice", {"private": True})
        assert set(store.load_job_facts()) == {private, public}
        assert store.load_job_facts([private])[private]["key"] == "alice"
        assert json.loads(store.meta_get(f"job_facts:{private}"))["answers"] == {"private": True}
    for other in ({"id": "bob"}, None):
        with tenancy.scope(other):
            assert store.get_job_facts(private) is None
            assert store.load_job_facts([private]) == {}
            assert set(store.load_job_facts()) == {public}
            with pytest.raises(ValueError, match="unavailable"):
                store.save_job_facts(private, "foreign", {})
            store.delete_job_facts([private])
    with tenancy.scope({"id": "alice"}):
        assert store.get_job_facts(private)["key"] == "alice"
        store.delete_job_facts([private])
        assert store.get_job_facts(private) is None
        assert store.get_job_facts(public)["key"] == "public"
    with tenancy.scope(None):
        store.delete_job_facts([public])
    assert not store.get_job_facts(public)


def test_facts_require_an_existing_job_exact_key_and_structured_answers():
    first = add_job()
    second = add_job(2)
    with store.connect() as con:
        con.executemany("INSERT INTO meta(key,value) VALUES (?,?)", [
            (f"jobXfacts:{first}", '{"answers":{"secret":true}}'),
            (f"job_facts:0{first}", '{"answers":{"secret":true}}'),
            (f"job_facts:{second}", '{"answers":true}'),
            ("job_facts:990", '{"answers":{}}'),
        ])
    assert store.load_job_facts() == {}
    with pytest.raises(ValueError, match="unavailable"):
        store.save_job_facts(990, "missing", {})


def test_foreign_import_overlays_are_excluded_from_reads_restamping_and_export():
    public = add_job()
    mine = _private(tenancy.LEGACY_ID, 2)
    foreign = _private("alice", 3)
    with store.connect() as con:
        con.executemany(
            "INSERT INTO job_states(owner,job_id,vote,match_score,profile_hash,travel_key,travel_json) "
            "VALUES (?,?,1,42,'old','home',?)",
            [(tenancy.LEGACY_ID, job_id, "foreign-marker" if job_id == foreign else "mine")
             for job_id in (public, mine, foreign)],
        )
        con.execute("UPDATE jobs SET match_reason='legacy-marker',typed_signals='legacy-marker' WHERE id=?", (mine,))
        con.execute("INSERT INTO user_meta(owner,key,value) VALUES (?,?,'foreign-marker')",
                    (tenancy.LEGACY_ID, f"job_facts:{foreign}"))
    assert {row["id"] for row in store.list_votes()["up"]} == {public, mine}
    assert {row["id"] for row in store.list_scored_jobs()} == {public, mine}
    assert store.get_job_travel(foreign, "home") is None
    assert store.get_job_travel(mine, "home") == "mine"
    seen = []
    assert store.restamp_verdicts(lambda job: "old", lambda job: seen.append(job["id"]) or "new") == 2
    assert set(seen) == {public, mine}
    with tenancy.scope(None):
        assert {row["id"] for row in store.list_scored_jobs(tenancy.LEGACY_ID)} == {public, mine}
    with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
        rows = json.loads(archive.read("gegevens/zelf_toegevoegde_vacatures.json"))
        assert [row["id"] for row in rows] == [mine]
        assert rows[0]["description"] == "Confidential"
        assert "match_reason" not in rows[0] and "typed_signals" not in rows[0]
        states = json.loads(archive.read("gegevens/job_states.json"))
        assert {row["job_id"] for row in states} == {public, mine}
        assert all(b"foreign-marker" not in archive.read(name) for name in archive.namelist())


def test_mixed_case_legacy_import_can_never_be_promoted_to_a_shared_job():
    job_id = _private("alice")
    with store.connect() as con:
        con.execute("UPDATE jobs SET source_id='IMPORT:alice' WHERE id=?", (job_id,))
    with pytest.raises(ValueError):
        store.upsert_job({"url": "https://example.test/import/1", "source_id": "public", "title": "Feed stub"})
    assert not store.get_job(job_id)
    with store.connect() as con:
        assert con.execute("SELECT source_id FROM jobs").fetchone()[0] == "IMPORT:alice"


def test_export_filters_foreign_job_events_plans_answers_and_document_metadata():
    foreign = _private("other")
    with store.connect() as con:
        con.execute("INSERT INTO job_events(owner,job_id,kind,value,at) VALUES('legacy',?,'vote','hidden','now')",
                    (foreign,))
        con.execute("INSERT INTO documents(job_id,kind,version,meta_json,created_at) VALUES(?,'cv',1,'hidden','now')",
                    (foreign,))
        con.execute("INSERT INTO feedback(owner,job_id,vote,created_at) VALUES('legacy',?,1,'hidden')", (foreign,))
    folder = config.jobs_dir() / "app"
    folder.mkdir(parents=True)
    for name in ("letter-v1.docx", "letter-v1.pdf", "letter-v1.json"):
        (folder / name).write_bytes(b"hidden")
    other = config.jobs_dir() / f"2026-01-01-org-title-{foreign}"
    other.mkdir()
    (other / "job.json").write_text('{"title":"hidden"}')
    with store.connect() as con:
        con.execute("UPDATE documents SET docx_path='jobs/app/letter-v1.docx',pdf_path='jobs/app/letter-v1.pdf'")
    assert store.get_document(1) is None and not store.list_documents(foreign)
    assert store.count_documents() == 0 and not store.document_kinds()
    assert store.delete_document(1) is None
    with store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    for prefix in ("plan", "insight:gap", "insight_status:prep", "application", "judgement", "doc_status"):
        store.meta_set(f"{prefix}:{foreign}", "hidden")
    with zipfile.ZipFile(io.BytesIO(account_data.export_zip())) as archive:
        assert all(not name.startswith("bestanden/jobs/") for name in archive.namelist())
        for table in ("user_meta", "documents", "feedback", "job_events"):
            assert b"hidden" not in archive.read(f"gegevens/{table}.json")
