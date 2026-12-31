"""html listing source adapter."""

from __future__ import annotations

import re
import time

from bs4 import BeautifulSoup

from .. import store
from ..store.ingestion import legacy_extraction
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
from .jsonld import jsonld_company, jsonld_location, posting_data


def _scan_html_listing(client, source, entry, summary, limit_per_source=None) -> None:
    listing = source.get("listing_url") or (source["base_url"].rstrip("/") + source.get("path", ""))
    base = source["base_url"].rstrip("/")
    link_pattern = source["link_pattern"]
    pages = int(source.get("pages", 1))
    links: list[str] = []
    more = blank = gap = False  # more: there may be another page. gap: a blank page was not the end
    for page_number in range(1, pages + 1):
        url = listing.replace("{page}", str(page_number))
        response = client.get(url)
        if response.status_code >= 400:
            if page_number == 1:
                response.raise_for_status()
            more = True
            break
        listed = 0
        for href in re.findall(r'href="([^"]+)"', response.text):
            if not re.search(link_pattern, href):
                continue
            listed += 1
            if href.startswith("//"):  # the same scheme as the listing, on a host of its own
                href = base.split("//")[0] + href
            absolute = (
                href
                if href.startswith("http")
                else base + ("" if href.startswith("/") else "/") + href
            )
            if "&amp;" in absolute and not store.known_job_urls([absolute]):
                absolute = absolute.replace("&amp;", "&")  # as written in HTML; a known vacancy keeps its address
            if absolute not in links:
                links.append(absolute)
        # Only a page without vacancies after pages with them is the end. A page of repeats
        # (a site that ignores the page number) or no vacancy anywhere proves nothing.
        gap = gap or (blank and listed > 0)
        blank = blank or not listed
        more = bool(listed) or not links
        time.sleep(0.4)
    limit = limit_per_source or int(source.get("per_page", 30))
    slug_location = source.get("location_from_slug")
    for link in links[:limit]:
        if _skip_recent_detail(link, entry, summary):
            continue
        page = safe_detail_get(client, link, entry)
        if page is None or page.status_code >= 400:
            continue
        legacy = legacy_extraction(link)
        items = posting_data(page.text, link, legacy=legacy)
        if overview_instead(page, link) and not same_posting(items, page, link):
            continue  # a closed vacancy sent on to the list: that page may show another job's data
        title = company = location = ""
        if items:
            data = items[0]
            title = str(data.get("title") or "").strip()
            company = jsonld_company(data)
            if company.casefold() == str(source.get("site_name") or "").casefold():
                company = ""  # The board named itself instead of the employer.
            location, _lat, _lon = jsonld_location(data, legacy=legacy)
            description = best_description(strip_html(data.get("description"), legacy=legacy), page.text, legacy=legacy)
        else:
            soup = BeautifulSoup(page.text, "html.parser")
            heading = soup.find("h1")
            title = heading.get_text(" ", strip=True) if heading else ""
            description = page_text(page.text, legacy=legacy)
        if slug_location and not location:
            match = re.search(slug_location, link)
            if match:
                location = match.group(1).replace("-", " ").strip().title()
        if not location and source.get("default_location"):
            location = source["default_location"]
        if not company and source.get("company_from_host"):
            host = re.sub(r"^https?://", "", link).split("/")[0]
            host = re.sub(r"^(?:www\.)?(?:werkenbij\.?)?", "", host)
            label = host.split(".")[0].replace("-", " ").strip()
            if label and label not in {"vacatures", "www"}:
                company = label.title()
        if not company and source.get("default_company"):
            company = source["default_company"]
        if not title:
            continue
        job = make_job(
            source["id"], link, title, company=company, location=location, description=description,
            work_hours=items[0].get("workHours") if items else None,
        )
        _, created = store.upsert_job(job)
        _tally(entry, summary, created)
        time.sleep(0.4)
    finish_scan(source, entry, capped=len(links) > limit or ("{page}" in listing and (more or gap)))


scan = _scan_html_listing


KINDS = ("html-listing",)
