"""common source adapter."""

from __future__ import annotations

import hashlib
import re
from html import unescape
from html.entities import html5
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from .. import geo, store
from ..scoring import wishes
from ..store.ingestion import current_extraction, legacy_extraction


def finish_scan(source: dict, entry: dict, *, capped: bool = False) -> None:
    """A clipped listing is useful but cannot prove a previously seen job is gone."""
    if capped:
        entry["capped"] = True
    store.update_source_status(source["id"], "partial" if entry.get("capped") else "ok", entry.get("started_at"))


def detail_get(client, url: str, **kwargs):
    response = client.get(url, **kwargs)
    if response.status_code == 200:
        store.record_detail_fetch(url)
    return response


DETAIL_FAILURE_LIMIT = 5


def overview_instead(page, url: str) -> bool:
    """A closed vacancy often redirects to the list above it. That page's heading is not a vacancy title."""
    try:
        asked, got = urlsplit(url), urlsplit(str(page.url))
    except RuntimeError:  # a response built without a request
        return False
    here, there = asked.path.rstrip("/"), got.path.rstrip("/")
    if (asked.hostname or "").removeprefix("www.") != (got.hostname or "").removeprefix("www."):
        return False
    last = there.rsplit("/", 1)[-1]
    name, moved = last.lower(), here.lower() != there.lower()  # letter case only counts for the older rule below
    # "/vacature/planner-12" sent on to "/vacatures", or "/vacature?id=12" to "/vacature": a list under its own name.
    # With a query the address landed on may still be the vacancy ("/vacatures?id=12"): then the rule below decides.
    if not got.query and (name in _LIST_PAGES if moved else asked.query and name in (*_LIST_PAGES, "vacature")):
        return True
    # "/vacature/123/planner" sent on to "/vacature/123" is the same vacancy under a shorter address.
    return here != there and f"{here}/".startswith(f"{there}/") and not re.search(r"\d", last)


_LIST_PAGES = {"vacatures", "vacancies", "jobs", "banen", "careers", "werken-bij"}  # never one vacancy's own address


def posting_address(value: object) -> str:
    """A fragment or a JSON-LD blank node identifies an object, not a page."""
    if isinstance(value, dict):
        return posting_address(value.get("@id")) or posting_address(value.get("url"))
    address = value.strip() if isinstance(value, str) else ""
    return "" if address.startswith(("#", "_:")) else address


def names_page(value: object, url: str) -> bool:
    address = posting_address(value)
    if not address:
        return False
    try:
        candidate = urldefrag(urljoin(url, address)).url
        return candidate.rstrip("/") == urldefrag(url).url.rstrip("/")
    except ValueError:
        return False


def same_posting(items: list[dict], page, url: str) -> bool:
    """The one posting on the page names the address that was asked for: the vacancy itself, not a list.
    The address landed on proves nothing: a list page may put its own address in the posting it features."""
    return len(items) == 1 and any(names_page(items[0].get(key), url) for key in ("url", "@id"))


def safe_detail_get(client, url: str, entry: dict, *, remember: bool = True):
    """One unreachable or robots-disallowed page skips that vacancy, not the whole source.

    Repeated failures still fail the source: a partial scan must not mark every
    unseen vacancy as expired. Only failures that say something about the source
    count: a page that redirects to itself is that page's defect, and on a re-scan,
    where the pages fetched recently are skipped, a handful of such pages would
    otherwise be the only fetches and fail a healthy source (Unique, 2026-11-07).
    """
    try:
        response = detail_get(client, url) if remember else client.get(url)
    except httpx.InvalidURL:  # one malformed link on a site is that link's defect, not the source's
        entry["details_skipped"] = entry.get("details_skipped", 0) + 1
        return None
    except httpx.HTTPError as exc:
        entry["details_skipped"] = entry.get("details_skipped", 0) + 1
        # A site that asks not to be crawled is an answer, not a failing source;
        # a redirect loop is one broken page.
        if str(exc).startswith("Robots policy disallows") or isinstance(exc, httpx.TooManyRedirects):
            return None
        entry["failure_streak"] = entry.get("failure_streak", 0) + 1
        if entry["failure_streak"] >= DETAIL_FAILURE_LIMIT:
            raise
        return None
    if response.status_code in (401, 403) and not entry.get("items"):
        # Nothing read yet and page after page is closed to us: the site refuses the scan.
        # A longer run than for a site that is down, since a few closed pages can head a healthy round.
        entry["details_skipped"] = entry.get("details_skipped", 0) + 1
        entry["refused_streak"] = entry.get("refused_streak", 0) + 1
        if entry["refused_streak"] >= 4 * DETAIL_FAILURE_LIMIT:
            raise httpx.HTTPStatusError(
                f"{entry['refused_streak']} pagina's achter elkaar gaven HTTP {response.status_code}",
                request=httpx.Request("GET", url),
                response=response,
            )
        return response
    entry.pop("refused_streak", None)
    if response.status_code == 429 or response.status_code >= 500:
        # The site is rate-limiting or down. Each such answer already cost the client's own
        # retries and pauses; going on would hold the one scan slot for hours and bring nothing.
        entry["details_skipped"] = entry.get("details_skipped", 0) + 1
        entry["failure_streak"] = entry.get("failure_streak", 0) + 1
        if entry["failure_streak"] >= DETAIL_FAILURE_LIMIT:
            raise httpx.HTTPStatusError(
                f"{DETAIL_FAILURE_LIMIT} pagina's achter elkaar gaven HTTP {response.status_code}",
                request=httpx.Request("GET", url),
                response=response,
            )
        return response
    entry["failure_streak"] = 0
    return response


