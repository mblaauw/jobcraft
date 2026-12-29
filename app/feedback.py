"""Deterministic learning from the user's up/down votes.

Account votes become a small, transparent feedback profile:

- keyword sets that recur in upvoted versus downvoted jobs (contrastive, so a
  word that shows up in both classes is ignored);
- companies and sources the user consistently likes or dislikes.

Only deterministic scoring consumes this profile. A stated constraint is
specific to the vacancy and does not imply a dislike of similar work.
"""

from __future__ import annotations

import json
import re
from collections import Counter

from . import config, memory, store, tenancy
from .util import now_iso

FEEDBACK_FILE = config.PROFILE_DIR / "feedback.json"

STOPWORDS = {
    "de",
    "het",
    "een",
    "en",
    "van",
    "voor",
    "met",
    "op",
    "in",
    "te",
    "dat",
    "die",
    "is",
    "zijn",
    "als",
    "bij",
    "of",
    "je",
    "jij",
    "wij",
    "we",
    "ons",
    "onze",
    "niet",
    "ook",
    "maar",
    "aan",
    "om",
    "er",
    "dan",
    "nog",
    "wel",
    "kan",
    "kunnen",
    "worden",
    "wordt",
    "heeft",
    "hebben",
    "heb",
    "zal",
    "zullen",
    "per",
    "tot",
    "door",
    "over",
    "naar",
    "uit",
    "deze",
    "dit",
    "meer",
    "alle",
    "hun",
    "zich",
    "gaan",
    "gaat",
    "maak",
    "maakt",
    "krijg",
    "krijgt",
    "werk",
    "werken",
    "werkt",
    "functie",
    "vacature",
    "baan",
    "soliciteer",
    "solliciteren",
    "sollicitatie",
    "organisatie",
    "team",
    "binnen",
    "buiten",
    "nieuwe",
    "nieuw",
    "goede",
    "goed",
    "graag",
    "kunt",
    "via",
    "jaar",
    "uren",
    "uur",
    "uurcontract",
    "dienstverband",
    "fulltime",
    "parttime",
    "like",
    "plus",
    "onder",
    "tussen",
    "tijdens",
    "zowel",
    "daar",
    "waar",
    "hoe",
    "wie",
    "wat",
    "waarom",
    "want",
    "omdat",
    "zodat",
    "word",
    "ben",
    "bent",
    "hebt",
    "haar",
    "hem",
    "hen",
    "jullie",
    "the",
    "and",
    "for",
    "with",
    "you",
    "your",
    "our",
    "are",
    "will",
    "that",
    "this",
    "from",
    "have",
    "has",
    "job",
    "jobs",
    "work",
}


STOPWORDS |= {
    "geen",
    "hetzelfde",
    "staat",
    "maken",
    "maakt",
    "iemand",
    "eind",
    "slag",
    "iedereen",
    "alleen",
    "altijd",
    "andere",
    "beste",
    "beter",
    "daarom",
    "daarnaast",
    "dezelfde",
    "dus",
    "echter",
    "eigen",
    "enkele",
    "genoeg",
    "hele",
    "hier",
    "iets",
    "jouw",
    "keer",
    "kleine",
    "laatste",
    "later",
    "liever",
    "mee",
    "meest",
    "moeten",
    "moment",
    "naast",
    "nodig",
    "omgeving",
    "opnieuw",
    "plaats",
    "precies",
    "samen",
    "sommige",
    "steeds",
    "tegen",
    "terwijl",
    "toch",
    "uiteraard",
    "vanaf",
    "verder",
    "verschillende",
    "veel",
    "weinig",
    "weken",
    "zelf",
    "zelfs",
    "zou",
    "zonder",
    "kennis",
    "ervaring",
    "contact",
    "among",
    "also",
}


def _tokens(row) -> set[str]:
    text = f"{row['title'] or ''} {row['description'] or ''}".lower()
    return {word for word in re.findall(r"[a-zà-ÿ]{4,}", text) if word not in STOPWORDS}


def _compute_document_frequency() -> tuple[Counter, int]:
    corpus: Counter = Counter()
    total = 0
    with store.connect() as con:
        for row in con.execute(
            "SELECT title, description FROM jobs WHERE source_id IS NULL OR source_id NOT LIKE 'import:%'"
        ):
            tokens = _tokens(row)
            if tokens:
                total += 1
                corpus.update(tokens)
    return corpus, total


def refresh_document_frequency() -> None:
    with memory.catalogue():
        stamp = store.catalogue_stamp()
        corpus, total = _compute_document_frequency()
    store.save_token_df(dict(corpus), total, stamp)


def _document_frequency() -> tuple[Counter, int]:
    """Read the scan-time corpus counts; compute and persist once if missing."""
    cached = store.load_token_df()
    if cached is not None:
        return Counter(cached[0]), cached[1]
    with memory.catalogue():
        stamp = store.catalogue_stamp()
        corpus, total = _compute_document_frequency()
    store.save_token_df(dict(corpus), total, stamp)
    return corpus, total


