"""Employer registry: public Greenhouse, Recruitee, Lever, Personio, Homerun and Teamtailor boards.

Adding an employer is one line in `seeds/employers.yaml`. Greenhouse, Recruitee and Lever
return full vacancy text in one response. Personio's XML feed often leaves the text
out; its server-rendered job pages fill it in. Homerun and Teamtailor list their job
pages in a sitemap, and each page carries JobPosting JSON-LD. Job pages are fetched
a capped number per board per round, and not again within three days.
"""

from __future__ import annotations

import re
import time
from html import unescape
from pathlib import Path
from xml.etree import ElementTree

import httpx
import yaml

from .. import geo, store
from ..source_http import STOPPING
from ..store.ingestion import legacy_extraction
from .common import (
    SHORT_SUMMARY,
    _skip_recent_detail,
    _tally,
    best_description,
    finish_scan,
    make_job,
    overview_instead,
    safe_detail_get,
    same_posting,
    strip_html,
)
from .jsonld import _locs, expired_posting, jsonld_location, posting_data

EMPLOYERS_FILE = Path(__file__).resolve().parents[2] / "seeds" / "employers.yaml"
_NETHERLANDS = re.compile(r"\b(?:netherlands|nederland|the hague)\b|, ?NL\b|\bNL-", re.I)
_ELSEWHERE = re.compile(
    r"\b(?:germany|deutschland|belgium|france|spain|italy|ireland|poland|portugal|sweden|denmark|"
    r"austria|switzerland|united kingdom|usa|united states|canada|india|singapore|australia|slovakia|"
    r"czechia|czech republic|hungary|romania|greece|norway|finland|"
    # The same countries the way Dutch and German boards write them.
    r"duitsland|belgi[eë]|frankrijk|spanje|itali[eë]|ierland|zweden|denemarken|oostenrijk|"
    r"zwitserland|schweiz|verenigd koninkrijk|verenigde staten|noorwegen|hongarije|"
    r"roemeni[eë]|griekenland|tsjechi[eë]|slowakije|luxemburg|cura[cç]ao)\b",
    re.I,
)


def in_netherlands(location: str | None) -> bool:
    text = location or ""
    if _NETHERLANDS.search(text):
        return True
    return not _ELSEWHERE.search(text) and geo._find_place(text) in geo.CORE_PLACES


def dutch_office(office: str) -> bool:
    """An office on a single employer's board: any Dutch place counts, not only the big towns."""
    return in_netherlands(office) or (not _ELSEWHERE.search(office) and geo._find_place(office) is not None)


def load_employers(path: Path = EMPLOYERS_FILE) -> list[dict]:
    payload = yaml.safe_load(path.read_text()) or {}
    return [item for item in payload.get("employers") or [] if item.get("slug")]


def _greenhouse(client, employer: dict) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{employer['slug']}/jobs"
    response = client.get(url, params={"content": "true"})
    response.raise_for_status()
    jobs = []
    for item in response.json().get("jobs") or []:
        location = (item.get("location") or {}).get("name") or ""
        if in_netherlands(location):
            jobs.append(
                {
                    "url": item.get("absolute_url"),
                    "title": item.get("title"),
                    "location": location,
                    "description": strip_html(
                        unescape(item.get("content") or ""), legacy=legacy_extraction(item.get("absolute_url"))
                    ),
                    "posted_at": item.get("first_published") or item.get("updated_at") or "",
                }
            )
    return jobs


def _recruitee(client, employer: dict) -> list[dict]:
    response = client.get(f"https://{employer['slug']}.recruitee.com/api/offers/")
    response.raise_for_status()
    jobs = []
    for item in response.json().get("offers") or []:
        location = item.get("location") or item.get("city") or ""
        if in_netherlands(f"{location} {item.get('country') or ''}"):
            jobs.append(
                {
                    "url": item.get("careers_url"),
                    "title": item.get("title"),
                    "location": location,
                    "description": strip_html(
                        f"{item.get('description') or ''} {item.get('requirements') or ''}",
                        legacy=legacy_extraction(item.get("careers_url")),
                    ),
                    "posted_at": item.get("published_at") or item.get("created_at") or "",
                }
            )
    return jobs


