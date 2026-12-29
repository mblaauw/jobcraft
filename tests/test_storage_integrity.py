"""Profile consistency, counters and the application event-loop boundary."""

import ast
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import config, profile, store, tenancy, web_helpers


def test_database_only_profile_and_failed_history_write():
    store.set_profile("from database")
    assert profile.profile_exists()
    assert web_helpers._profile_meta()["updated"]
    assert profile.read_profile() == "from database"
    with store.connect() as con:
        con.execute("CREATE TRIGGER fail_edit BEFORE UPDATE ON profiles BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    with pytest.raises(sqlite3.IntegrityError):
        profile.write_profile("never committed", "edit")
    assert profile.read_profile() == "from database"
    assert store.list_profile_versions() == []
    assert not config.user_path(profile.PROFILE_FILE).exists()


def test_concurrent_event_counts_are_atomic():
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(tenancy.capture(store.count_event), ["concurrent"] * 80))
    assert store.meta_get("counter:concurrent") == "80"


def test_database_backed_routers_run_outside_the_event_loop():
    for path in Path("app/routers").glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef):
                assert not node.decorator_list, (path, node.name)


def test_personal_setting_groups_cannot_partially_write_shared_settings():
    with pytest.raises(ValueError):
        store.save_personal_settings({"doc_stories": "changed", "scan_status": "running"})
    assert store.meta_get("doc_stories") is None