def _contrast(
    counter: Counter, other: Counter, corpus: Counter, total: int, limit: int = 40
) -> list[dict]:
    items: list[dict] = []
    for word, count in counter.most_common(300):
        if other.get(word, 0) >= count:
            continue
        # A word that appears in a large share of all jobs says more about job
        # ads in general than about the user's preference.
        if total and corpus.get(word, 0) / total > 0.35:
            continue
        items.append({"keyword": word, "count": count})
        if len(items) >= limit:
            break
    return items


def negative_reasons() -> dict[int, str]:
    """Fetch once per pass so learning remains linear in the number of votes."""
    with store.connect() as con:
        rows = con.execute(
            "SELECT key,value FROM user_meta WHERE owner=? AND key LIKE 'judgement:%'",
            (tenancy.user_id(),),
        ).fetchall()
    reasons = {}
    for key, value in rows:
        try:
            record = json.loads(value)
            job_id = int(key.split(":", 1)[1])
        except (ValueError, TypeError):
            continue
        if isinstance(record, dict) and record.get("reason"):
            reasons[job_id] = str(record["reason"])
    return reasons


def revision() -> str:
    return store.meta_get("feedback_revision", "0")


def rebuild() -> dict:
    version = revision()
    votes = store.list_votes()
    reasons = negative_reasons()
    # "Ander soort werk" says something about the work, never about the employer.
    generic = [row for row in votes["down"] if row["id"] not in reasons]
    work = [row for row in votes["down"] if reasons.get(row["id"]) in (None, "soort")]
    liked: Counter = Counter()
    disliked: Counter = Counter()
    for row in votes["up"]:
        liked.update(_tokens(row))
    for row in work:
        disliked.update(_tokens(row))
    corpus, total = _document_frequency()

    liked_sources: Counter = Counter(row["source_id"] or "?" for row in votes["up"])
    disliked_sources: Counter = Counter(row["source_id"] or "?" for row in generic)
    payload = {
        "revision": version,
        "reason_aware": True,
        "public_corpus": True,
        "updated_at": now_iso(),
        "counts": {"up": len(votes["up"]), "down": len(votes["down"])},
        "liked_keywords": _contrast(liked, disliked, corpus, total),
        "disliked_keywords": _contrast(disliked, liked, corpus, total),
        "liked_companies": sorted({row["company"] for row in votes["up"] if row["company"]})[:25],
        "disliked_companies": sorted({row["company"] for row in generic if row["company"]})[:25],
        "liked_titles": [row["title"] for row in votes["up"][:15] if row["title"]],
        "disliked_titles": [row["title"] for row in work[:15] if row["title"]],
        "liked_sources": dict(liked_sources.most_common(8)),
        "disliked_sources": dict(disliked_sources.most_common(8)),
    }
    store.set_feedback_profile(payload)
    return payload


def load() -> dict:
    stored = store.get_feedback_profile()
    # Old disk copies may contain other accounts' imported keywords. Votes are authoritative.
    if not isinstance(stored, dict) or stored.get("public_corpus") is not True:
        return rebuild()
    if stored.get("revision", "0") != revision():
        return rebuild()
    if not stored.get("reason_aware") and negative_reasons():
        return rebuild()
    return stored


def prepared(data: dict) -> dict:
    """Per-pass lookup sets. Keep the saved spelling and order intact."""
    return {**data, **{key: frozenset(name.lower() for name in data.get(key, ()))
                       for key in ("liked_companies", "disliked_companies")}}


def rule_adjust(
    text: str, company: str | None, source_id: str | None, data: dict | None = None,
    *, normalized: bool = False,
) -> tuple[float, list[str]]:
    data = data if data is not None else {}
    if not data.get("counts", {}).get("up") and not data.get("counts", {}).get("down"):
        return 0.0, []
    low = text if normalized else text.lower()
    delta = 0.0
    notes: list[str] = []

    liked_hits = [
        item["keyword"] for item in data.get("liked_keywords", []) if item["keyword"] in low
    ]
    if liked_hits:
        delta += min(6.0, 0.8 * len(liked_hits))
        notes.append("feedback+: " + ", ".join(liked_hits[:4]))
    disliked_hits = [
        item["keyword"] for item in data.get("disliked_keywords", []) if item["keyword"] in low
    ]
    if disliked_hits:
        delta -= min(8.0, 1.2 * len(disliked_hits))
        notes.append("feedback-: " + ", ".join(disliked_hits[:4]))

    if company:
        if not isinstance(data.get("liked_companies"), frozenset):
            data = prepared(data)
        company_low = company.lower()
        if company_low in data["liked_companies"]:
            delta += 4.0
            notes.append("eerdere upvote voor organisatie")
        elif company_low in data["disliked_companies"]:
            delta -= 6.0
            notes.append("eerdere downvote voor organisatie")

    if source_id:
        liked_sources = data.get("liked_sources", {})
        disliked_sources = data.get("disliked_sources", {})
        if disliked_sources.get(source_id, 0) > liked_sources.get(source_id, 0):
            delta -= 2.0
        elif liked_sources.get(source_id, 0) > disliked_sources.get(source_id, 0):
            delta += 2.0

    return round(delta, 1), notes
