"""Add one vacancy yourself: from a pasted link or pasted text. Private to the account.

The fetch runs on behalf of a logged-in user, so every hop is checked against private
network addresses, and a site's robots rules are respected: closed sites use pasted text.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from . import geo, store, tenancy
from .adapters.common import make_job, page_text, strip_html
from .adapters.jsonld import jsonld_company, jsonld_location, posting_data
from .source_http import USER_AGENT, landed_public
from .store.ingestion import legacy_extraction, parser_cutoff

MAX_BYTES = 3 * 1024 * 1024
MAX_HOPS = 4
CLOSED = "Deze site laat zich niet automatisch lezen. Plak de vacaturetekst hieronder."


class ImportBlocked(ValueError):
    """The page cannot be read automatically; pasting the text still works."""


def _web_address(url: str):
    try:
        parts = urlsplit(url)
        # Reading .port raises on a port that cannot exist.
        valid = (
            parts.scheme in ("http", "https")
            and parts.hostname
            and not parts.username
            and (parts.port is None or parts.port > 0)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ImportBlocked("Dit is geen geldig webadres. Gebruik een link die begint met https://.")
    return parts


def _check_public(url: str) -> None:
    parts = _web_address(url)
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except UnicodeError:  # "www..bedrijf.nl": the name cannot be looked up at all
        raise ImportBlocked("Dit is geen geldig webadres. Controleer de link of plak de vacaturetekst hieronder.") from None
    except OSError:
        raise ImportBlocked(CLOSED) from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise ImportBlocked(CLOSED)


def _get(client: httpx.Client, url: str) -> httpx.Response:
    for _ in range(MAX_HOPS):
        _check_public(url)
        with client.stream("GET", url) as response:
            # The name is resolved again for the connection: a name that answered a public
            # address to the check can answer 127.0.0.1 now. What counts is where we landed.
            if not landed_public(response):
                raise ImportBlocked(CLOSED)
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get("location", ""))
                continue
            body = b""
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ImportBlocked(CLOSED)
            # The body is already decompressed; keeping this header would decode it twice.
            headers = httpx.Headers(response.headers)
            headers.pop("content-encoding", None)
            return httpx.Response(
                response.status_code, headers=headers, content=body, request=response.request
            )
    raise ImportBlocked(CLOSED)


def fetch_page(url: str) -> dict:
    """Vacancy fields from a public page; raises ImportBlocked when it cannot be read."""
    parts = _web_address(url)
    with httpx.Client(
        timeout=20, follow_redirects=False, headers={"User-Agent": USER_AGENT},
        trust_env=False,  # a proxy from the environment would resolve the name itself
    ) as client:
        try:
            robots = _get(client, f"{parts.scheme}://{parts.netloc}/robots.txt")
            if robots.status_code < 400:
                policy = RobotFileParser()
                policy.parse(robots.text.splitlines())
                if not policy.can_fetch(USER_AGENT, url):
                    raise ImportBlocked(CLOSED)
            elif robots.status_code in (401, 403):
                raise ImportBlocked(CLOSED)
            page = _get(client, url)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
            raise ImportBlocked(CLOSED) from None
    if page.status_code >= 400:
        raise ImportBlocked(CLOSED)
    legacy = legacy_extraction(_private_url(url, ""))
    items = posting_data(page.text, url, legacy=legacy, stored_url=_private_url(url, ""))
    if items:
        data = items[0]
        location, lat, lon = jsonld_location(data, legacy=legacy)
        return {
            "title": str(data.get("title") or "").strip(),
            "company": jsonld_company(data),
            "work_hours": data.get("workHours"),
            "location": location,
            "description": strip_html(data.get("description"), legacy=legacy) or page_text(page.text, legacy=legacy),
            "posted_at": str(data.get("datePosted") or ""),
            "lat": lat,
            "lon": lon,
        }
    soup = BeautifulSoup(page.text, "html.parser")
    heading = soup.find("h1")
    title = heading.get_text(" ", strip=True) if heading else ""
    description = page_text(page.text, legacy=legacy)
    if not title or len(description) < 200:  # A login wall or an empty JavaScript shell.
        raise ImportBlocked(CLOSED)
    return {"title": title, "company": "", "location": "", "description": description}


def _private_url(url: str, description: str) -> str:
    """Own URL per account: the shared table keeps one row per URL."""
    owner = hashlib.sha256(tenancy.user_id().encode()).hexdigest()[:12]
    if url:
        # A hash router may put the vacancy identity in the fragment itself.
        return f"{url}#jobcraft-{owner}"
    return f"https://import.jobcraft.invalid/{owner}/{hashlib.sha256(description.encode()).hexdigest()[:20]}"


def company_in_text(text: str) -> str:
    """The employer of pasted text, when it names itself: "Stichting X, Amsterdam" as a
    header line, or "Stichting X in Utrecht zoekt"."""
    for line in [line.strip() for line in text.splitlines()[1:4] if 0 < len(line.strip()) <= 80]:
        split = re.search(r"\s*[,·|]\s*", line)
        if split and len(line[: split.start()].split()) <= 6 and geo.place_in_text(f"\nx, {line[split.end():]}"):
            return line[: split.start()].strip()
    seeks = re.match(r"\s*(.{2,60}?) in [^\n.,]{2,40}? (?:zoekt|is op zoek)\b", text)
    return seeks.group(1).strip() if seeks else ""


def add(fields: dict, url: str = "") -> int:
    """Store the vacancy for this account only and mark it as saved."""
    if url:  # With pasted text the link was never fetched, so it is unchecked until here.
        try:
            _web_address(url)
        except ImportBlocked:
            url = ""
    parser_cutoff(initialize=True)
    job = make_job(
        store.import_source(),
        _private_url(url, fields.get("description") or ""),
        fields.get("title") or "Vacature zonder titel",
        company=fields.get("company") or company_in_text(fields.get("description") or ""),
        location=fields.get("location") or "",
        work_hours=fields.get("work_hours"),
        description=fields.get("description") or "",
        posted_at=fields.get("posted_at") or "",
        lat=fields.get("lat"),
        lon=fields.get("lon"),
    )
    job_id, created = store.upsert_job(job)
    if created:
        store.update_job_status(job_id, "saved")
    return job_id
