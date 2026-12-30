"""SQLite ingestion operations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

from .connection import connect, now, stale_cutoff
from .job_list_filters import save_list_facts, update_overview
from .jobs import normalize_posted_at
from .schema import _search_text


def parser_cutoff(*, initialize: bool = False) -> int:
    """The last id on the legacy parser, shared by ingestion and read-only fact extraction."""
    with connect() as con:
        row = con.execute("SELECT value FROM meta WHERE key='source_parser_v2_cutoff'").fetchone()
        if row is None and not initialize:
            return con.execute("SELECT COALESCE(MAX(id),0) FROM jobs").fetchone()[0]
        if row is None:
            # AUTOINCREMENT ids never get reused. Concurrent first scans share one boundary.
            con.execute(
                "INSERT OR IGNORE INTO meta(key,value) "
                "SELECT 'source_parser_v2_cutoff', COALESCE(MAX(id),0) FROM jobs"
            )
            row = con.execute("SELECT value FROM meta WHERE key='source_parser_v2_cutoff'").fetchone()
    return int(row[0])


def legacy_extraction(url: str) -> bool:
    """A rescan alone must never change a paid key. Genuine source edits still flow through."""
    with connect() as con:
        job_id, cutoff = con.execute(
            "SELECT (SELECT id FROM jobs WHERE url=?), "
            "(SELECT value FROM meta WHERE key='source_parser_v2_cutoff')", (url,)
        ).fetchone()
    if cutoff is None:
        cutoff = parser_cutoff(initialize=True)
    return job_id is not None and job_id <= int(cutoff)


def sitemap_offset(source_id: str, length: int, step: int) -> int:
    """Advance the shared scan even if every attempted page failed or lacked a posting."""
    key = "sitemap_offset:" + hashlib.sha256(source_id.encode()).hexdigest()
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        offset = int(row[0]) % length if row else 0
        con.execute(
            "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str((offset + step) % length)),
        )
    return offset


def record_detail_fetch(url: str) -> None:
    key = "detail_fetched:" + hashlib.sha256(url.encode()).hexdigest()
    with connect() as con:
        con.execute(
            "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, now()),
        )


def _detail_fetched_at(url: str) -> str:
    key = "detail_fetched:" + hashlib.sha256(url.encode()).hexdigest()
    with connect() as con:
        stamp = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return stamp[0] if stamp else ""


def prune_detail_fetches(days: int = 400) -> int:
    """Forget page reads older than any adapter still asks about (EURES looks a year back)."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with connect() as con:
        return con.execute(
            "DELETE FROM meta WHERE key >= 'detail_fetched:' AND key < 'detail_fetched;' AND value < ?", (cutoff,)
        ).rowcount


def fetched_within(url: str, max_age_seconds: int) -> bool:
    """Whether this page was read within the given time, whatever came of it."""
    stamp = _detail_fetched_at(url)
    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds() if stamp else -1
    except (ValueError, TypeError):
        return False
    return 0 <= age < max_age_seconds


def touch_recent_detail(url: str, max_age_seconds: int = 3 * 86400) -> bool:
    """Touch known rich jobs without extending their last real detail-fetch time.

    Only a vacancy that its last read kept: a page that was read and then left out (closed,
    moved abroad) has not been stored since, and marking it as seen would keep it alive forever.
    """
    if not fetched_within(url, max_age_seconds):
        return False
    with connect() as con:
        cursor = con.execute(
            "UPDATE jobs SET last_seen=? WHERE url=? AND description IS NOT NULL AND TRIM(description)<>''"
            " AND last_seen >= ?",
            (now(), url, _detail_fetched_at(url)),
        )
        return bool(cursor.rowcount)


def read_and_left_out(url: str, max_age_seconds: int = 3 * 86400) -> bool:
    """A recent read was left out, even if the page never yielded a vacancy."""
    if not fetched_within(url, max_age_seconds):
        return False
    with connect() as con:
        row = con.execute("SELECT last_seen FROM jobs WHERE url=?", (url,)).fetchone()
    return row is None or (row["last_seen"] or "") < _detail_fetched_at(url)


def source_urls_seen_longest_ago(source_id: str, limit: int) -> list[str]:
    """A source's vacancies that have gone longest without being seen, oldest first.

    Not the ones already past their expiry: they are hidden, and would fill every round."""
    with connect() as con:
        rows = con.execute(
            "SELECT url FROM jobs WHERE source_id=? AND last_seen >= ? ORDER BY last_seen ASC LIMIT ?",
            (source_id, stale_cutoff(), limit),
        ).fetchall()
    return [row["url"] for row in rows]


def known_job_urls(urls: list[str]) -> set[str]:
    """Which of these vacancy URLs another source already brought in."""
    urls = [url for url in urls if url]
    if not urls:
        return set()
    with connect() as con:
        rows = con.execute(
            f"SELECT url FROM jobs WHERE url IN ({','.join('?' for _ in urls)})", urls
        ).fetchall()
    return {row["url"] for row in rows}


STUB_LENGTH = 400


STUB_GUARD_SECONDS = 30 * 86400


