"""Partial searches, explicit closures, and rechecks after downtime."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_eures import FakeEures, _detail

from app import scheduler, store, tasks
from app.adapters import eures, getro, jsonld
from app.adapters.common import DETAIL_FAILURE_LIMIT, finish_scan, make_job, safe_detail_get
from app.store import ingestion, retention


def scan(adapter, client, source):
    entry = dict(items=0, new=0, updated=0)
    adapter.scan(client, source, entry, dict(new=0, updated=0))
    return entry


def old(source, url):
    job_id, _ = store.upsert_job(make_job(source, url, url, description="Details"))
    with store.connect() as con:
        con.execute("UPDATE jobs SET last_seen='2020-01-02T00:00:00+00:00' WHERE id=?", (job_id,))
    return job_id


def test_a_scan_cannot_expire_the_posting_it_saw_after_downtime():
    source = {"id": "test", "kind": "html-listing"}
    store.sync_sources([source])
    job = old("test", "https://example.test/seen")
    finish_scan(source, {"started_at": "2020-01-01T00:00:00+00:00"})
    assert job in {row["id"] for row in store.list_jobs()}
    assert job in {row["id"] for row in store.list_jobs_for_matching()}
    assert retention.retain()["expired_jobs"] == 0


@pytest.mark.parametrize("adapter", [getro, eures])
def test_rotate_old_jobs_within_budget_expire_only_proven_closures(adapter, monkeypatch):
    monkeypatch.setattr(getro.time, "sleep", lambda _: None)
    base = "https://example.test"
    source = {
        "id": "test",
        "kind": adapter.KINDS[0],
        "recheck": 1,
        "detail_cap": 1,
        "base_url": base,
    }
    store.sync_sources([source])

    def url(key):
        return (
            eures.PORTAL.format(id=key) if adapter is eures else f"{base}/companies/co/jobs/{key}"
        )

    ids = {key: old("test", url(key)) for key in ["down", "open", "closed", "gone"]}
    asked = []

    class Site(FakeEures):
        def get(self, address, **kwargs):
            key = address.split("?")[0].split("/")[-1]
            if key != "jobs":
                asked.append(key)
            if key in ("down", "gone") or (key == "closed" and adapter is eures):
                return httpx.Response({"down": 503, "gone": 410, "closed": 404}[key])
            if adapter is eures:
                return httpx.Response(200, json=_detail("Actief", "Delft"))
            job = {"title": "Baan", "status": "closed" if key == "closed" else "active"}
            jobs = {"total": 0} if key == "jobs" else {"currentJob": job}
            page = json.dumps({"props": {"pageProps": {"initialState": {"jobs": jobs}}}})
            return httpx.Response(
                200,
                request=httpx.Request("GET", address),
                text=f'<script id="__NEXT_DATA__" type="application/json">{page}</script>',
            )

    site = Site([], {})
    for _ in range(4):
        before = len(asked)
        scan(adapter, site, source)
        assert len(asked) <= before + 1
    assert set(asked) == set(ids)
    assert store.list_sources()[0]["last_status"] == "partial"
    for read in (store.list_jobs, store.list_jobs_for_matching):
        assert {j["id"] for j in read()} == {ids["down"], ids["open"]}
    assert store.get_job(ids["open"])["last_seen"] > "2020-01-03"
    assert retention.retain()["expired_jobs"] == 2
    store.update_job_status(ids["closed"], "saved")
    assert ids["closed"] in {j["id"] for j in store.list_jobs()}
    store.upsert_job(make_job("test", url("gone"), "Terug"))
    assert ids["gone"] in {j["id"] for j in store.list_jobs()}
    assert retention.retain()["expired_jobs"] == 0


def test_eures_retries_bad_json_and_ignores_stale_duplicates():
    source = {"id": "eures", "kind": "eures-json"}
    store.sync_sources([source, {"id": "other", "kind": "html-listing"}])
    own = "https://example.test/earlier"
    old("other", own)
    store.update_source_status("other", "ok")
    site = FakeEures([{"id": "a"}], {"a": _detail("Planner", "Delft", own)})

    class Broken(FakeEures):
        def get(self, url, **kwargs):
            return httpx.Response(200, text="unreadable")

    assert scan(eures, Broken(site.items, {}), source)["details_skipped"] == 1
    assert scan(eures, site, source)["new"] == 1


def test_malformed_overdue_detail_cannot_monopolize_the_next_scan():
    source = {"id": "eures", "kind": "eures-json", "detail_cap": 1}
    store.sync_sources([source])
    for key in ["down", "open"]:
        old("eures", eures.PORTAL.format(id=key))

    class Broken(FakeEures):
        def get(self, url, **kwargs):
            return httpx.Response(200, text="unreadable")

    assert scan(eures, Broken([], {}), source)["details_skipped"] == 1
    site = FakeEures([], {"open": _detail("Planner", "Delft")})
    assert scan(eures, site, source)["updated"] == 1


@pytest.mark.parametrize("status", [403, 503])
def test_failure_limit_reports_http_status_even_without_original_request(status):
    class Site:
        def get(self, url):
            return httpx.Response(status)

    entry = {}
    url = "https://example.test/paused"
    with pytest.raises(httpx.HTTPStatusError) as failed:
        for _ in range(4 * DETAIL_FAILURE_LIMIT):
            safe_detail_get(Site(), url, entry)
    assert failed.value.response.status_code == status
    assert failed.value.request.url == url


def test_eures_page_checks_history_in_bulk(monkeypatch):
    source = {"id": "eures", "kind": "eures-json"}
    store.sync_sources([source])
    original, calls = ingestion.connect, []

    def connection():
        calls.append(True)
        return original()

    monkeypatch.setattr(ingestion, "connect", connection)
    site = FakeEures([{"id": str(i), "creationDate": 1} for i in range(50)], {})
    assert scan(eures, site, source)["too_old"] == 50
    assert not site.asked and len(calls) <= 4


def test_child_and_detail_caps_eventually_cover_stable_sitemap_tails(monkeypatch):
    monkeypatch.setattr(jsonld.time, "sleep", lambda _: None)
    source = {
        "id": "test",
        "sitemap_url": "https://example.test/index",
        "child_limit": 1,
        "per_page": 1,
    }
    store.sync_sources([source])
    asked = set()

    def handler(request):
        path = request.url.path
        if path == "/index":
            return httpx.Response(
                200,
                text="<sitemapindex><loc>https://example.test/a</loc><loc>https://example.test/b</loc></sitemapindex>",
            )
        if path in ("/a", "/b"):
            return httpx.Response(
                200, text="".join(f"<loc>https://example.test{path}/{i}</loc>" for i in range(2))
            )
        asked.add(path)
        return httpx.Response(200, text="No posting")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for _ in range(4):
            assert scan(jsonld, client, source)["capped"]
    assert asked == {"/a/0", "/a/1", "/b/0", "/b/1"}


def test_due_scan_coalesces_into_one_followup(monkeypatch):
    monkeypatch.setenv("SCAN_TIMES", "07:30,17:30")
    now = datetime(2026, 10, 20, 20, tzinfo=UTC)
    store.meta_set("scheduler_last_fire", (now - timedelta(days=1)).isoformat())
    tasks.enqueue("scan", owner=None, dedupe_key="scan")
    running = tasks.claim_next()
    assert scheduler.run_due(now)
    assert scheduler.run_due(now) is None
    tasks.finish(running["id"])
    assert tasks.open_count() == 1


@pytest.mark.parametrize("cap", [1, 3])
def test_broken_fresh_detail_cannot_starve_other_results_or_count_as_success(cap):
    source = {"id": "eures", "kind": "eures-json", "detail_cap": cap}
    store.sync_sources([source])
    site = FakeEures(
        [{"id": "bad"}, {"id": "good"}], {"bad": {}, "good": _detail("Planner", "Delft")}
    )
    first = scan(eures, site, source)
    assert first["details_skipped"] == 1
    assert first["new"] == (cap > 1)
    if cap == 1:
        assert scan(eures, site, source)["new"] == 1
    site.details["bad"] = _detail("Gerepareerd", "Delft")
    assert scan(eures, site, source)["new"] == 1


def test_disabled_source_cannot_suppress_an_active_eures_equivalent():
    source = {"id": "eures", "kind": "eures-json"}
    other = {"id": "other", "kind": "html-listing"}
    store.sync_sources([source, other])
    store.save_source_config(other)
    own = "https://example.test/earlier"
    store.upsert_job(make_job("other", own, "Planner"))
    from app.store.sources import set_source_config_enabled

    site = FakeEures([{"id": "one"}], {"one": _detail("Planner", "Delft", own)})
    assert scan(eures, site, source)["new"] == 0
    assert set_source_config_enabled("other", False)
    assert scan(eures, site, source)["new"] == 1
