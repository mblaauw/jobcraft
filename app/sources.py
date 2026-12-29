"""Job-source adapters and the scan runner.

Adapters (see `seeds/sources.yaml` for the verified configuration):

- ``wp-posts`` / ``wp-job-listings``  WordPress REST (title, date, link, content)
- ``html-fondsen``                    fondsen.org HTML list + detail pages
- ``html-listing``                    generic list -> detail pages, configurable
                                      with `link_pattern`, `pages`, optional
                                      `location_from_slug`
- ``sitemap-jsonld``                  sitemap -> detail pages with schema.org
                                      JobPosting JSON-LD (pagination-free)
- ``rss``                             RSS/Atom feed
- ``exenzo-json``                     Exenzo jobboard API (Greenjobs)

Every adapter normalises to the same job dict and calls ``store.upsert_job``.
Polite scanning: sequential requests with a small delay per source.
"""

from __future__ import annotations

import json
import re
import shutil
import time

import yaml

from . import config, source_policy, store, tasks
from .adapters import registry
from .adapters.common import _tally, make_job, page_text, split_company, strip_html  # noqa: F401
from .adapters.defensie import (  # noqa: F401
    _defensie_component_payloads,
    _defensie_details,
    _scan_defensie,
    normalize_defensie,
)
from .adapters.exenzo import _scan_exenzo, normalize_exenzo  # noqa: F401
from .adapters.fondsen import _scan_fondsen  # noqa: F401
from .adapters.html_listing import _scan_html_listing  # noqa: F401
from .adapters.jsonld import _scan_sitemap_jsonld, jsonld_company, jsonld_jobs, jsonld_location  # noqa: F401
from .adapters.local_json import _scan_local_json  # noqa: F401
from .adapters.rijksoverheid import (  # noqa: F401
    _hn_ref,
    _parse_hn_cards,
    _rijksoverheid_detail,
    _scan_rijksoverheid,
)
from .adapters.rss import _scan_rss  # noqa: F401
from .adapters.wordpress import normalize_wp_item  # noqa: F401
from .source_http import STOPPING, PoliteClient
from .util import now_iso

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
SEED_FILE = config.BASE_DIR / "seeds" / "sources.yaml"
DATA_FILE = config.DATA_DIR / "sources.yaml"


def ensure_sources_file() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not DATA_FILE.exists() and SEED_FILE.exists():
        shutil.copy2(SEED_FILE, DATA_FILE)


def _apply_seed_revisions(configured: list[dict]) -> list[dict]:
    """Deliver deliberate catalogue changes to installations that already copied the seed."""
    if not SEED_FILE.exists():
        return configured
    payload = yaml.safe_load(SEED_FILE.read_text()) or {}
    seeds = {item["id"]: item for item in payload.get("sources") or [] if item.get("id")}
    merged = []
    for current in configured:
        seed = seeds.get(current["id"])
        if seed and int(seed.get("revision", 0)) > int(current.get("revision", 0)):
            current = {**current, **seed, "enabled": current.get("enabled", True)}
            store.save_source_config(current)
        merged.append(current)
    known = {item["id"] for item in merged}
    if merged:  # A fresh install copies the whole catalogue through the data file instead.
        for source_id, seed in seeds.items():
            if source_id not in known and int(seed.get("revision", 0)) >= 2:
                store.save_source_config(seed)
                merged.append(dict(seed))
    return merged


def load_sources() -> list[dict]:
    configured = _apply_seed_revisions(store.load_source_configs())
    if configured:
        return [source_policy.effective_metadata(source) for source in configured]
    ensure_sources_file()
    if not DATA_FILE.exists():
        return []
    payload = yaml.safe_load(DATA_FILE.read_text()) or {}
    sources = payload.get("sources") or []
    result = [source for source in sources if isinstance(source, dict) and source.get("id")]
    for source in result:
        store.save_source_config(source)
    return [source_policy.effective_metadata(source) for source in result]


