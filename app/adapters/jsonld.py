"""jsonld source adapter."""
from __future__ import annotations

import json
import re
import time
from contextlib import suppress
from datetime import datetime
from html import unescape
from urllib.parse import urldefrag, urljoin
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from .. import store
from ..store.ingestion import checked_detail, current_extraction, legacy_extraction, sitemap_offset
from .common import (
    _skip_recent_detail,
    _tally,
    best_description,
    finish_scan,
    make_job,
    overview_instead,
    page_text,
    safe_detail_get,
    same_posting,
    strip_html,
)


def _decode_fields(node: dict) -> dict:
    """Decode entities after JSON parsing. HTML descriptions go to BeautifulSoup."""
    for key, value in node.items():
        if isinstance(value, str) and key != "description":
            node[key] = unescape(value)
    return node


def jsonld_jobs(raw_html: str, url: str = "", *, legacy: bool = False, lenient: bool = False) -> list[dict]:
    """All schema.org JobPosting objects on a page (handles @graph and arrays).

    lenient: also accept a raw line break inside a text after a strict parse found nothing."""
    found: list[dict] = []
    for block in re.findall(
        r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", raw_html, re.S | re.I
    ):
        try:
            node = json.loads(unescape(block)) if legacy else json.loads(block, object_hook=_decode_fields, strict=not lenient)
        except ValueError:
            if legacy:
                continue
            # Some sites entity-encode even JSON field delimiters.
            try:
                node = json.loads(unescape(block), strict=not lenient)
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
        found.sort(key=lambda item: _matches_page(item, url), reverse=True)
    return found



def posting_data(raw_html: str, url: str, *, legacy: bool, stored_url: str = "") -> list[dict]:
    """Strict first so malformed related postings cannot displace an existing selection.
    Before v3 only boards without an HTML fallback tried a second parse.
    """
    items = jsonld_jobs(raw_html, url, legacy=legacy)
    if not items and not legacy and current_extraction(stored_url or url):
        items = jsonld_jobs(raw_html, url, lenient=True)
    return items


def _matches_page(item: dict, url: str) -> bool:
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
    if isinstance(geo, dict) and "latitude" in geo and "longitude" in geo:
        try:
            lat = float(geo["latitude"])
            lon = float(geo["longitude"])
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


def _window(items: list[str], key: str, limit: int, step: int, entry: dict) -> list[str]:
    """Rotate before slicing. Each child window progresses independently."""
    items = list(dict.fromkeys(items))
    if len(items) > limit:
        entry["capped"] = True
    if 0 < step < len(items):
        offset = sitemap_offset(key, len(items), step)
        items = items[offset:] + items[:offset]
    return items[:max(0, limit)]


def _scan_sitemap_jsonld(client, source, entry, summary, limit_per_source=None) -> None:
    response = client.get(source["sitemap_url"])
    response.raise_for_status()
    index = "<sitemapindex" in response.text
    urls = _locs(response.text, postings=not index)
    window = source["id"]
    if index:
        child_pattern = source.get("child_pattern") or r".*"
        children = [url for url in urls if re.search(child_pattern, url)]
        urls = []
        child_limit = int(source.get("child_limit", 4))
        children = _window(children, window + ":children", child_limit, child_limit, entry)
        if children:
            window += ":" + children[0]
        for child in children:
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
    selected = _window(selected, window, limit, min(budget or limit, limit), entry)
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
        if overview_instead(page, url) and not same_posting(items, page, url):
            continue  # a closed vacancy sent on to the list: that page may show another job's data
        # On sitemap boards the redirect guard has always run before lenient parsing.
        if not items and not legacy and (not source.get("html_fallback") or current_extraction(url)):
            items = jsonld_jobs(page.text, url, lenient=True)
        posting: dict | None
        if items:
            data = items[0]
            if expired_posting(items, page, url, source["id"]):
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
            work_hours=items[0].get("workHours") if items else None,
            lat=lat,
            lon=lon,
        )
        _, created = store.upsert_job(job)
        _tally(entry, summary, created)
    finish_scan(source, entry)



_END_DATE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}-\d{4}")  # year first or day first; nothing else is trusted


def _closed(valid_through) -> bool:
    """The posting's own end date has passed: the day as written and, for a time with a zone, also that
    day in the Netherlands (midnight there is often written as 23:00 UTC the day before). It counts
    through its end; a placeholder such as 0001-01-01 or 9999-12-31 is no end date. In doubt: open."""
    text = valid_through.strip() if isinstance(valid_through, str) else ""
    end = store.parse_job_date(text) if _END_DATE.match(text) else None
    if not end or not 2000 <= end.year < 9999:  # 9999 is "never": moving it to another zone would overflow
        return False
    local = ZoneInfo("Europe/Amsterdam")
    today = datetime.now(local).date()
    try:
        written = datetime.fromisoformat(text)
    except ValueError:  # day-first dates have no time zone
        return end.date() < today
    if written.tzinfo is not None and end.astimezone(local).date() >= today:
        return False
    return written.date() < today


def expired_posting(items: list[dict], page, url: str, source_id: str) -> bool:
    """A capped feed can retire an old vacancy only with evidence for this exact URL."""
    posting = items[0]
    if not _closed(posting.get("validThrough")):
        return False
    # A featured vacancy may name the surrounding page as mainEntityOfPage.
    identity = posting.get("url") or posting.get("@id") or posting.get("mainEntityOfPage")
    direct = False
    if not identity and len(items) == 1:
        with suppress(RuntimeError):  # an offline response may not have a request URL
            direct = str(page.url).rstrip("/") == url.rstrip("/")
    if direct or _matches_page({"url": identity}, url):
        checked_detail(source_id, url, closed=True)
    return True


scan = _scan_sitemap_jsonld


KINDS = ('sitemap-jsonld',)
