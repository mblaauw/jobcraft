"""Public vacancy facts, account visibility and per-request SQLite isolation."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context

import pytest

from app import geo, onboarding, profile, store, tenancy, today
from app.scoring import signals
from app.store import catalogue
from app.store.connection import request_connections
from app.store.job_list_filters import backfill_list_facts, source_overview


def posting(idx, body, hours=None, source="public"):
    job, _ = store.upsert_job({
        "title": f"Planner {idx}", "company": "Atlas", "location": "Amsterdam", "description": body,
        "hours": hours, "url": f"https://example.test/{idx}", "content_hash": str(idx), "source_id": source,
    })
    return job


def test_indexed_and_fallback_ids_match_for_each_filter_and_combination():
    small = posting(1, "8 uur per week. Hybride. Jaarcontract. Vanaf € 3.000 per maand.")
    medium = posting(2, "28 uur per week. Thuiswerken. Vast contract. Salaris € 4.500.")
    large = posting(3, "38 uur per week. Geen thuiswerk. ZZP.")
    unknown = posting(4, "Binnen 24 uur reactie. Opleidingsbudget € 4.700.")
    explicit = posting(5, "8 uur per week. Vast dienstverband. € 2.000 per maand.", "36")
    tests = [
        ({"hours": "tot24"}, {small}),
        ({"hours": "24-32"}, {medium}),
        ({"hours": "32-40"}, {large, explicit}),
        ({"remote": "remote"}, {small, medium}),
        ({"salaris": "salaris"}, {small, medium, explicit}),
        ({"contract": "vast"}, {medium, explicit}),
        ({"contract": "tijdelijk"}, {small}),
        ({"contract": "freelance"}, {large}),
        ({"remote": "remote", "contract": "vast", "salaris": "salaris", "hours": "24-32"}, {medium}),
    ]
    for indexed in (True, False):
        if not indexed:
            with store.connect() as con:
                con.execute("DELETE FROM meta WHERE key GLOB 'list:v*:*'")
        for filters, expected in tests:
            assert {row["id"] for row in store.list_jobs_page(20, list_filters=filters)} == expected
        profile.write_preferences({"hard_filters": {"hours_min": 8, "hours_max": 32}, "wishes": {"salary_min": 4000}})
        assert {row["id"] for row in store.list_jobs_page(20)} == {small, medium, unknown}
        profile.write_preferences({"hard_filters": {"hours_min": None, "hours_max": None}, "wishes": {"salary_min": None}})
    assert backfill_list_facts() == 5
    assert backfill_list_facts() == 0


def test_worker_backfill_and_ingestion_refresh_public_facts_and_counts_without_private_text():
    job = posting(1, "8 uur.")
    private = posting(2, "private unique phrase 8 uur", source=store.import_source())
    with store.connect() as con:
        con.execute("DELETE FROM meta WHERE key GLOB 'list:v*:*'")
    with tenancy.scope(None):
        assert backfill_list_facts() == 1
    assert source_overview() == ({"public": 1}, {"public": 0}, 2)
    posting(3, "x" * 500)
    assert source_overview() == ({"public": 2}, {"public": 50}, 3)
    assert store.full_text_share_by_source(501) == {"public": 0}
    assert posting(1, "Remote " * 80, "32 uur", source="second") == job
    assert source_overview() == ({"public": 1, "second": 1}, {"public": 100, "second": 100}, 3)
    assert [row["id"] for row in store.list_jobs_page(10, list_filters={"hours": "tot24"})] == [private]
    assert [row["id"] for row in store.list_jobs_page(10, list_filters={"remote": "remote"})] == [job]
    with tenancy.scope({"id": "reader"}):
        assert source_overview()[2] == 2
        assert not store.list_jobs_page(10, list_filters={"hours": "tot24"})
    with store.connect() as con:
        cache = con.execute("SELECT key,value FROM meta WHERE key GLOB 'list:v*:*'").fetchall()
        assert len(cache) == 2
        assert not any(key.endswith(f":{private}") or "private unique phrase" in value for key, value in cache)
        con.execute("DELETE FROM jobs WHERE id=?", (job,))
    backfill_list_facts()
    assert source_overview() == ({"public": 1}, {"public": 100}, 2)
    with store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM meta WHERE key GLOB 'list:v*:*'").fetchone()[0] == 1


def test_return_visit_counts_and_picks_share_one_deduplicated_query(monkeypatch):
    posting(1, "Test")
    posting(2, "Test")
    queries = []
    original = catalogue.connect

    def trace():
        con = original()
        con.set_trace_callback(queries.append)
        return con

    monkeypatch.setattr(catalogue, "connect", trace)
    picks, count = today.new_matches(1, "2000-01-01")
    assert len(picks) == 1 and count == 2
    assert sum("ROW_NUMBER() OVER" in query for query in queries) == 1


def test_projected_and_raw_travel_counts_match_for_all_modes_and_exceptions():
    home = onboarding.proposed_home("Amsterdam", 45, ["ov"])
    profile.write_preferences({"home": home})
    for i, extra in enumerate(({}, {"auto": True}, {"remote": True}, {"transit_min": None})):
        job = posting(i, "Test")
        key = store.travel_key(signals._home_key(geo.home()), store.get_job(job))
        travel = {"transit_min": 50, "car_min": 30, "ebike_min": 15, "fiets_min": 45, **extra}
        store.set_job_travel(job, key, json.dumps(travel))
    reaches = [onboarding.proposed_home("Amsterdam", 30, [mode]) for mode in ("fiets", "ebike", "ov", "auto")]
    with catalogue.selection(reuse=True) as selected:
        assert selected.reach_counts(reaches) == store.reach_counts(reaches) == [3, 4, 3, 4]
        for reach in reaches:
            assert selected.status_counts(reach) == store.job_status_counts(reach=reach)
            assert [r["id"] for r in selected.page(10, within_travel=reach)] == [
                r["id"] for r in store.list_jobs_page(10, within_travel=reach)
            ]


def test_request_pool_commits_rolls_back_and_never_reuses_closed_or_active_handles():
    with request_connections():
        with store.connect() as first:
            first.execute("INSERT INTO meta VALUES('first','1')")
            with store.connect() as nested:
                assert nested is not first
                assert not nested.execute("SELECT 1 FROM meta WHERE key='first'").fetchone()
        with pytest.raises(RuntimeError), store.connect() as failed:
            failed.execute("INSERT INTO meta VALUES('second','2')")
            raise RuntimeError("cancelled")
        with closing(store.connect()) as explicit, explicit:
            assert explicit.execute("SELECT value FROM meta WHERE key='first'").fetchone()[0] == "1"
            assert not explicit.execute("SELECT 1 FROM meta WHERE key='second'").fetchone()
        with store.connect() as active:
            assert active is not explicit
            active.execute("PRAGMA busy_timeout=50")
        with store.connect() as resumed:
            assert resumed is active
            assert resumed.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        with request_connections(), store.connect() as other:
            assert active is not other
        with ThreadPoolExecutor(max_workers=1) as pool:
            def worker():
                with store.connect() as background:
                    return background is active and background.execute("SELECT 1").fetchone()[0]
            assert pool.submit(copy_context().run, worker).result() == 1
        for _ in range(2):
            with catalogue.selection(reuse=True) as selected:
                assert not selected.page(10)
    with pytest.raises(sqlite3.ProgrammingError):
        active.execute("SELECT 1")


def test_request_connection_budgets(client, monkeypatch):
    job = posting(1, "Test")
    connect = sqlite3.connect
    calls = []

    def tracked(*args, **kwargs):
        calls.append(True)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracked)
    for path in ("/jobs", "/", f"/jobs/{job}"):
        calls.clear()
        assert client.get(path).status_code == 200
        assert 1 <= len(calls) <= 3, (path, len(calls))
    calls.clear()
    assert client.get("/static/app.css").status_code == 200
    assert not calls


def test_startup_source_and_usage_indexes_cover_the_actual_queries(monkeypatch):
    from app.store import ingestion, usage

    with store.connect() as con:
        con.execute("DROP INDEX jobs_source_seen")
        con.execute("DROP INDEX usage_log_created")
    store.init_db()
    store.init_db()
    with store.connect() as con:
        con.executemany("INSERT INTO usage_log(kind,created_at,owner) VALUES('sample',?,?)",
                        ((f"2020-01-{i % 28 + 1:02}", f"user-{i % 500}") for i in range(5000)))
        con.execute("ANALYZE")

    traced = []

    def tracing():
        con = store.connect()
        con.set_trace_callback(traced.append)
        return con

    monkeypatch.setattr(ingestion, "connect", tracing)
    monkeypatch.setattr(usage, "connect", tracing)
    ingestion.source_urls_seen_longest_ago("synthetic", 10)
    usage.usage_today_per_owner()
    with store.connect() as con:
        details = [row["detail"] for sql in traced if sql.startswith("SELECT")
                   for row in con.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("SEARCH jobs" in row and "jobs_source_seen" in row for row in details)
    assert any("SEARCH usage_log" in row and "usage_log_created" in row for row in details), details
