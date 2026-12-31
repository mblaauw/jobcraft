"""Find what a public website says about an employer. Only the employer's name goes out.

The gateway's models cannot browse, so the app reads the pages itself and hands the text
over, with the address, so each fact in a letter can point back to where it stands. Nothing
is found for many small employers, and that is fine: then the vacancy text has to do.
"""

from __future__ import annotations

import logging
import re
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from urllib.parse import quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from . import tasks, tenancy
from .adapters.common import page_text
from .job_import import ImportBlocked, _get
from .source_http import USER_AGENT

log = logging.getLogger("jobcraft")

MAX_PAGES = 3
RESEARCH_SECONDS = 7.5
# A slow resolver can outlive a network timeout. Bound the total number of reads
# across accounts, including stragglers from a previous search.
_READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="employer")
PAGE_CHARS = 5000
_ABOUT = re.compile(r"\bover[- ]?(ons|de[- ](gemeente|organisatie|provincie))\b|\babout\b|organisatie|wie[- ]zijn|missie|strategie|ambitie|visie", re.I)
_LEGAL = re.compile(r"\b(b\.?v\.?|n\.?v\.?|holding|group|groep|nederland|the netherlands|stichting|vof)\b", re.I)
_GOVERNMENT = re.compile(r"^(gemeente|provincie|waterschap|hoogheemraadschap)\s+", re.I)


def _slug(company: str) -> str:
    name = _LEGAL.sub(" ", _GOVERNMENT.sub("", company))
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _name_words(company: str) -> list[str]:
    name = _LEGAL.sub(" ", company)
    return [word.lower() for word in re.findall(r"[^\W\d_]{3,}", name)]


def _mentions(text: str, company: str) -> bool:
    words = _name_words(company)
    lowered = text.lower()
    return bool(words) and all(word in lowered for word in words)


def _fetch(client: httpx.Client, url: str, robots: dict) -> str:
    """HTML of a public page, or '' when robots rules, a private address or an error stop it."""
    parts = urlsplit(url)
    host = f"{parts.scheme}://{parts.netloc}"
    try:
        if host not in robots:
            answer = _get(client, f"{host}/robots.txt")
            if answer.status_code in (401, 403, 429) or answer.status_code >= 500:
                return ""
            policy = RobotFileParser()
            policy.parse(answer.text.splitlines() if answer.status_code < 400 else [])
            robots[host] = policy
        if not robots[host].can_fetch(USER_AGENT, url):
            return ""
        page = _get(client, url)
    except (ImportBlocked, httpx.HTTPError, UnicodeError, ValueError):
        return ""
    if page.status_code >= 400 or "html" not in page.headers.get("content-type", "html"):
        return ""
    return page.text


def _site_of(job: dict, company: str) -> list[str]:
    """Addresses that could be the employer's own site; each is verified by its content."""
    slug = _slug(company)
    candidates = []
    url = str(job.get("url") or "").split("#")[0]
    host = urlsplit(url).hostname or ""
    if slug and slug in host.replace("-", "").replace(".", ""):
        candidates.append(f"https://{host}/")
    if slug:
        candidates += [f"https://www.{slug}.nl/", f"https://www.{slug}.com/", f"https://{slug}.nl/"]
    return list(dict.fromkeys(candidates))


def _about_links(html: str, base: str) -> list[str]:
    host = urlsplit(base).hostname
    links = []
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        target = urljoin(base, str(anchor["href"])).split("#")[0]
        if urlsplit(target).hostname != host or target.rstrip("/") == base.rstrip("/"):
            continue
        label = f"{anchor.get_text(' ', strip=True)} {urlsplit(target).path}"
        if _ABOUT.search(label) and not re.search(r"vacature|privacy|cookie|login|\.pdf$", label, re.I):
            links.append(target)
    return list(dict.fromkeys(links))


def _wikipedia(client: httpx.Client, company: str) -> dict | None:
    title = _LEGAL.sub(" ", company).strip()
    if not title:
        return None
    try:
        answer = client.get(
            f"https://nl.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'))}",
            follow_redirects=True,
        )
        data = answer.json() if answer.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return None
    extract = str(data.get("extract") or "")
    if data.get("type") != "standard" or not _mentions(extract, title):
        return None
    address = (data.get("content_urls") or {}).get("desktop", {}).get("page", "")
    return {"url": address, "title": "Wikipedia", "text": extract[:PAGE_CHARS]}


def _read(deadline, function, *args):
    """Own and close the connection here even if the caller has stopped waiting."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or tasks.stopping():
        return None
    try:
        with httpx.Client(
            timeout=min(remaining, 2.5), follow_redirects=False, headers={"User-Agent": USER_AGENT},
            trust_env=False,  # as in job_import: a proxy would resolve the name itself
        ) as client:
            return function(client, *args)
    except Exception as exc:
        log.warning("employer research failed: %s", type(exc).__name__)
        return None


def _website(client, address, company, deadline):
    robots = {}
    html = _fetch(client, address, robots)
    text = page_text(html) if html else ""
    words = _name_words(company)
    if len(text) < 200 or not _mentions(text, " ".join(words if len(words) <= 2 else words[-1:])):
        return []  # A parked domain or someone else with a similar name.
    pages = [{"url": address, "title": "Website", "text": text[:PAGE_CHARS]}]
    for link in _about_links(html, address)[:4]:
        if len(pages) >= MAX_PAGES or time.monotonic() >= deadline or tasks.stopping():
            break
        more = page_text(_fetch(client, link, robots) or "")
        if len(more) >= 200:
            pages.append({"url": link, "title": "Website", "text": more[:PAGE_CHARS]})
    return pages


def gather(job: dict) -> list[dict]:
    """Prefer the first verified domain, with one wall-clock budget for all sources."""
    company = str(job.get("company") or "").strip()
    if len(company) < 3 or tasks.stopping():
        return []
    deadline = time.monotonic() + RESEARCH_SECONDS
    pending: dict[Future, int | None] = {}
    websites = {}
    encyclopedia = None
    try:
        for index, address in enumerate(_site_of(job, company)):
            future = _READERS.submit(tenancy.capture(_read), deadline, _website, address, company, deadline)
            pending[future] = index
        wiki = _READERS.submit(tenancy.capture(_read), deadline, _wikipedia, company)
        pending[wiki] = None
        while pending and not tasks.stopping():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, _ = wait(pending, timeout=min(remaining, 0.25), return_when=FIRST_COMPLETED)
            for future in done:
                priority = pending.pop(future)
                if priority is None:
                    encyclopedia = future.result()
                elif pages := future.result():
                    websites[priority] = pages
            if websites and all(index is not None and index > min(websites) for index in pending.values()):
                break
    except Exception as exc:  # Research is optional even if a link is malformed.
        log.warning("employer research failed: %s", type(exc).__name__)
    finally:
        for future in pending:
            future.cancel()
    result = websites[min(websites)] if websites else []
    if encyclopedia:
        result.append(encyclopedia)
    return result