def _skip_recent_detail(url: str, entry: dict, summary: dict) -> bool:
    if not url:
        return False
    if store.touch_recent_detail(url):
        _tally(entry, summary, False)
        return True
    # Read lately and left out (closed since): not read again yet, and not marked as seen.
    return store.read_and_left_out(url)




def _plain_text(soup: Tag, legacy: bool) -> str:
    if legacy or not soup.find("li"):
        return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    # Flatten inline formatting while retaining item boundaries for vacancy_text.
    for item in soup.find_all("li"):
        item.insert(0, "\x00•")
        item.append("\x00")
    parts = soup.get_text(" ", strip=True).split("\x00")
    return "\n".join(re.sub(r"\s+", " ", part).strip() for part in parts if part.strip())


def strip_html(value, *, legacy: bool = False) -> str:
    if isinstance(value, dict):
        value = value.get("rendered", "")
    if not isinstance(value, str):
        return ""
    return _plain_text(BeautifulSoup(value, "html.parser"), legacy)


def page_text(raw_html: str, limit: int = 20000, *, legacy: bool = False) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()
    return _plain_text(soup, legacy)[:limit].strip()


SHORT_SUMMARY = 400


def best_description(summary: str, raw_html: str, *, legacy: bool = False) -> str:
    """Structured data is sometimes only a one-line summary; the page then has the real text."""
    if len(summary) >= SHORT_SUMMARY:
        return summary
    full = page_text(raw_html, legacy=legacy)
    return full if len(full) > len(summary) else summary


def split_company(title: str, *, legacy: bool = False) -> tuple[str, str]:
    """Culturele Vacatures often prefixes 'Organisatie: Functie'."""
    if ": " in title:
        prefix, rest = title.split(": ", 1)
        if not legacy and prefix.strip().casefold() == "vacature" and rest.strip():
            return "", rest.strip()
        if 0 < len(prefix) <= 48 and rest.strip():
            return prefix.strip(), rest.strip()
    return "", title.strip()


def _source_hours(url: str, hours: str, description: str) -> str:
    """Record newly recognized variants in a form the existing filters understand."""
    text = str(hours or description or "")
    # Explicit fields can omit the unit. When absent, keep following the source's
    # weekly hours, including edits that switch back to a conventional notation.
    if hours and text[-1:].isdigit():
        text += " uur"
    if not re.search(r"\d\s*(?:uur|uren|hours|hrs?|[uh])\b", text, re.I):
        return hours
    parsed = wishes.hours_range(text, extended=True)
    if not parsed or (hours and parsed == wishes.hours_range(text)) or legacy_extraction(url):
        return hours
    low, high = parsed
    return (f"{low:g}-{high:g} uur" if low != high else f"{low:g} uur").replace(".", ",")


def decode_entities(text: str) -> str:
    """One remaining HTML layer in plain feed text. Leave literal &copycat etc. alone."""
    return re.sub(r"&(?:#[0-9]{1,8}|#[xX][0-9a-fA-F]{1,8}|[a-zA-Z][a-zA-Z0-9]{1,31});",
                  lambda m: unescape(m[0]) if m[0][1] == "#" else html5.get(m[0][1:], m[0]), text)


def make_job(
    source_id: str,
    url: str,
    title: str,
    company: str = "",
    location: str = "",
    hours: str = "",
    description: str = "",
    posted_at: str = "",
    lat=None,
    lon=None,
    work_hours: object = None,
) -> dict:
    current = current_extraction(url)
    if current:
        description = decode_entities(description or "")
        hours = wishes.stated_week(work_hours) or hours
    return {
        "source_id": source_id,
        "url": url,
        "title": title.strip(),
        "company": (company or "").strip(),
        # Many boards leave the place out of their fields but state it in the text.
        "location": (location or "").strip() or geo.place_in_text(description, spellings=current),
        "hours": _source_hours(url, hours, description),
        "description": description or "",
        "posted_at": store.normalize_posted_at(posted_at),
        "lat": lat,
        "lon": lon,
        "content_hash": hashlib.sha256(f"{title}:{description}".encode()).hexdigest(),
    }


def _tally(entry: dict, summary: dict, created: bool) -> None:
    entry["items"] += 1
    entry["new" if created else "updated"] += 1
    summary["new" if created else "updated"] += 1
