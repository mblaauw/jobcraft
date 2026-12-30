"""EURES, the European job portal: vacancies in the Netherlands, most of them from werk.nl.

Proof of concept for own use: EURES's terms keep its search API for partner organisations.
Each new vacancy is read from its own detail endpoint for the full text, the town and the
employer's own page. A vacancy whose own page another source already brought in is
skipped, so the same job does not show twice. robots.txt asks 10 seconds between requests,
so a round reads a capped number of new vacancies; vacancies read before stay current
while the search still lists them.

The search's "newest first" and its publication period go by the last change, and werk.nl
touches its whole stock every night, so the top of the list is mostly old vacancies. A
round therefore walks its pages first and spends the reads on the vacancies created most
recently, rotating a clipped queue to avoid starvation. Older vacancies
only use the reserved recheck allowance. The search serves at most the first
10,000 results (200 pages of 50); asking past that is an error."""

from __future__ import annotations

import time

import httpx

from .. import store
from ..source_http import STOPPING
from ..store.ingestion import (
    checked_detail,
    legacy_extraction,
    listed_details,
    sitemap_offset,
    skip_live_equivalent,
)
from .common import _tally, finish_scan, make_job, safe_detail_get, strip_html

API = "https://europa.eu/eures/api/jv-searchengine/public"
PORTAL = "https://europa.eu/eures/portal/jv-se/jv-details/{id}?lang=nl"
KNOWN_FOR = 30 * 86400  # a vacancy read within this time is only marked as still listed
MAX_AGE_DAYS = 21  # older vacancies are not read: few are still open, and they crowd out new ones
STILL_LISTED = 365 * 86400  # one read that long ago is kept current while the search lists it
MAX_RESULTS = 10_000  # the search answers 400 "Too many results" past this
SCHEDULES = {"fulltime": "Fulltime", "parttime": "Parttime", "flextime": "Flexibel"}


def search_body(source: dict, page: int) -> dict:
    return {
        "resultsPerPage": int(source.get("per_page", 50)),
        "page": page,
        "sortSearch": "MOST_RECENT",
        "keywords": [],
        "publicationPeriod": source.get("period", "LAST_THREE_DAYS"),
        "occupationUris": [],
        "skillUris": [],
        "requiredExperienceCodes": [],
        "positionScheduleCodes": [],
        "sectorCodes": [],
        "educationAndQualificationLevelCodes": [],
        "positionOfferingCodes": [],
        "locationCodes": source.get("location_codes", ["nl"]),
        "euresFlagCodes": [],
        "otherBenefitsCodes": [],
        "requiredLanguages": [],
        "minNumberPost": None,
        "sessionId": "jobcraft",
    }


def posting(detail: dict, *, legacy: bool = False) -> dict | None:
    """Title, text, town, hours and the employer's own page from a detail answer."""
    profiles = detail.get("jvProfiles") if isinstance(detail, dict) else None
    if not isinstance(profiles, dict):
        raise ValueError("Geen vacaturegegevens")
    profile = profiles.get("nl") or next(iter(profiles.values()), None)
    if not isinstance(profile, dict) or not isinstance(profile.get("title"), str) or not profile["title"].strip():
        raise ValueError("Geen functietitel")
    towns = [
        (place.get("cityName") or "").strip().title()
        for place in profile.get("locations") or []
        if (place.get("countryCode") or "").lower() == "nl"
    ]
    if profile.get("locations") and not any(towns):
        return None  # listed in the Netherlands, but the vacancy itself is elsewhere
    pages = [
        web.get("uri")
        for contact in profile.get("personContacts") or []
        for web in (contact.get("communications") or {}).get("webProfiles") or []
        if (web.get("uri") or "").startswith("http")
    ]
    created = detail.get("creationDate")
    return {
        "title": profile["title"].strip(),
        "description": strip_html(profile.get("description") or "", legacy=legacy),
        "location": ", ".join(dict.fromkeys(town for town in towns if town)),
        "hours": " · ".join(SCHEDULES[code] for code in profile.get("positionScheduleCodes") or [] if code in SCHEDULES),
        "posted_at": time.strftime("%Y-%m-%d", time.gmtime(created / 1000)) if isinstance(created, int) else "",
        "own_page": pages[0] if pages else "",
    }


