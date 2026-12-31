"""List sorting must stay local to the read request and spill on large catalogues."""

import pytest

from app import store
from app.store import catalogue
from app.store.connection import request_connections
from tests.test_jobs_page import add_job


def _mode(con):
    return con.execute("PRAGMA temp_store").fetchone()[0]


def test_shortlist_can_spill_above_the_memory_budget_without_changing_results(monkeypatch):
    first = add_job("Klantadviseur", rank=90)
    second = add_job("Zakelijk adviseur", rank=60)
    with request_connections():
        with store.connect() as con:
            initial = _mode(con)
        with catalogue.selection(reuse=True) as selected:
            assert selected.con is con
            assert _mode(con) == 2
            assert [row["id"] for row in selected.page(10)] == [first, second]
        with store.connect() as reused:
            assert reused is con and _mode(con) == initial
            assert not con.execute("SELECT 1 FROM sqlite_temp_master").fetchone()

        monkeypatch.setattr(catalogue, "MEMORY_SORT_LIMIT", 1)
        with catalogue.selection(reuse=True) as selected:
            assert _mode(selected.con) == initial
            assert [row["id"] for row in selected.page(10)] == [first, second]


def test_selection_preserves_existing_temp_tables():
    with request_connections():
        with store.connect() as con:
            con.execute("CREATE TEMP TABLE pending AS SELECT 42 AS value")
        with catalogue.selection(reuse=True) as selected:
            assert selected.con is con
            assert con.execute("SELECT value FROM pending").fetchone()[0] == 42
        with store.connect() as reused:
            assert reused.execute("SELECT value FROM pending").fetchone()[0] == 42


@pytest.mark.parametrize("mode", [0, 1, 2])
def test_aborted_read_restores_connection_and_removes_shortlist(mode):
    with store.connect() as con:
        con.execute(f"PRAGMA temp_store={mode}")
        with pytest.raises(RuntimeError, match="aborted"), catalogue._snapshot(con):
            assert _mode(con) == (mode or 2)
            con.execute("CREATE TEMP TABLE shortlist AS SELECT 'fixture'")
            raise RuntimeError("aborted")
        assert _mode(con) == mode
        assert not con.in_transaction
        assert not con.execute("SELECT 1 FROM sqlite_temp_master").fetchone()


def test_today_skips_copy_counts_but_keeps_the_same_representative_as_the_list(monkeypatch):
    from app import today

    ids = [
        store.upsert_job(
            {
                "title": "Planner",
                "company": "Atlas",
                "location": "Amsterdam",
                "description": "Plannen",
                "source_id": "test",
                "url": f"https://example.test/{i}",
                "content_hash": str(i),
            }
        )[0]
        for i in range(2)
    ]
    with catalogue.selection() as selected:
        (row,) = selected.page(10)
        assert row["id"] == ids[0] and row["dup_count"] == 2

    statements = []
    connect = catalogue.connect

    def trace():
        con = connect()
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(catalogue, "connect", trace)
    picks, count = today.new_matches(5, "2000-01-01")
    assert [row["id"] for row in picks] == [ids[0]] and count == 1
    assert not any("COUNT(*) OVER duplicates" in query for query in statements)
    store.set_job_vote(ids[1], 1)
    assert today.new_matches(5, "2000-01-01") == ([], 0)
    with catalogue.selection(reuse=True) as selected:
        (row,) = selected.page(10)
        assert row["id"] == ids[1] and row["dup_count"] == 2
        assert [link["url"] for link in row["alternatives"]] == ["https://example.test/0"]
