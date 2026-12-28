"""Reproducible, offline catalogue benchmark. Run one size per process for peak RSS."""

from __future__ import annotations

import argparse
import hashlib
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


TRACKS = (
    "Planner logistiek", "Hovenier groenonderhoud", "Financieel administrateur",
    "Verpleegkundige thuiszorg", "Data analist", "Docent techniek", "Servicemonteur",
    "Adviseur duurzaamheid", "Medewerker planning", "Onderzoeker waterbeheer",
)


def fixtures(size: int, *, mixed=False):
    from app.store.connection import now
    from app.store.schema import _search_text

    stamp = now()
    for i in range(size):
        place = ("Utrecht", "Rotterdam", "Amsterdam", "Groningen", "Onbekend")[i % 5]
        title, company = f"Planner {i}", f"Voorbeeld {i % 81}"
        text = f"Team {i} • € 4.500 per maand. " + "Je organiseert de planning en begeleidt het team. " * 44
        if mixed:
            track = TRACKS[i % len(TRACKS)]
            title = f"{track} {i}"
            text = f"Specialisme {track}. " + text
        yield ("bench", f"https://example.test/{i}", title, company, place, "24 uur" if i % 4 else "40 uur",
               text, stamp, stamp, stamp, str(i), _search_text(title, company, text))


