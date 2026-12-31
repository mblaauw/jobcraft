"""SQLite ingestion operations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

from .connection import connect, now, stale_cutoff
from .job_list_filters import save_list_facts, update_overview
from .jobs import DISAPPEARED, PUBLIC_SOURCE, normalize_posted_at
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


def current_extraction(url: str) -> bool:
    """A new URL or one first ingested after the v3 upgrade (ids are never reused)."""
    with connect() as con:
        row = con.execute(
            "SELECT (SELECT id FROM jobs WHERE url=?), value FROM meta WHERE key='source_parser_v3_cutoff'",
            (url,),
        ).fetchone()
    return row is not None and (row[0] is None or row[0] > int(row[1]))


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


def _detail_key(url: str) -> str:
    return "detail_fetched:" + hashlib.sha256(url.encode()).hexdigest()


def record_detail_fetch(url: str) -> None:
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_detail_key(url), now()))


def _detail_fetched_at(url: str) -> str:
    with connect() as con:
        stamp = con.execute("SELECT value FROM meta WHERE key=?", (_detail_key(url),)).fetchone()
    return stamp[0] if stamp else ""


def listed_details(ages: dict[str, int]) -> tuple[set[str], set[str]]:
    """Check a page in one transaction. Touch only previously accepted rich postings."""
    stamp = datetime.now(UTC)
    urls = {_detail_key(url): url for url in ages}
    if not urls:
        return set(), set()
    recent: dict[str, str] = {}
    seen: set[str] = set()
    equivalents: dict[str, int] = {}
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        for key, value in con.execute(
            "SELECT key,value FROM meta WHERE key IN (SELECT value FROM json_each(?))",
            (json.dumps(list(urls)),),
        ):
            url = urls[key]
            fetched, _, other_id = value.partition("|")
            if _recent(fetched, ages[url], stamp):
                if not other_id:
                    recent[url] = fetched
                elif other_id.isdigit() and len(other_id) <= 19:
                    equivalents[url] = int(other_id)
        if recent:
            seen = {row[0] for row in con.execute(
                "UPDATE jobs AS j SET last_seen=? FROM json_each(?) AS detail "
                "WHERE j.url=detail.key AND j.last_seen >= detail.value AND TRIM(j.description)<>'' RETURNING url",
                (stamp.isoformat(), json.dumps(recent)),
            )}
        # A skipped duplicate is valid only while its other listing is live.
        if equivalents:
            recent.update(con.execute(
                f"SELECT e.key, '' FROM json_each(?) e JOIN (SELECT id AS original_id FROM jobs WHERE {_LIVE_PUBLIC}) j ON j.original_id=e.value",
                (json.dumps(equivalents), stale_cutoff()),
            ))
    return set(recent), seen


def prune_detail_fetches(days: int = 400) -> int:
    """Forget page reads older than any adapter still asks about (EURES looks a year back)."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with connect() as con:
        return con.execute(
            "DELETE FROM meta WHERE key >= 'detail_fetched:' AND key < 'detail_fetched;' AND value < ?", (cutoff,)
        ).rowcount


def stored_posting(source: str, url: str) -> sqlite3.Row | None:
    """Compare ambiguous legacy postings without reading any account state."""
    with connect() as con:
        return con.execute(
            "SELECT title, description FROM jobs WHERE source_id=? AND url=?", (source, url)
        ).fetchone()


def stored_detail(source: str, url: str, feed_header: str) -> bool:
    """Protect enriched descriptions, while allowing corrections to feed-only entries."""
    with connect() as con:
        row = con.execute(
            "SELECT description FROM jobs WHERE source_id=? AND url=?", (source, url)
        ).fetchone()
    text = (row[0] or "") if row else ""
    return bool(text and (not text.startswith(feed_header) or "\n\n" in text))


def fetched_within(url: str, max_age_seconds: int) -> bool:
    """Whether this page was read within the given time, whatever came of it."""
    return _recent(_detail_fetched_at(url), max_age_seconds, datetime.now(UTC))


def _recent(stamp: str, max_age_seconds: int, moment: datetime) -> bool:
    try:
        age = (moment - datetime.fromisoformat(stamp)).total_seconds() if stamp else -1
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


def source_urls_seen_longest_ago(source_id: str, limit: int, *, overdue: bool = False) -> list[str]:
    """Rotate unresolved details, even after downtime. Failed reads go to the back."""
    with connect() as con:
        rows = con.execute(
            "SELECT url FROM jobs LEFT JOIN meta checkup ON checkup.key='recheck:'||jobs.id "
            "WHERE source_id=? AND last_seen < ? AND NOT EXISTS "
            "(SELECT 1 FROM meta WHERE key='closed:'||jobs.id AND value=jobs.last_seen) "
            "ORDER BY MAX(last_seen,COALESCE(checkup.value,'')), jobs.id LIMIT ?",
            (source_id, stale_cutoff() if overdue else now(), limit),
        ).fetchall()
    return [row["url"] for row in rows]


def checked_detail(source_id: str, url: str, *, closed: bool = False) -> None:
    """An error changes the retry order only. A definitive closure follows one sighting."""
    with connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO meta(key,value) "
            "SELECT ?||id, CASE WHEN ? THEN last_seen ELSE ? END FROM jobs WHERE source_id=? AND url=?",
            ("closed:" if closed else "recheck:", closed, now(), source_id, url),
        )


_LIVE_PUBLIC = (
    f"{PUBLIC_SOURCE} AND NOT (last_seen < ? AND {DISAPPEARED}) "
    "AND NOT EXISTS (SELECT 1 FROM source_configs cfg WHERE cfg.id=jobs.source_id AND cfg.enabled=0)"
)


def skip_live_equivalent(url: str, original: str) -> bool:
    """Keep the original job id with the ISO stamp. Never copy a contact URL to metadata."""
    with connect() as con:
        row = con.execute(
            f"SELECT id FROM jobs WHERE url=? AND {_LIVE_PUBLIC}", (original, stale_cutoff())
        ).fetchone()
        if not row:
            return False
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_detail_key(url), f"{now()}|{row[0]}"))
        return True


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


def upsert_job(job: dict, *, fetched: bool = False) -> tuple[int, bool]:
    stamp = now()
    job = {**job, "posted_at": normalize_posted_at(job.get("posted_at"))}
    search_text = _search_text(job.get("title"), job.get("company"), job.get("description"))
    read_lately = fetched_within(job["url"], STUB_GUARD_SECONDS)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if fetched:
            con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_detail_key(job["url"]), stamp))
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
        assert cursor.lastrowid is not None  # successful INSERT into a rowid table
        if not (job.get("source_id") or "").lower().startswith("import:"):
            update_overview(con, {"source_id": job.get("source_id"), "description": job.get("description")})
            save_list_facts(con, cursor.lastrowid, job.get("hours"), search_text, len(job.get("description") or ""))
        return cursor.lastrowid, True
