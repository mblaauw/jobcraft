"""jsonld source adapter."""
from __future__ import annotations

import json
import re
import time
from contextlib import suppress
from datetime import date, datetime
from html import unescape
from urllib.parse import urldefrag, urljoin
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from .. import store
from ..store.ingestion import legacy_extraction, sitemap_offset
from .common import (
    _skip_recent_detail,
    _tally,
    best_description,
    finish_scan,
    make_job,
    page_text,
    safe_detail_get,
    strip_html,
)


def _decode_fields(node: dict) -> dict:
    """Decode entities after JSON parsing. HTML descriptions go to BeautifulSoup."""
    for key, value in node.items():
        if isinstance(value, str) and key != "description":
            node[key] = unescape(value)
    return node


def jsonld_jobs(raw_html: str, url: str = "", *, legacy: bool = False) -> list[dict]:
    """All schema.org JobPosting objects on a page (handles @graph and arrays)."""
    found: list[dict] = []
    for block in re.findall(
        r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", raw_html, re.S | re.I
    ):
        try:
            node = json.loads(unescape(block)) if legacy else json.loads(block, object_hook=_decode_fields)
        except ValueError:
            if legacy:
                continue
            # Some sites entity-encode even JSON field delimiters.
            try:
                node = json.loads(unescape(block))
            except ValueError:
                continue
        stack = [node]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                types = current.get("@type")
                types = types if isinstance(types, list) else [types]
                if "JobPosting" in [t for t in types if isinstance(t, str)]:
                    found.append(current)
                children = list(current.values())
                stack.extend(children if legacy else reversed(children))
            elif isinstance(current, list):
                stack.extend(current if legacy else reversed(current))
    if not legacy and url and len(found) > 1:
        # Keep document order as the fallback. A direct page match outranks related jobs.
        def matches_page(item: dict) -> bool:
            for field in ("url", "mainEntityOfPage", "@id"):
                address = item.get(field)
                if isinstance(address, dict):
                    address = address.get("@id") or address.get("url")
                if not isinstance(address, str) or not address or address.startswith("#"):
                    continue
                try:
                    candidate = urldefrag(urljoin(url, address)).url
                except ValueError:
                    continue
                if candidate.rstrip("/") == urldefrag(url).url.rstrip("/"):
                    return True
            return False

        found.sort(key=matches_page, reverse=True)
    return found



def jsonld_company(data: dict) -> str:
    org = data.get("hiringOrganization") or {}
    if isinstance(org, dict):
        return str(org.get("name") or "")
    return str(org or "")



def jsonld_location(data: dict, *, legacy: bool = False) -> tuple[str, float | None, float | None]:
    location = data.get("jobLocation")
    if isinstance(location, list):
        if not legacy:
            places = [jsonld_location({"jobLocation": item}) for item in location if isinstance(item, dict)]
            labels = list(dict.fromkeys(label for label, _, _ in places if label))
            if len(labels) > 1:
                return ", ".join(labels), None, None
            if labels:
                return next(place for place in places if place[0])
        location = location[0] if location else {}
    if not isinstance(location, dict):
        return "", None, None
    address = location.get("address") or {}
    if isinstance(address, str):  # schema.org allows plain text: "address": "Wognum"
        address = {"addressLocality": address.strip()}
    if not isinstance(address, dict):
        address = {}
    label = ", ".join(
        str(part) for part in (address.get("addressLocality"), address.get("addressRegion")) if part
    )
    if not legacy and address.get("addressLocality"):
        label = str(address["addressLocality"])
    geo = location.get("geo") or {}
    lat = lon = None
    if isinstance(geo, dict):
        try:
            lat = float(geo.get("latitude"))
            lon = float(geo.get("longitude"))
        except (TypeError, ValueError):
            lat = lon = None
    return label, lat, lon



def html_posting(raw_html: str, source: dict, *, legacy: bool = False) -> dict | None:
    """A page without JobPosting: h1 as title, the page text, and place or employer from the
    <title> when the source's `title_pattern` has named groups `place` and `company`."""
    soup = BeautifulSoup(raw_html, "html.parser")
    heading = soup.find("h1")
    title = heading.get_text(" ", strip=True) if heading else ""
    if not title:
        return None
    head = soup.title.get_text(" ", strip=True) if soup.title else ""
    match = re.search(source["title_pattern"], head) if source.get("title_pattern") else None
    found = match.groupdict() if match else {}
    return {
        "title": title,
        "company": (found.get("company") or "").strip() or source.get("default_company", ""),
        "location": (found.get("place") or "").strip(),
        "description": page_text(raw_html, legacy=legacy),
        "posted_at": "",
    }