def _only_a_stub(key: str, value, existing, read_lately: bool) -> bool:
    """A feed header or cut-off summary, offered where the full text of the page is stored.

    Adapters fall back to the short feed text when a page cannot be read this round; that must
    not replace the text matching and documents were built on. Only while the page itself was
    read in the last month: a text that really became this short gets through after that, and
    so does anything that never came from a page read (a pasted vacancy, a local import)."""
    if key != "description" or not isinstance(value, str) or not read_lately:
        return False
    stored = existing["description"] or ""
    return len(value) < STUB_LENGTH and len(stored) >= 2 * len(value) and len(stored) >= STUB_LENGTH


def bump_catalogue(con: sqlite3.Connection) -> None:
    """Tell stored travel times that a vacancy is new, or changed where or what it is."""
    con.execute(
        "INSERT INTO meta(key,value) VALUES ('catalogue_version','1') "
        "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
    )


def upsert_job(job: dict) -> tuple[int, bool]:
    stamp = now()
    job = {**job, "posted_at": normalize_posted_at(job.get("posted_at"))}
    search_text = _search_text(job.get("title"), job.get("company"), job.get("description"))
    read_lately = fetched_within(job["url"], STUB_GUARD_SECONDS)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute("SELECT * FROM jobs WHERE url=?", (job["url"],)).fetchone()
        # Older pasted vacancies used the description alone. Preserve the first
        # identity and disambiguate later postings that reuse a template.
        if (existing and (job.get("source_id") or "").lower().startswith("import:")
                and job["url"].startswith("https://import.jobcraft.invalid/")):
            identity = ("title", "company", "location")
            if any((existing[k] or "") != (job.get(k) or "") for k in identity):
                variant = json.dumps([job.get(k) or "" for k in identity])
                job["url"] += "/" + hashlib.sha256(variant.encode()).hexdigest()[:20]
                existing = con.execute("SELECT * FROM jobs WHERE url=?", (job["url"],)).fetchone()
        if existing:
            before, after = existing["source_id"] or "", job.get("source_id") or ""
            if before != after and (before.lower().startswith("import:") or after.lower().startswith("import:")):
                raise ValueError("A private vacancy cannot change ownership")
            merged_content = False
            for key in (
                "source_id",
                "title",
                "company",
                "location",
                "hours",
                "description",
                "posted_at",
                "lat",
                "lon",
            ):
                value = job.get(key)
                if value is None or (isinstance(value, str) and not value.strip()) or _only_a_stub(key, value, existing, read_lately):
                    if key in ("title", "description") and existing[key]:
                        merged_content = True
                    job[key] = existing[key]
            job["posted_at"] = normalize_posted_at(job["posted_at"])  # a kept date in the future goes, as a new one would
            if merged_content or (
                job.get("content_hash") == existing["content_hash"]
                and any(job[key] != existing[key] for key in ("title", "description"))
            ):
                job["content_hash"] = hashlib.sha256(
                    f"{job['title']}:{job['description']}".encode()
                ).hexdigest()
            search_text = _search_text(job.get("title"), job.get("company"), job.get("description"))
            if any(existing[key] != job.get(key) for key in ("content_hash", "location", "lat", "lon")):
                bump_catalogue(con)
            con.execute(
                "UPDATE jobs SET source_id=?, title=?, company=?, location=?, hours=?, "
                "description=?, posted_at=?, last_seen=?, content_hash=?, lat=?, lon=?, "
                "search_text=? WHERE id=?",
                (
                    job.get("source_id"),
                    job.get("title"),
                    job.get("company"),
                    job.get("location"),
                    job.get("hours"),
                    job.get("description"),
                    job.get("posted_at"),
                    stamp,
                    job.get("content_hash"),
                    job.get("lat"),
                    job.get("lon"),
                    search_text,
                    existing["id"],
                ),
            )
            if not after.lower().startswith("import:"):
                update_overview(con, job, existing)
            if not after.lower().startswith("import:") and (
                existing["search_text"] != search_text or existing["hours"] != job["hours"]
                or existing["description"] != job["description"]
            ):
                save_list_facts(con, existing["id"], job["hours"], search_text, len(job["description"] or ""))
            return existing["id"], False
        bump_catalogue(con)
        cursor = con.execute(
            "INSERT INTO jobs(source_id, url, title, company, location, hours, description, "
            "posted_at, first_seen, last_seen, content_hash, lat, lon, search_text) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job.get("source_id"),
                job["url"],
                job.get("title"),
                job.get("company"),
                job.get("location"),
                job.get("hours"),
                job.get("description"),
                job.get("posted_at"),
                stamp,
                stamp,
                job.get("content_hash"),
                job.get("lat"),
                job.get("lon"),
                search_text,
            ),
        )
        if not (job.get("source_id") or "").lower().startswith("import:"):
            update_overview(con, {"source_id": job.get("source_id"), "description": job.get("description")})
            save_list_facts(con, cursor.lastrowid, job.get("hours"), search_text, len(job.get("description") or ""))
        return cursor.lastrowid, True
