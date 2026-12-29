"""Offline 25k catalogue checks. Run with uv run python scripts/bench_catalogue.py --check."""

from __future__ import annotations

import argparse
import os
import secrets
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Warm median budgets from the catalogue issues, milliseconds.
BUDGETS = {
    "/jobs": 300,
    "/": 200,
    "/sources": 40,
    "/jobs?uren=tot24": 400,
    "/jobs?remote=remote&contract=vast&uren=24-32&salaris=salaris": 400,
}


def _fixtures(size):
    from app.store.connection import now
    from app.store.schema import _search_text

    stamp = now()
    for i in range(size):
        place = ("Utrecht", "Rotterdam", "Amsterdam", "Groningen", "Onbekend")[i % 5]
        title, company = f"Planner {i}", f"Voorbeeld {i % 81}"
        text = ("Hybride werken. Vast contract. Thuiswerken. " if i % 2 else "Op kantoor. ")
        text += ("24 uur. " if i % 4 else "40 uur. ") + f"Team {i} • € 4.500 per maand. "
        text += "Je organiseert de planning en begeleidt het team. " * 98
        yield ("bench", f"https://example.test/{i}", title, company, place, "",
               text, stamp, stamp, stamp, str(i), _search_text(title, company, text))


def measure(size: int, repeat: int) -> bool:
    from bs4 import BeautifulSoup
    from fastapi.testclient import TestClient

    from app import auth, config, main, onboarding, profile, ranking, store, tenancy, today
    from app.store.job_list_filters import backfill_list_facts

    store.init_db()
    auth.init_auth()
    passed = True
    with tenancy.scope({"id": tenancy.LEGACY_ID, "username": "fixture"}):
        profile.ensure_dirs()
        profile.write_profile("## Over mij\nPlanner", "bench")
        profile.write_preferences({
            "home": onboarding.proposed_home("Amsterdam", 45, ["ov"]),
            "hard_filters": {"hours_min": None, "hours_max": None}, "wishes": {"salary_min": None},
        })
        store.meta_set("start_finished_at", "fixture")
        client = TestClient(main.app)
        csrf = BeautifulSoup(client.get("/login").text, "html.parser").select_one('input[name="_csrf"]')["value"]
        login = client.post("/login", data={"username": config.APP_USER, "password": config.APP_PASSWORD,
                                            "_csrf": csrf}, follow_redirects=False)
        assert login.status_code == 303
        with store.connect() as con:
            con.executemany("INSERT INTO jobs(source_id,url,title,company,location,hours,description,posted_at,"
                            "first_seen,last_seen,content_hash,search_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", _fixtures(size))
        ranking.refresh_travel()
        backfill_list_facts()
        previous = "2000-01-01T00:00:00+00:00"
        store.meta_set(today.VISIT_KEY, previous)
        connect = sqlite3.connect
        for path, target in BUDGETS.items():
            windows = connections = 0

            def trace(statement):
                nonlocal windows
                windows += statement.upper().count("ROW_NUMBER() OVER")

            def tracked(*args, **kwargs):
                nonlocal connections
                connections += 1
                con = connect(*args, **kwargs)
                con.set_trace_callback(trace)
                return con

            def load(path=path):
                response = client.get(path, follow_redirects=False)
                assert response.status_code == 200
                return response

            load()
            if path == "/":
                assert store.meta_get(today.VISIT_MARK_KEY) == previous
            samples = []
            for _ in range(repeat):
                start = time.perf_counter()
                load()
                samples.append(1000 * (time.perf_counter() - start))
            with patch.object(sqlite3, "connect", tracked):
                response = load()
            if path.startswith("/jobs"):
                assert "vacancy-row" in response.text
                assert windows == 1
            median = statistics.median(samples)
            print(f"{path} {median:.1f} ms (goal {target}) windows={windows} connections={connections}", flush=True)
            passed &= median < target
        client.close()
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=25000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--check", action="store_true", help="Exit nonzero on a latency regression")
    args = parser.parse_args()
    if args.jobs < 10 or args.repeat < 1:
        parser.error("Use at least ten postings and one timed request")
    with tempfile.TemporaryDirectory(prefix="jobcraft-catalogue-") as root:
        os.environ.update(APP_DATA_DIR=root + "/data", APP_RUNTIME_DIR=root + "/run", APP_SEED_DIR=root + "/seed",
                          APP_USER="fixture", APP_PASSWORD=secrets.token_urlsafe(24), APP_SKIP_LLM="1",
                          RUNWARE_API_KEY="", SYSTEMONE_API_KEY="", LLM_API_KEY="", LLM_BASE_URL="",
                          EMBED_MODEL="0", APP_ROLE="all", HF_HUB_OFFLINE="1", SCAN_TIMES="", SMTP_HOST="")
        print(f"{args.jobs} synthetic vacancies, median of {args.repeat} warm requests")
        if not measure(args.jobs, args.repeat) and args.check:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