def _lever(client, employer: dict) -> list[dict]:
    response = client.get(f"https://api.lever.co/v0/postings/{employer['slug']}", params={"mode": "json"})
    response.raise_for_status()
    jobs = []
    for item in response.json() or []:
        categories = item.get("categories") or {}
        places = categories.get("allLocations") or [categories.get("location") or ""]
        dutch = [place for place in places if place and dutch_office(place)]
        if not dutch and item.get("country") != "NL":
            continue
        legacy = legacy_extraction(item.get("hostedUrl"))
        sections = [f"{part.get('text') or ''}\n{strip_html(part.get('content') or '', legacy=legacy)}" for part in item.get("lists") or []]
        created = item.get("createdAt")
        jobs.append(
            {
                "url": item.get("hostedUrl"),
                "title": item.get("text"),
                "location": ", ".join(dutch) or categories.get("location") or "",
                "description": "\n\n".join(
                    part.strip() for part in (item.get("descriptionPlain"), *sections, item.get("additionalPlain")) if part
                ),
                "posted_at": time.strftime("%Y-%m-%d", time.gmtime(created / 1000)) if isinstance(created, int) else "",
                "hours": categories.get("commitment") or "",
            }
        )
    return jobs


PERSONIO_SCHEDULE = {"full-time": "Fulltime", "part-time": "Parttime", "full-or-part-time": "Fulltime of parttime"}
PERSONIO_CONTRACT = {
    "permanent": "vast",
    "temporary": "tijdelijk",
    "intern": "stage",
    "trainee": "traineeship",
    "freelance": "freelance",
    "working_student": "werkstudent",
}
DETAIL_CAP = 40


def _personio_hours(schedule: str, contract: str) -> str:
    parts = [PERSONIO_SCHEDULE.get(schedule, schedule), PERSONIO_CONTRACT.get(contract, contract)]
    return " · ".join(part for part in parts if part)


def _personio(client, employer: dict) -> list[dict]:
    # The tld in the registry line is the one that answers without a redirect, so a job's
    # URL stays the same from round to round.
    host = f"https://{employer['slug']}.jobs.personio.{employer.get('tld') or 'com'}"
    response = client.get(f"{host}/xml")
    response.raise_for_status()
    if b"<!DOCTYPE" in response.content[:2000]:
        raise ValueError("Personio feed with a DOCTYPE")  # no entity tricks from a feed
    jobs = []
    for item in ElementTree.fromstring(response.content).findall("position"):
        offices = [item.findtext("office") or "", *(office.text or "" for office in item.findall("additionalOffices/office"))]
        offices = [office.strip() for office in offices if office.strip()]
        if not any(dutch_office(office) for office in offices):
            continue
        url = f"{host}/job/{item.findtext('id')}" if item.findtext("id") else ""
        legacy = legacy_extraction(url)
        parts = item.findall("jobDescriptions/jobDescription")
        description = "\n\n".join(
            f"{part.findtext('name') or ''}\n{strip_html(part.findtext('value') or '', legacy=legacy)}".strip() for part in parts
        ).strip()
        jobs.append(
            {
                "url": url,
                "title": item.findtext("name"),
                "location": ", ".join(offices),
                "description": description,
                "posted_at": item.findtext("createdAt") or "",
                "hours": _personio_hours(item.findtext("schedule") or "", item.findtext("employmentType") or ""),
                "details": True,
            }
        )
    return jobs


def _sitemap_board(client, sitemap: str, job_url: str) -> list[dict]:
    """Boards whose sitemap lists the job pages and whose job pages carry JobPosting JSON-LD."""
    response = client.get(sitemap)
    response.raise_for_status()
    urls = _locs(response.text, postings=True)
    return [{"url": url, "page": True} for url in dict.fromkeys(urls) if re.search(job_url, url)]


def _homerun(client, employer: dict) -> list[dict]:
    host = f"https://{employer['slug']}.homerun.co"
    return _sitemap_board(client, f"{host}/sitemap.xml", rf"^{re.escape(host)}/[a-z0-9-]+$")


def _teamtailor(client, employer: dict) -> list[dict]:
    # Many employers run their Teamtailor board on their own domain ("host").
    host = employer.get("host") or f"https://{employer['slug']}.teamtailor.com"
    return _sitemap_board(client, f"{host}/sitemap.xml", rf"^{re.escape(host)}/jobs/\d+-[^/]+$")


SYSTEMS = {
    "greenhouse": _greenhouse,
    "recruitee": _recruitee,
    "lever": _lever,
    "personio": _personio,
    "homerun": _homerun,
    "teamtailor": _teamtailor,
}


