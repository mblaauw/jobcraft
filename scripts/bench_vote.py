"""Reproducible, offline catalogue benchmark. Run one size per process for peak RSS."""

from __future__ import annotations

import argparse
import json
import os
import resource
import secrets
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def fixtures(size: int):
    from app.store.connection import now
    from app.store.schema import _search_text

    stamp = now()
    for i in range(size):
        place = ("Utrecht", "Rotterdam", "Amsterdam", "Groningen", "Onbekend")[i % 5]
        title, company = f"Planner {i}", f"Voorbeeld {i % 81}"
        text = f"Team {i} • € 4.500 per maand. " + "Je organiseert de planning en begeleidt het team. " * 44
        yield ("bench", f"https://example.test/{i}", title, company, place, "24 uur" if i % 4 else "40 uur",
               text, stamp, stamp, stamp, str(i), _search_text(title, company, text))


def measure(size: int, repeat: int, *, route: bool = False) -> dict:
    from bs4 import BeautifulSoup
    from fastapi.testclient import TestClient

    from app import auth, config, main, onboarding, profile, ranking, store, tenancy

    report = {"jobs": size, "samples": repeat}

    def timed(label, call, times=repeat):
        elapsed = []
        for _ in range(times):
            before = time.perf_counter()
            result = call()
            elapsed.append(1000 * (time.perf_counter() - before))
        report[label + "_ms"] = round(statistics.median(elapsed), 1)
        return result

    def csrf(response):
        response.raise_for_status()
        return BeautifulSoup(response.text, "html.parser").select_one('input[name="_csrf"]')["value"]

    store.init_db()
    auth.init_auth()
    with tenancy.scope({"id": tenancy.LEGACY_ID, "username": "fixture"}):
        profile.ensure_dirs()
        profile.write_profile("## Over mij\nPlanner", "bench")
        prefs = profile.write_preferences({
            "home": onboarding.proposed_home("Amsterdam", 45, ["ov"]),
            "hard_filters": {"hours_min": 24, "hours_max": 32}, "wishes": {"salary_min": 3500},
        })
        store.meta_set("start_finished_at", "fixture")
        client = TestClient(main.app)
        login = client.post("/login", data={"username": config.APP_USER, "password": config.APP_PASSWORD,
                                            "_csrf": csrf(client.get("/login"))}, follow_redirects=False)
        assert login.status_code == 303
        with store.connect() as con:
            con.executemany("INSERT INTO jobs(source_id,url,title,company,location,hours,description,posted_at,"
                            "first_seen,last_seen,content_hash,search_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", fixtures(size))
        report["travel_rows"] = timed("travel", ranking.refresh_travel, 1)
        client.headers["x-csrf-token"] = csrf(client.get("/jobs"))
        timed("list", lambda: client.get("/jobs").raise_for_status())
        preview = {**prefs, "home": onboarding.proposed_home("Utrecht", 45, ["ov"])}
        report["matches"] = timed("preview", lambda: onboarding.catalogue_count(preview))
        if profile.read_preferences()["home"] != prefs["home"]:
            raise RuntimeError("preview changed home")
        report["web_rank_rows"] = timed("web_rank", lambda: ranking.rerank_all(limit=store.WEB_WALK_LIMIT), 1)
        scale = 1024**2 if sys.platform == "darwin" else 1024
        report["web_peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
        report["full_rank_rows"] = timed("full_rank", lambda: ranking.rerank_all(route=route), 1)
        if route:
            report["routed_rows"] = sum(json.loads(store.meta_get("route_counts")).values())
        store.set_job_vote(1, 1)
        timed("vote", lambda: ranking.after_vote(1))
        client.close()
    report["peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=1000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--route", action="store_true", help="Include the worker routing pass and route history")
    args = parser.parse_args()
    if args.jobs < 1 or args.repeat < 1:
        parser.error("Use positive counts")
    with tempfile.TemporaryDirectory(prefix="jobcraft-bench-") as root:
        os.environ.update(APP_DATA_DIR=root + "/data", APP_RUNTIME_DIR=root + "/run", APP_SEED_DIR=root + "/seed",
                          APP_USER="fixture", APP_PASSWORD=secrets.token_urlsafe(24), APP_SKIP_LLM="1",
                          RUNWARE_API_KEY="", SYSTEMONE_API_KEY="", LLM_API_KEY="", LLM_BASE_URL="",
                          EMBED_MODEL="0", SCAN_TIMES="", SMTP_HOST="")
        print(json.dumps(measure(args.jobs, args.repeat, route=args.route)))


if __name__ == "__main__":
    main()