def _locs(xml: str, *, postings: bool = False) -> list[str]:
    """Decode XML entities outside CDATA. Preserve old paid URL identities on rescans."""
    matches = re.findall(r"<loc>\s*(<!\[CDATA\[)?\s*([^<\]\s]+)", xml)
    known = set()
    if postings:
        escaped = [raw for cdata, raw in matches if not cdata and "&amp;" in raw]
        for offset in range(0, len(escaped), 500):
            known.update(store.known_job_urls(escaped[offset : offset + 500]))
    return [raw if cdata or raw in known else raw.replace("&amp;", "&") for cdata, raw in matches]


def _scan_sitemap_jsonld(client, source, entry, summary, limit_per_source=None) -> None:
    response = client.get(source["sitemap_url"])
    response.raise_for_status()
    index = "<sitemapindex" in response.text
    urls = _locs(response.text, postings=not index)
    if index:
        child_pattern = source.get("child_pattern") or r".*"
        children = [url for url in urls if re.search(child_pattern, url)]
        urls = []
        child_limit = int(source.get("child_limit", 4))
        if len(children) > child_limit:
            entry["capped"] = True
        for child in children[:child_limit]:
            try:
                child_response = client.get(child)
            except httpx.HTTPError:
                entry["capped"] = True
                continue  # the other parts of the sitemap are still read
            listed = _locs(child_response.text, postings=True) if child_response.status_code == 200 else []
            if not listed:
                entry["capped"] = True
            urls.extend(listed)
            time.sleep(0.4)
    if not urls:
        # A sitemap without a single <loc> is a maintenance or error page, not an empty board;
        # counting it as "nothing found" would hide that the round did not happen.
        raise RuntimeError("De sitemap gaf geen enkele URL (onderhoud of een andere opzet?)")
    pattern = source.get("url_pattern")
    selected = [url for url in urls if not pattern or re.search(pattern, url)]
    limit = limit_per_source or int(source.get("per_page", 40))
    # Big boards throttle a full round of thousands of pages: `detail_cap` spreads the
    # page reads over rounds (known pages are still marked as listed) and `delay` paces them.
    budget = int(source.get("detail_cap") or 0) or None
    pause = float(source.get("delay", 0.4))
    selected = list(dict.fromkeys(selected))
    if len(selected) > limit:
        entry["capped"] = True
        selected = selected[:max(0, limit)]
    if budget and 0 < budget < len(selected):
        offset = sitemap_offset(source["id"], len(selected), budget)
        selected = selected[offset:] + selected[:offset]
    for url in selected:
        if _skip_recent_detail(url, entry, summary):
            continue
        if budget is not None:
            if budget <= 0:
                entry["capped"] = True
                continue  # a later round reads it; the known pages after it are still marked
            budget -= 1
        page = safe_detail_get(client, url, entry)
        time.sleep(pause)
        if page is None or page.status_code >= 400:
            continue
        legacy = legacy_extraction(url)
        items = jsonld_jobs(page.text, url, legacy=legacy)
        if items:
            data = items[0]
            if _closed(data.get("validThrough")):
                continue  # the employer says it is over: an old page must not come in as a new vacancy
            location, lat, lon = jsonld_location(data, legacy=legacy)
            posting = {
                "title": str(data.get("title") or "").strip(),
                "company": jsonld_company(data),
                "location": location,
                "description": best_description(
                    strip_html(data.get("description"), legacy=legacy), page.text, legacy=legacy
                ),
                "posted_at": str(data.get("datePosted") or ""),
            }
        elif source.get("html_fallback"):  # boards that render vacancies without structured data
            posting, lat, lon = html_posting(page.text, source, legacy=legacy), None, None
        else:
            continue
        if not posting or not posting["title"]:
            continue
        job = make_job(
            source["id"],
            url,
            posting["title"],
            company=posting["company"],
            location=posting["location"] or source.get("default_location", ""),
            description=posting["description"],
            posted_at=posting["posted_at"],
            lat=lat,
            lon=lon,
        )
        _, created = store.upsert_job(job)
        _tally(entry, summary, created)
    finish_scan(source, entry)



_END_DATE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}-\d{4}")  # year first or day first; nothing else is trusted
_ZONE = re.compile(r"(?:Z|[+-]\d\d:?\d\d)$")


def _closed(valid_through) -> bool:
    """The posting's own end date has passed: the day as written and, for a time with a zone, also that
    day in the Netherlands (midnight there is often written as 23:00 UTC the day before). It counts
    through its end; a placeholder such as 0001-01-01 or 9999-12-31 is no end date. In doubt: open."""
    text = valid_through.strip() if isinstance(valid_through, str) else ""
    end = store.parse_job_date(text) if _END_DATE.match(text) else None
    if not end or not 2000 <= end.year < 9999:  # 9999 is "never": moving it to another zone would overflow
        return False
    local = ZoneInfo("Europe/Amsterdam")
    days = [end.astimezone(local).date()] if ":" in text and _ZONE.search(text) else []
    with suppress(ValueError):  # written day first: the parsed day decides
        days.append(date.fromisoformat(text[:10]))
    return max(days or [end.date()]) < datetime.now(local).date()


scan = _scan_sitemap_jsonld


KINDS = ('sitemap-jsonld',)