def set_enabled(source_id: str, enabled: bool) -> bool:
    """Flip one source's `enabled` flag in data/sources.yaml, keeping the file's comments."""
    ensure_sources_file()
    text = DATA_FILE.read_text()
    block = re.compile(
        rf"(^[ \t]*-[ \t]*id:[ \t]*{re.escape(source_id)}[ \t]*\n)(.*?)(?=^[ \t]*-[ \t]*id:|\Z)",
        re.M | re.S,
    )
    match = block.search(text)
    if not match:
        return store.set_source_config_enabled(source_id, enabled)
    body = match.group(2)
    desired = "true" if enabled else "false"
    if re.search(r"^[ \t]*enabled:[ \t]*(true|false)[ \t]*$", body, re.M):
        new_body = re.sub(
            r"^([ \t]*enabled:[ \t]*)(true|false)([ \t]*)$",
            lambda m: f"{m.group(1)}{desired}{m.group(3)}",
            body,
            count=1,
            flags=re.M,
        )
    else:
        new_body = body.rstrip("\n") + f"\n    enabled: {desired}\n"
    DATA_FILE.write_text(text[: match.start(2)] + new_body + text[match.end(2) :])
    store.set_source_config_enabled(source_id, enabled)
    return True












# ---------------------------------------------------------------- WordPress




# ---------------------------------------------------------------- fondsen.org




# ---------------------------------------------------------------- JSON-LD










# ---------------------------------------------------------------- html-listing




# ---------------------------------------------------------------- RSS / Atom




# ---------------------------------------------------------------- Exenzo API






# ---------------------------------------------------------------- Defensie


DEFENSIE_HOST = "https://werkenbijdefensie.nl"










# ---------------------------------------------------------------- Rijksoverheid










# ---------------------------------------------------------------- local-json import




# ---------------------------------------------------------------- runner


HEALTH_ROUNDS = 14


def _record_health(summary: dict) -> None:
    """Keep what one scan cannot show: how long a source has been failing or empty."""
    try:
        health = json.loads(store.meta_get("source_health") or "{}")
    except ValueError:
        health = {}
    for source_id, entry in summary["sources"].items():
        item = health.get(source_id) or {"failures": 0, "last_ok": None}
        healthy = entry["status"] == "ok"
        history = (item.get("history") or [])[-(HEALTH_ROUNDS - 1) :]
        earlier = sorted(history)
        typical = earlier[len(earlier) // 2] if len(earlier) >= 3 else 0
        health[source_id] = {
            # Failed rounds stay out, or a long outage would redefine what is normal.
            "history": [*history, entry.get("items", 0)] if healthy else history,
            "dropped": healthy and entry.get("items", 0) < typical / 2,
            "failures": 0 if healthy else item["failures"] + 1,
            "last_ok": summary["finished_at"] if healthy else item["last_ok"],
            "items": entry.get("items", 0),
            "skipped": entry.get("details_skipped", 0),
            "reason": entry.get("reason", ""),
        }
    store.meta_set("source_health", json.dumps(health, ensure_ascii=False))


RANK_DURING_SCAN_SECONDS = 180.0


def _rank_new_vacancies() -> None:
    """Rank what came in so far, so nobody waits for the last source to see new vacancies."""
    for owner in store.active_owners_with_profile():
        tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True, active_only=True)


def scan(limit_per_source: int | None = None) -> dict:
    sources = [source for source in load_sources() if source.get("enabled", True)]
    ranked_at: float | None = None
    summary: dict = {
        "started_at": now_iso(),
        "finished_at": None,
        "sources": {},
        "new": 0,
        "updated": 0,
        "errors": [],
    }
    with PoliteClient() as client:
        for source in sources:
            kind = source.get("kind")
            entry: dict = {"status": "ok", "new": 0, "updated": 0, "items": 0}
            try:
                adapter = registry().get(kind)
                if adapter is not None:
                    adapter(client, source, entry, summary, limit_per_source)
                else:
                    entry["status"] = "skipped"
                    entry["reason"] = f"adapter '{kind}' not implemented yet"
                    summary["sources"][source["id"]] = entry
                    continue
            except Exception as exc:
                if STOPPING.is_set():  # cut off by a restart: this and the rest have not failed
                    break
                entry["status"] = "error"
                entry["reason"] = f"{type(exc).__name__}: {exc}"[:300]
                summary["errors"].append({"source": source["id"], "reason": entry["reason"]})
                store.update_source_status(source["id"], "error")
            summary["sources"][source["id"]] = entry
            if entry.get("new") and (ranked_at is None or time.monotonic() - ranked_at >= RANK_DURING_SCAN_SECONDS):
                _rank_new_vacancies()  # at once after the first new ones, then at most every few minutes
                ranked_at = time.monotonic()
            time.sleep(0.5)
    summary["finished_at"] = now_iso()
    if STOPPING.is_set():  # Sources that were cut off by a restart have not failed.
        raise tasks.Interrupted("De scan is onderbroken door een herstart.")
    _record_health(summary)
    return summary
