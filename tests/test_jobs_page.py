"""Jobs discovery contracts, isolated from personal data and provider calls."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import applications, auth, config, main, runtime, store, systemone, tenancy

_real_queue_depth = main.ranking.queue_depth  # before the fixture swaps it out


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(config, "APP_USER", "test")
    monkeypatch.setattr(config, "APP_PASSWORD", "test-password")
    store.init_db()
    auth.init_auth()
    monkeypatch.setattr(main.matching, "current_digest", lambda: "test")
    monkeypatch.setattr(main.ranking, "queue_depth", lambda digest, **kwargs: 0)
    monkeypatch.setattr(
        main.feedback,
        "load",
        lambda: {"counts": {"up": 2, "down": 1}, "liked_keywords": [], "disliked_keywords": []},
    )
    monkeypatch.setattr(main.feedback, "rebuild", lambda: None)
    monkeypatch.setattr(main.ranking, "rerank_all", lambda: None)
    monkeypatch.setattr(
        main.geo, "home", lambda: {"label": "Amsterdam", "lat": 52.37, "lon": 4.9, "bike_minutes": 30, "transit_minutes": 35}
    )
    monkeypatch.setattr(
        main.geo,
        "times",
        lambda location, *args, **kwargs: {"transit_min": 99, "ebike_min": 99, "car_min": 60}
        if location == "far"
        else {"transit_min": None, "located": True},
    )
    # No lifespan: don't start the LLM client or initialise personal files.
    client = TestClient(main.app)
    token = BeautifulSoup(client.get("/login").text, "html.parser").select_one(
        'input[name="_csrf"]'
    )["value"]
    response = client.post(
        "/login",
        data={"username": "test", "password": "test-password", "_csrf": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    token = BeautifulSoup(client.get("/jobs").text, "html.parser").select_one(
        'input[name="_csrf"]'
    )["value"]
    client.headers["x-csrf-token"] = token
    yield client
    client.close()


def add_job(title="Groenmedewerker", location="unknown", date="2026-10-01", rank=61):
    job_id, _ = store.upsert_job(
        {
            "source_id": "test",
            "url": f"https://example.test/{title}",
            "title": title,
            "company": "Testbedrijf",
            "description": "Buiten werken",
            "location": location,
            "hours": "24 uur",
            "posted_at": date,
            "content_hash": title,
        }
    )
    store.set_rank_scores({job_id: rank})
    return job_id


def soup(response):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def test_cards_scores_and_collapsed_history(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job_id = add_job()
    store.meta_set("match_status", "done")
    store.meta_set(
        "match_summary", '{"matched": 6, "signals": 12, "remaining": 52, "cost_usd": 0.01}'
    )
    html = soup(client.get("/jobs"))
    assert html.select_one(f"article#job-{job_id}")
    score_box = html.select_one(".vacancy-score")
    assert "61" in score_box.get_text()
    assert "/100" in score_box.get_text()
    assert "mid" in score_box["class"]
    assert html.select_one(".vacancy-score-label").get_text() == "Matchscore"
    assert "% zeker" not in html.get_text()
    assert "Alle uitgebreide beoordelingen zijn bij" in html.select_one(".jobs-matching").get_text()
    assert "52" not in html.select_one(".jobs-matching").get_text()  # the old summary's count is not the queue
    assert not html.select("table")
    assert not html.select(".jobs-active-filters a")
    assert all(not detail.has_attr("open") for detail in html.select(".jobs-insights details"))
    assert html.select_one('script[src="/static/jobs.js"]')


def test_task_status_api_is_owner_scoped(client):
    from app import tasks

    with store.connect() as con:
        owner = con.execute("SELECT id FROM users WHERE username='test'").fetchone()["id"]
    task_id = tasks.enqueue("scan", owner=owner)
    response = client.get(f"/api/tasks/{task_id}")
    assert response.status_code == 200
    assert response.json()["kind"] == "scan"
    assert client.get("/api/tasks/999999").status_code == 404


def test_document_status_is_not_cleared_by_get(client):
    job_id = add_job()
    raw = '{"state":"done","kind":"resume","version":1,"finished_at":"2026-10-19T10:00:00+00:00"}'
    store.meta_set(f"doc_status:{job_id}", raw)
    assert client.get(f"/jobs/{job_id}").status_code == 200
    assert client.get(f"/jobs/{job_id}").status_code == 200
    assert store.meta_get(f"doc_status:{job_id}") == raw


def test_score_is_color_coded_without_implying_grade_certainty(client):
    job_id = add_job(rank=82)
    key = systemone.signals_key(store.get_job(job_id), "")
    store.update_job_signals(job_id, 82, '{"fit": 80, "confidence": 0.9}', key, 0.9)
    score_box = soup(client.get("/jobs")).select_one(".vacancy-score")
    assert "high" in score_box["class"]
    assert "82" in score_box.get_text()
    assert "90% zeker" not in score_box.get_text()


def test_job_detail_tolerates_partial_signal_payloads(client):
    job_id = add_job(rank=82)
    key = systemone.signals_key(store.get_job(job_id), "")
    store.update_job_signals(job_id, 82, '{"fit": 80, "confidence": 0.9}', key, 0.9)
    response = client.get(f"/jobs/{job_id}")
    assert response.status_code == 200
    html = soup(response)
    assert "Snelle beoordeling" in html.get_text()
    assert "Gewicht voor dit oordeel" not in html.get_text()


def test_status_tab_counts_match_travel_filtered_results(client):
    add_job(title="Dichtbij", location="unknown")
    add_job(title="Ver weg", location="far")
    html = soup(client.get("/jobs?within=1"))
    tabs = {
        tab["data-status"]: tab.get_text(" ", strip=True) for tab in html.select(".status-tabs a")
    }
    assert tabs[""] == "Alle 1"
    assert tabs["new"] == "Nieuw 1"
    assert "1 resultaat" in html.get_text()
    assert "1 buiten je reisbereik verborgen" in html.get_text()


def test_signal_tags_are_collapsed_below_the_results(client, monkeypatch):
    add_job()
    monkeypatch.setattr(
        main.feedback,
        "load",
        lambda: {
            "counts": {"up": 2, "down": 1},
            "liked_keywords": [{"keyword": "buiten"}],
            "disliked_keywords": [{"keyword": "sales"}],
        },
    )
    response = client.get("/jobs")
    html = soup(response)
    card = html.select_one(".jobs-signals")
    assert card is not None
    assert "2 interessant" in card.get_text()
    assert "1 minder passend" in card.get_text()
    assert card.select_one(".chip-ok").get_text() == "buiten"
    assert card.select_one(".chip-warn").get_text() == "sales"
    # Learned keywords are secondary: collapsed, below the list, never pushing results down.
    assert card.name == "details" and not card.has_attr("open")
    assert response.text.index("vacancy-list") < response.text.index("jobs-signals")
    assert not html.select(".jobs-insights .feedback-card")


def test_search_tabs_chips_and_sort_preserve_state(client):
    add_job()
    html = soup(client.get("/jobs?q=Groen&within=0&source=test&sort=newest&per_page=10"))
    for tab in html.select(".status-tabs a"):
        params = parse_qs(urlsplit(tab["href"]).query)
        assert params["q"] == ["Groen"]
        assert params["within"] == ["0"]
        assert params["source"] == ["test"]
        assert params["sort"] == ["newest"]
        assert params["per_page"] == ["10"]
    chips = html.select(".jobs-active-filters .chip")
    assert len(chips) == 3
    assert "q=Groen" not in chips[0]["href"]
    assert "within=1" in chips[2]["href"]
    assert not html.select_one('input[type="checkbox"][name="within"]').has_attr("checked")


def test_sort_and_travel_filter_apply_before_pagination(client):
    add_job("Older best", date="2026-09-01", rank=99)
    add_job("Newer", date="2026-10-01", rank=40)
    add_job("Far newest", location="far", date="2026-10-18", rank=100)
    html = soup(client.get("/jobs?sort=newest"))
    assert [el.get_text() for el in html.select(".vacancy-main h3")] == ["Newer", "Older best"]
    html = soup(client.get("/jobs?sort=rank&within=0"))
    assert [el.get_text() for el in html.select(".vacancy-main h3")] == [
        "Far newest",
        "Older best",
        "Newer",
    ]
    assert "3 resultaten" in html.get_text()


def test_no_hidden_500_row_ceiling(client):
    with store.connect() as con:
        con.executemany(
            "INSERT INTO jobs(url, title, location, rank_score, first_seen) VALUES (?,?,?,?,?)",
            [
                (f"https://example.test/{i}", f"Job {i}", "unknown", i, "2026-10-01")
                for i in range(520)
            ],
        )
    html = soup(client.get("/jobs?within=0&page=52&per_page=10"))
    assert "520 resultaten" in html.get_text()
    assert len(html.select(".vacancy-row")) == 10
    assert "Pagina 52 van 52" in html.select_one(".jobs-pager").get_text()


def test_newest_normalizes_feed_dates_and_falls_back_to_discovery(client):
    add_job("RFC latest", date="Sun, 18 Oct 2026 12:00:00 +0200")
    add_job("ISO older", date="2026-10-17T12:00:00Z")
    undated = add_job("Undated", date="")
    invalid = add_job("Invalid date", date="not a date")
    with store.connect() as con:
        con.execute("UPDATE jobs SET first_seen=? WHERE id=?", ("2026-10-19T10:00:00Z", undated))
        con.execute("UPDATE jobs SET first_seen=? WHERE id=?", ("2026-10-16T10:00:00Z", invalid))
    assert [row["title"] for row in store.list_jobs(2, sort="newest")] == ["Undated", "RFC latest"]
    html = soup(client.get("/jobs?sort=newest"))
    assert [el.get_text() for el in html.select(".vacancy-main h3")] == [
        "Undated",
        "RFC latest",
        "ISO older",
        "Invalid date",
    ]


def test_checkbox_duplicate_values_follow_checked_state(client):
    add_job("Far", location="far")
    html = soup(client.get("/jobs?within=0&within=1"))
    assert html.select_one('input[type="checkbox"][name="within"]').has_attr("checked")
    assert not html.select(".vacancy-row")
    assert len(soup(client.get("/jobs?within=0")).select(".vacancy-row")) == 1


@pytest.mark.parametrize(
    "action,payload", [("status", {"status": "saved"}), ("vote", {"vote": "up"})]
)
def test_actions_keep_filters_sort_page_and_anchor(client, action, payload):
    job_id = add_job()
    target = f"/jobs?q=groen&within=0&sort=newest&status=new&page=2#job-{job_id}"
    response = client.post(
        f"/jobs/{job_id}/{action}", data={**payload, "next": target}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == target
    job = store.get_job(job_id)
    assert job["status"] == "saved" if action == "status" else job["vote"] == 1


@pytest.mark.parametrize(
    "target",
    [
        "//example.com",
        "https://example.com",
        "/profile",
        "/\\example.com",
        "/jobs\nInjected",
        "http://[broken",
        " /jobs ",
    ],
)
def test_status_rejects_external_or_unrelated_return_urls(client, target):
    job_id = add_job()
    response = client.post(
        f"/jobs/{job_id}/status", data={"status": "saved", "next": target}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs"


def test_status_from_detail_stays_on_detail_and_unknown_job_is_404(client):
    job_id = add_job()
    response = client.post(
        f"/jobs/{job_id}/status",
        data={"status": "saved", "next": f"/jobs/{job_id}"},
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/jobs/{job_id}?gedaan=saved#acties"
    page = client.get(response.headers["location"]).text
    assert "Bewaard. Je vindt hem bij Sollicitaties" in page and 'value="applied"' in page and "Toch niet bewaren" in page
    client.post(f"/jobs/{job_id}/status", data={"status": "applied", "next": f"/jobs/{job_id}"})
    assert applications.details(job_id)["since"]["applied"]  # the board can count the days
    assert "Volg hem bij Sollicitaties" in client.get(f"/jobs/{job_id}").text
    assert client.post("/jobs/999/status", data={"status": "saved"}).status_code == 404


def test_voted_button_can_clear_vote(client):
    job_id = add_job()
    store.set_job_vote(job_id, 1)
    html = soup(client.get("/jobs"))
    assert html.select_one('button[aria-pressed="true"]')["value"] == "clear"
    response = client.post(f"/jobs/{job_id}/vote", data={"vote": "clear"}, follow_redirects=False)
    assert response.status_code == 303
    assert store.get_job(job_id)["vote"] == 0


def test_running_does_not_reload_the_page_and_errors_offer_recovery(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    store.meta_set("match_status", "running")
    html = soup(client.get("/jobs"))
    assert html.select_one('#jobs-progress[data-match-running="true"]')
    assert not html.select('meta[http-equiv="refresh"]')
    assert not html.select(".jobs-matching button")
    store.meta_set("match_status", "error: provider unavailable")
    html = soup(client.get("/jobs"))
    progress = html.select_one("#jobs-progress")
    assert "Opnieuw proberen" in progress.get_text()
    assert "provider unavailable" not in html.get_text()
    store.meta_set("match_status", "budget")
    html = soup(client.get("/jobs"))
    assert "morgen" in html.select_one("#jobs-progress").get_text()
    assert not html.select("#jobs-progress button")


def test_match_action_preserves_view_and_starts_only_once(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    target = "/jobs?q=groen&within=0&sort=newest"
    for _ in range(2):
        response = client.post("/jobs/match", data={"next": target}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == target
    with store.connect() as con:
        owner = con.execute("SELECT id FROM users WHERE username='test'").fetchone()["id"]
        rows = con.execute(
            "SELECT COUNT(*) FROM tasks WHERE kind='match' AND owner=?", (owner,)
        ).fetchone()[0]
    assert rows == 1


def test_match_history_records_completion_time_without_provider_calls(client, monkeypatch):
    monkeypatch.setattr(
        main.matching, "match_jobs", lambda manager: {"matched": 0, "signals": 0, "cost_usd": 0}
    )
    main._run_match()
    summary = json.loads(store.meta_get("match_summary"))
    assert summary["finished_at"].endswith("+00:00")
    assert store.meta_get("match_status") == "done"


def test_drawer_links_are_real_detail_urls_with_list_context(client):
    job_id = add_job()
    html = soup(client.get("/jobs?q=Groen&within=0&sort=newest&per_page=10"))
    assert html.select_one('dialog#job-drawer[aria-labelledby="job-drawer-title"]')
    assert html.select_one('script[src="/static/job-drawer.js"]')
    links = html.select(f"#job-{job_id} [data-job-link]")
    assert len(links) == 2
    for link in links:
        url = urlsplit(link["href"])
        assert url.path == f"/jobs/{job_id}"
        target = urlsplit(parse_qs(url.query)["return_to"][0])
        assert target.path == "/jobs"
        assert target.fragment == f"job-{job_id}"
        assert parse_qs(target.query)["q"] == ["Groen"]
        assert parse_qs(target.query)["sort"] == ["newest"]


def test_shared_detail_supports_drawer_and_full_page_return_context(client):
    job_id = add_job()
    target = f"/jobs?q=Groen&within=0&page=2#job-{job_id}"
    html = soup(client.get(f"/jobs/{job_id}", params={"return_to": target}))
    detail = html.select_one("[data-job-detail]")
    assert detail["data-job-id"] == str(job_id)
    assert detail["data-job-status"] == "new"
    assert detail["data-job-score"] == "61.0"
    assert html.select_one(".detail-back a")["href"] == target
    for field in detail.select('input[name="next"]'):
        url = urlsplit(field["value"])
        assert url.path == f"/jobs/{job_id}"
        assert parse_qs(url.query)["return_to"] == [target]
    assert len(detail.select("h1")) == 1
    assert len(html.select("main")) == 1


@pytest.mark.parametrize(
    "target", ["https://example.test", "//example.test", "/profile", "/jobs/123"]
)
def test_detail_back_link_rejects_unrelated_return_targets(client, target):
    job_id = add_job()
    html = soup(client.get(f"/jobs/{job_id}", params={"return_to": target}))
    assert html.select_one(".detail-back a")["href"] == "/jobs"


def test_document_post_retains_context_without_starting_a_second_generation(client, monkeypatch):
    job_id = add_job()
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    store.meta_set(f"doc_status:{job_id}", '{"state":"running","kind":"resume"}')
    target = f"/jobs/{job_id}?return_to=%2Fjobs%3Fq%3DGroen"
    response = client.post(
        f"/jobs/{job_id}/documents", data={"kind": "resume", "next": target}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == target + "#documenten"
    html = soup(client.get(response.headers["location"]))
    assert html.select_one('[data-job-detail][data-document-state="running"]')
    assert html.select_one('a[href$="/sollicitatie"]')


def test_document_requests_from_multiple_views_start_one_generation(client, monkeypatch):
    job_id = add_job()
    original_set = store.meta_set

    def slow_status_set(key, value):
        if key == f"doc_status:{job_id}":
            time.sleep(0.05)
        original_set(key, value)

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    monkeypatch.setattr(store, "meta_set", slow_status_set)
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(
            executor.map(
                lambda _: client.post(
                    f"/jobs/{job_id}/documents", data={"kind": "resume"}, follow_redirects=False
                ),
                range(4),
            )
        )
    assert all(response.status_code == 303 for response in responses)
    with store.connect() as con:
        owner = con.execute("SELECT id FROM users WHERE username='test'").fetchone()["id"]
        rows = con.execute(
            "SELECT COUNT(*) FROM tasks WHERE kind='document' AND owner=?", (owner,)
        ).fetchone()[0]
    assert rows == 1


def test_drawer_focus_targets_are_stable_across_document_refreshes(client):
    job_id = add_job()
    store.add_document(job_id, "resume", 1, "fixture/resume-v1.docx", "fixture/resume-v1.pdf", "{}")
    detail = soup(client.get(f"/jobs/{job_id}")).select_one("[data-job-detail]")
    assert all(
        element.get("id")
        for element in detail.select('a[href]:not(.detail-back a), button, select, [tabindex="0"]')
    )
    assert detail.select_one("#detail-text-title")
    assert detail.select_one("#detail-assessment-title")
    assert detail.select_one("#detail-documents-title")


def test_home_travel_settings_are_saved(client):
    from app import geo, profile

    response = client.post(
        "/profile/home",
        data={"place": "Den Bosch", "bike_minutes": "40", "bike_kind": "fiets", "transit_minutes": "0", "car_minutes": "2"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    home = profile.read_preferences()["home"]
    assert home["label"] == "'s-Hertogenbosch"
    assert (home["bike_minutes"], home["bike_kind"], home["transit_minutes"]) == (40, "fiets", 0)
    assert home["car_minutes"] == 5 and home["car_available"] is True  # at least five minutes
    assert home["lat"] != 0
    page = client.get("/profile?tab=zoek").text
    assert page.count('<option value="&#39;s-Hertogenbosch">') == 1 and 'name="car_minutes"' in page
    assert geo.reach_line(home) == "40 min fiets of 5 min auto"


def test_source_preference_toggle_is_saved(client):
    from app import sources

    sources.ensure_sources_file()
    source_id = sources.load_sources()[0]["id"]
    response = client.post(
        f"/sources/{source_id}/preference", data={"enabled": "0"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert store.list_user_sources()[source_id] is False


def test_unknown_place_accepts_manual_coordinates(client):
    from app import profile

    response = client.post(
        "/profile/home",
        data={
            "place": "Onbekend dorp",
            "lat": "52.1",
            "lon": "5.2",
            "bike_minutes": "30",
            "transit_minutes": "35",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    home = profile.read_preferences()["home"]
    assert (home["lat"], home["lon"]) == (52.1, 5.2)


@pytest.mark.parametrize(("lat", "lon"), [("nan", "5"), ("100", "5"), ("52", "inf"), ("52", "181")])
def test_home_rejects_nonfinite_or_out_of_range_coordinates(client, lat, lon):
    response = client.post("/profile/home", data={"place": "Unknown", "lat": lat, "lon": lon})
    assert response.status_code == 400


def test_search_finds_all_words_in_any_order_and_inside_compounds(client):
    add_job(title="Data analist")
    add_job(title="Wijkverpleegkundige")
    add_job(title="Analist financien")
    assert store.list_jobs_page(10, query_text="ANALIST data")[0]["title"] == "Data analist"
    assert len(store.list_jobs_page(10, query_text="analist data")) == 1
    assert store.list_jobs_page(10, query_text="verpleegkundige")[0]["title"] == "Wijkverpleegkundige"
    assert store.list_jobs_page(10, query_text="100%") == []
    assert store.list_jobs_page(10, query_text="dat_") == []


def test_the_reach_panel_tries_other_minutes_and_keeps_them_on_request(client):
    import json

    from app import profile

    near, far = add_job("Hovenier"), add_job("Boomverzorger", location="far")
    html = soup(client.get("/jobs"))
    assert not html.select_one("select[name=source]")  # sources are an admin matter
    panel = html.select_one(".reach")
    assert panel.select_one("[data-reach-count]").get_text() == "1"
    counts = json.loads(panel.select_one("#reach-minutes")["data-reach-counts"])
    assert counts["30"] == 1 and counts["105"] == 2  # the far one is 99 minutes away
    assert panel.select_one("#reach-minutes")["value"] == "30"
    assert [box["value"] for box in panel.select("input[name=met][checked]")] == ["ebike", "ov"]
    assert "Bewaar als mijn reisbereik" not in panel.get_text() and "Met 15 minuten meer komen er geen" in panel.get_text()
    # Untouched controls, sent along with a search, keep your own reach.
    base = panel.select_one("input[name=vanaf]")["value"]
    same = soup(client.get(f"/jobs?q=&met=&met=ebike&met=ov&reis=30&vanaf={base}"))
    assert "Bewaar als mijn reisbereik" not in same.get_text()
    wider = soup(client.get(f"/jobs?met=&met=ebike&met=ov&reis=105&vanaf={base}"))
    assert {f"job-{near}", f"job-{far}"} <= {row["id"] for row in wider.select("article.vacancy-row")}
    assert "Bewaar als mijn reisbereik" in wider.get_text() and "Ander reisbereik" in wider.select_one(".jobs-active-filters").get_text()
    for link in wider.select(".status-tabs a"):
        assert "reis=105" in link["href"] and "met=ebike%2Cov" in link["href"]
    chip = next(a for a in wider.select(".jobs-active-filters a.chip") if "Ander reisbereik" in a.get_text())
    assert "reis=" not in chip["href"] and "met=" not in chip["href"]
    saving = wider.select_one("form#reach-save")
    assert saving["action"] == "/jobs/reisbereik" and saving.select_one("input[name=_csrf]")
    response = client.post(
        "/jobs/reisbereik",
        data={"reis": "105", "met": "ebike,ov", "next": "/jobs?q=groen&reis=105&met=ebike%2Cov&vanaf=x", "_csrf": saving.select_one("input[name=_csrf]")["value"]},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"] == "/jobs?q=groen"
    home = profile.read_preferences()["home"]
    assert (home["bike_minutes"], home["bike_kind"], home["transit_minutes"], home["car_minutes"]) == (105, "ebike", 105, 0)
    # No ways of travelling at all: only work you need not travel to.
    none = soup(client.get(f"/jobs?met=&reis=60&vanaf={base}"))
    assert none.select_one("[data-reach-count]").get_text() == "1"  # the unknown place stays


def test_company_car_quick_filter_reads_the_travel_estimate(client, monkeypatch):
    from app import geo

    monkeypatch.setattr(
        geo, "times", lambda location, *args, **kwargs: {"transit_min": 99, "auto": "bedrijfsauto" in (kwargs.get("description") or "")}
    )
    car, other = add_job("Monteur", location="far"), add_job("Planner", location="far")
    with store.connect() as con:
        con.execute("UPDATE jobs SET description='Je krijgt een bedrijfsauto.' WHERE id=?", (car,))
    html = soup(client.get("/jobs?auto=1&within=0"))
    assert {row["id"] for row in html.select("article.vacancy-row")} == {f"job-{car}"}
    assert html.select_one("input[name=auto][checked]") and "Met bedrijfsauto" in html.select_one(".jobs-active-filters").get_text()
    # Far, but the car takes you there: it stays in the default list too.
    assert {row["id"] for row in soup(client.get("/jobs")).select("article.vacancy-row")} == {f"job-{car}"}
    assert other


def test_the_queue_is_told_as_what_still_gets_a_full_assessment(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    monkeypatch.setattr(main.ranking, "queue_depth", lambda digest, **kwargs: 133)
    assert "Nog 133 vacatures krijgen een uitgebreide beoordeling" in soup(client.get("/jobs")).select_one(".jobs-matching").get_text()
    monkeypatch.setattr(main.ranking, "queue_depth", lambda digest, **kwargs: 1)
    assert "Nog 1 vacature krijgt een uitgebreide beoordeling" in soup(client.get("/jobs")).select_one(".jobs-matching").get_text()


def test_the_page_never_counts_the_queue_itself_but_asks_the_worker(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    from app import ranking as ranking_module
    from app import tasks

    monkeypatch.setattr(main.ranking, "queue_depth", _real_queue_depth)
    monkeypatch.setattr(ranking_module, "routed", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a full pass in a request")))
    store.meta_set("queue_depth_digest", "an older digest")
    store.meta_set("queue_depth", "40")
    text = soup(client.get("/jobs")).select_one(".jobs-matching").get_text()
    assert "Nog 40 vacatures" in text  # the last count, not a 12-second recount
    assert tasks.latest("rerank", owner=tenancy.user_id(), key=f"rerank:{tenancy.user_id()}") is not None
    with store.connect() as con:
        con.execute("DELETE FROM user_meta WHERE key='queue_depth'")
    text = soup(client.get("/jobs")).select_one(".jobs-matching").get_text()
    assert "beoordeling" not in text  # nothing known yet: say nothing rather than "alles is bij"


def test_counting_jobs_in_one_pass_gives_the_same_numbers(client):
    first, second = add_job("Een"), add_job("Twee")
    store.update_job_match(first, 70, "{}", "x")
    store.update_job_status(second, "saved")
    counts = store.count_jobs()
    assert counts == {"total": 2, "new": 1, "matched": 1, "signaled": 0, "unmatched": 1}
    assert store.has_jobs()


def test_a_status_list_starts_from_the_status_index_and_stays_per_account(client):
    mine, theirs = add_job("Bewaard"), add_job("Van een ander")
    store.update_job_status(mine, "saved")
    with tenancy.scope({"id": "someone-else", "username": "x", "display_name": "x", "role": "user"}):
        store.update_job_status(theirs, "saved")
    assert [row["id"] for row in store.list_jobs(status="saved")] == [mine]
    with store.connect() as con:
        plan = " ".join(row[3] for row in con.execute(
            "EXPLAIN QUERY PLAN SELECT job_id FROM job_states WHERE owner=? AND status=? AND status != 'new'",
            (tenancy.user_id(), "saved"),
        ))
    assert "job_states_status" in plan