def measure(size: int, repeat: int, *, route: bool = False, embeddings=False, labels=0) -> dict:
    from bs4 import BeautifulSoup
    from fastapi.testclient import TestClient

    from app import (
        auth,
        config,
        feedback,
        job_index,
        main,
        onboarding,
        profile,
        ranking,
        store,
        tasks,
        taste,
        tenancy,
    )

    report = {"jobs": size, "samples": repeat, "embeddings": embeddings, "labels": labels}
    scale = 1024**2 if sys.platform == "darwin" else 1024
    if embeddings and not job_index.model_available():
        raise RuntimeError("Embedding benchmark requires a local static model")

    def timed(label, call, times=repeat):
        elapsed = []
        for _ in range(times):
            before = time.perf_counter()
            result = call()
            elapsed.append(1000 * (time.perf_counter() - before))
        report[label + "_ms"] = round(statistics.median(elapsed), 1)
        if label == "vote_post":
            report["slowest_vote_post_ms"] = round(max(elapsed), 1)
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
            **({"tracks": [{"id": "planner", "name": "Planner", "keywords": ["planning", "team"]}]}
               if embeddings or labels else {}),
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
                            "first_seen,last_seen,content_hash,search_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", fixtures(size, mixed=bool(labels)))
            if labels:
                con.executemany("INSERT INTO job_states(owner,job_id,vote) VALUES('legacy',?,?)",
                                ((i + 2, 1 if i % 2 else -1) for i in range(labels)))
        if embeddings or labels:
            timed("frequency", feedback.refresh_document_frequency, 1)
            feedback.rebuild()
        if embeddings:
            report["embedded_rows"] = timed("build_index", job_index.refresh, 1)
            if report["embedded_rows"] != size:
                raise RuntimeError("Incomplete index")
            if timed("unchanged_index", job_index.refresh, 1):
                raise RuntimeError("Unchanged index was recomputed")
            report["index_peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
            ids, matrix = job_index.load()
            wish = timed("build_wish", lambda: taste.wish_vector(prefs), 1)
            if len(ids) != size or wish is None or matrix.shape[1] != len(wish):
                raise RuntimeError("Incomplete embedding inputs")
            report["dimensions"] = len(wish)
            report["model_child_peak_mib"] = round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / scale, 1)
            # The web process must reuse the persisted vectors without invoking a model.
            os.environ["APP_ROLE"] = "web"
            if taste.wish_vector(prefs) is None:
                raise RuntimeError("Missing web wish")
        report["travel_rows"] = timed("travel", ranking.refresh_travel, 1)
        client.headers["x-csrf-token"] = csrf(client.get("/jobs"))
        timed("list", lambda: client.get("/jobs").raise_for_status())
        preview = {**prefs, "home": onboarding.proposed_home("Utrecht", 45, ["ov"])}
        report["matches"] = timed("preview", lambda: onboarding.catalogue_count(preview))
        if profile.read_preferences()["home"] != prefs["home"]:
            raise RuntimeError("preview changed home")
        report["web_rank_rows"] = timed("web_rank", lambda: ranking.rerank_all(limit=store.WEB_WALK_LIMIT), 1)
        report["web_peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
        report["full_rank_rows"] = timed("full_rank", lambda: ranking.rerank_all(route=route), 1)
        if route:
            report["routed_rows"] = sum(json.loads(store.meta_get("route_counts")).values())
        if embeddings and store.meta_get("rank_has_taste") != "1":
            raise RuntimeError("Ranker did not use the index")
        store.set_job_vote(1, 1)
        timed("vote", lambda: ranking.after_vote(1))
        changes = iter(["down", "up"] * repeat)

        def post_vote():
            response = client.post("/jobs/1/vote", data={"vote": next(changes)}, follow_redirects=False)
            if response.status_code != 303:
                raise RuntimeError("Vote request failed")

        timed("vote_post", post_vote)

        def check_vote():
            job = store.get_job(1)
            vote = 1 if repeat % 2 == 0 else -1
            if job["vote"] != vote or (job["rank_score"] < 80 if vote > 0 else job["rank_score"] > 10):
                raise RuntimeError("Vote or score did not persist")

        check_vote()
        owner = tenancy.user_id()
        rerank = tasks.latest("rerank", owner=owner)
        if tasks.open_count() != 1 or not rerank or rerank["status"] != "queued":
            raise RuntimeError("Expected one queued rerank")
        report["before_worker_peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
        os.environ["APP_ROLE"] = "worker"
        timed("vote_worker", lambda: tasks.run_one(resolve_owner=lambda user: {"id": user}), 1)
        if tasks.open_count() or tasks.get(rerank["id"], owner=owner)["status"] != "done":
            raise RuntimeError("Vote did not reach a completed rerank")
        report["worker_routes"] = sum(json.loads(store.meta_get("route_counts")).values())
        check_vote()
        if report["worker_routes"] != report["full_rank_rows"]:
            raise RuntimeError("Incomplete worker rerank")
        ranks = hashlib.sha256()
        with store.connect() as con:
            for row in con.execute("SELECT job_id,rank_score FROM job_states WHERE owner=? ORDER BY job_id", (owner,)):
                ranks.update(f"{row[0]}={row[1]}\n".encode())
            history = hashlib.sha256()
            for row in con.execute("SELECT job_id,value FROM job_events WHERE owner=? AND kind='route' ORDER BY id", (owner,)):
                history.update(f"{row[0]}={row[1]}\n".encode())
        report["final_ranks"] = ranks.hexdigest()
        report["route_history"] = history.hexdigest()
        report["top_wait"] = ranking.top_wait()
        client.close()
    report["peak_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 1)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=1000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--route", action="store_true", help="Include the worker routing pass and route history")
    parser.add_argument("--model", type=Path, help="Enable embeddings with this offline model2vec directory")
    parser.add_argument("--labels", type=int, default=0, help="Historical judgements before the first vote")
    args = parser.parse_args()
    if args.model and not (args.model / "model.safetensors").is_file():
        parser.error("Provide a local model2vec directory")
    if not 0 <= args.labels < args.jobs:
        parser.error("Leave one unlabelled job for the vote")
    if args.jobs < 1 or args.repeat < 1:
        parser.error("Use positive counts")
    with tempfile.TemporaryDirectory(prefix="jobcraft-bench-") as root:
        os.environ.update(APP_DATA_DIR=root + "/data", APP_RUNTIME_DIR=root + "/run", APP_SEED_DIR=root + "/seed",
                          APP_USER="fixture", APP_PASSWORD=secrets.token_urlsafe(24), APP_SKIP_LLM="1",
                          RUNWARE_API_KEY="", SYSTEMONE_API_KEY="", LLM_API_KEY="", LLM_BASE_URL="",
                          EMBED_MODEL=str(args.model.resolve()) if args.model else "0",
                          APP_ROLE="all", HF_HUB_OFFLINE="1", SCAN_TIMES="", SMTP_HOST="")
        print(json.dumps(measure(args.jobs, args.repeat, route=args.route, embeddings=bool(args.model), labels=args.labels)))


if __name__ == "__main__":
    main()