def _from_page(client, item: dict, entry: dict, budget: list[int], source_id: str) -> dict | None:
    """A job known only by its URL: title, place and text from the page's JSON-LD."""
    if budget[0] <= 0:
        entry["capped"] = True
        return None
    budget[0] -= 1
    page = safe_detail_get(client, item["url"], entry)
    time.sleep(0.4)
    if page is None or page.status_code >= 400:
        return None
    legacy = legacy_extraction(item["url"])
    found = posting_data(page.text, item["url"], legacy=legacy)
    if overview_instead(page, item["url"]) and not same_posting(found, page, item["url"]):
        return None
    if not found or expired_posting(found, page, item["url"], source_id):
        return None  # nothing to read, or the employer says the posting is over
    data = found[0]
    location, lat, lon = jsonld_location(data, legacy=legacy)
    if location and not dutch_office(location):
        return None
    return item | {
        "title": str(data.get("title") or "").strip(),
        "location": location,
        "work_hours": data.get("workHours"),
        "lat": lat,
        "lon": lon,
        "description": best_description(strip_html(data.get("description"), legacy=legacy), page.text, legacy=legacy),
        "posted_at": str(data.get("datePosted") or ""),
    }


def _details(client, item: dict, entry: dict, summary: dict, budget: list[int]) -> str | None:
    """The job page's text when the feed had too little; None when a recent fetch made it known."""
    description = item.get("description") or ""
    if not item.get("details") or len(description) >= SHORT_SUMMARY:
        return description
    if _skip_recent_detail(item["url"], entry, summary):
        return None
    if budget[0] <= 0:
        return description  # the rest of a new board's pages follow in later rounds
    budget[0] -= 1
    page = safe_detail_get(client, item["url"], entry)
    time.sleep(0.4)
    if page is None or page.status_code >= 400:
        return description
    return best_description(description, page.text, legacy=legacy_extraction(item["url"]))


def _scan_ats(client, source, entry, summary, limit_per_source=None) -> None:
    employers = load_employers()
    problems: list[str] = []
    for employer in employers:
        reader = SYSTEMS.get(employer.get("system") or "")
        if reader is None:
            problems.append(employer["slug"])
            continue
        try:
            found = reader(client, employer)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:  # A removed board simply has no jobs.
                problems.append(employer["slug"])
            continue
        except Exception:
            # Also a maintenance page where XML or JSON was expected (ParseError, TypeError):
            # one odd board must not end the round for every employer after it.
            if STOPPING.is_set():
                raise
            problems.append(employer["slug"])
            continue
        if limit_per_source and len(found) > limit_per_source:
            entry["capped"] = True
        budget = [int(employer.get("detail_cap") or DETAIL_CAP)]
        entry["failure_streak"] = 0  # each board is judged on its own pages
        try:
            for item in found[: limit_per_source or len(found)]:
                if item.get("page"):
                    if not item["url"] or _skip_recent_detail(item["url"], entry, summary):
                        continue
                    detail = _from_page(client, item, entry, budget, source["id"])
                    if detail is None:
                        continue
                    item = detail
                if not item["url"] or not item["title"]:
                    continue
                description = _details(client, item, entry, summary, budget)
                if description is None:
                    continue
                job = make_job(
                    source["id"],
                    item["url"],
                    item["title"],
                    company=employer["name"],
                    location=item["location"],
                    hours=item.get("hours") or "",
                    work_hours=item.get("work_hours"),
                    description=description,
                    posted_at=str(item["posted_at"]),
                    lat=item.get("lat"),
                    lon=item.get("lon"),
                )
                _, created = store.upsert_job(job)
                _tally(entry, summary, created)
        except Exception:
            if STOPPING.is_set():
                raise
            problems.append(employer["slug"])  # its job pages kept failing; other boards go on
        time.sleep(0.5)
    if problems:
        entry["reason"] = ("Niet bereikbaar: " + ", ".join(problems))[:200]
        # Most boards down is a failed round. A few are not: their vacancies were not seen, so
        # they keep their last date and only expire if the board stays away for weeks, while
        # the other boards' closed vacancies no longer wait for a perfect round to expire.
        if len(problems) > len(employers) // 5:
            raise RuntimeError(entry["reason"])
    finish_scan(source, entry)


scan = _scan_ats


KINDS = ("ats-registry",)