def _scan_eures(client, source, entry, summary, limit_per_source=None) -> None:
    budget = limit_per_source or int(source.get("detail_cap", 300))
    oldest_ms = (time.time() - float(source.get("max_age_days", MAX_AGE_DAYS)) * 86400) * 1000
    fresh: dict[str, float] = {}  # id -> creation time, for the vacancies worth a read
    per_page = min(max(1, int(source.get("per_page", 50))), MAX_RESULTS)
    last_page = min(int(source.get("pages", 20)), MAX_RESULTS // per_page)  # pages 0 pauses the search
    for page in range(1, last_page + 1):
        try:
            response = client.post_json(f"{API}/jv-search/search", search_body(source, page))
            response.raise_for_status()
        except httpx.HTTPError:
            if page == 1 or STOPPING.is_set():
                raise
            # Half an hour of paging is not thrown away over one late page: read what was found.
            entry["capped"] = True
            entry["reason"] = f"Zoeken stopte op pagina {page} van {last_page}"
            break
        items = response.json().get("jvs") or []
        if not items:
            break
        ages = {}
        for item in items:
            created = item.get("creationDate")
            old = isinstance(created, int | float) and created < oldest_ms
            ages[PORTAL.format(id=item["id"])] = STILL_LISTED if old else KNOWN_FOR
        recent, seen = listed_details(ages)
        for item in items:
            url = PORTAL.format(id=item["id"])
            if url in seen:
                _tally(entry, summary, False)
            elif ages[url] == STILL_LISTED:
                entry["too_old"] = entry.get("too_old", 0) + 1
            elif url not in recent:
                created = item.get("creationDate")
                fresh.setdefault(item["id"], created if isinstance(created, int | float) else 0)
    else:
        entry["capped"] = True
    # A search window covers recent changes only. Reserve part of the existing
    # allowance to verify overdue postings rather than guessing from absence.
    entry["capped"] = True
    if not last_page or budget <= 0:
        finish_scan(source, entry)
        return
    allowance = min(budget, max(1, budget // 10))
    if budget == 1 and fresh:
        allowance = sitemap_offset(source["id"] + ":rechecks", 2, 1)
    overdue = store.source_urls_seen_longest_ago(source["id"], allowance, overdue=True) if allowance else []
    prefix, suffix = PORTAL.split("{id}")
    checks = [url[len(prefix):-len(suffix)] for url in overdue if url.startswith(prefix) and url.endswith(suffix)]
    room = budget - len(checks)
    newest = sorted(fresh, key=fresh.__getitem__, reverse=True)
    # When a page of malformed postings fills the cap, don't let it block
    # every later page. Successful reads leave the candidate list anyway.
    if len(newest) > room and room:
        offset = sitemap_offset(source["id"] + ":fresh", len(newest), room)
        newest = newest[offset:] + newest[:offset]
    for job_id in dict.fromkeys([*checks, *newest[:room]]):
        url = PORTAL.format(id=job_id)
        if url in overdue:
            # Even a decoding error or an interrupted read should yield the next slot.
            checked_detail(source["id"], url)
        answer = safe_detail_get(client, f"{API}/jv/id/{job_id}?requestLang=nl", entry, remember=False)
        if answer is None or answer.status_code >= 400:
            if answer is not None and answer.status_code in (404, 410):
                checked_detail(source["id"], url, closed=True)
            continue
        legacy = legacy_extraction(url)
        try:
            found = posting(answer.json(), legacy=legacy)
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            entry["details_skipped"] = entry.get("details_skipped", 0) + 1
            continue
        if found and found["own_page"] and skip_live_equivalent(url, found["own_page"]):
            continue
        if found is None:
            store.record_detail_fetch(url)
            continue
        job = make_job(
            source["id"],
            url,
            found["title"],
            location=found["location"],
            hours=found["hours"],
            description=found["description"],
            posted_at=found["posted_at"],
        )
        _, created = store.upsert_job(job, fetched=True)
        _tally(entry, summary, created)
    finish_scan(source, entry)


scan = _scan_eures


KINDS = ("eures-json",)
