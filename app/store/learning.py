"""Streaming public learning inputs and atomic account-specific judgements."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .. import tenancy
from ..util import now_iso
from . import job_events, job_state
from .connection import connect
from .jobs import PUBLIC_SOURCE, VISIBLE_SOURCE, import_source
from .meta import meta_get
from .task_submission import enqueue_in

ROUND_KEY = "judge_round"
MAX_SKIPPED = 500
ANSWERS = {"ja": 1, "nee": -1, "twijfel": 0}


@contextmanager
def public_texts(*, for_index: bool = False) -> Iterator[sqlite3.Cursor]:
    """Stream only public vacancies. Only the embedding index needs stable order and hashes."""
    fields = "id, title, description, content_hash" if for_index else "title, description"
    order = " ORDER BY id" if for_index else ""
    with connect() as con:
        yield con.execute(f"SELECT {fields} FROM jobs WHERE {PUBLIC_SOURCE}{order}")


def reason_key(job_id: int) -> str:
    return f"judgement:{job_id}"


def _queue_rerank(con) -> None:
    owner = tenancy.user_id()
    enqueue_in(con, "rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)


def _save_meta(con, key: str, data: dict) -> None:
    con.execute("INSERT OR REPLACE INTO user_meta(owner,key,value) VALUES(?,?,?)",
                (tenancy.user_id(), key, json.dumps(data)))


def round_state(con: sqlite3.Connection | None = None) -> dict:
    if con is None:
        raw = meta_get(ROUND_KEY)
    else:
        row = con.execute("SELECT value FROM user_meta WHERE owner=? AND key=?",
                          (tenancy.user_id(), ROUND_KEY)).fetchone()
        raw = row[0] if row else None
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_reason(job_id: int, reason: str) -> bool:
    with connect() as con:
        if not job_state.record_reason(con, job_id, reason):
            return False
        state = round_state(con)
        if state.get("last_no") == job_id:
            _save_meta(con, ROUND_KEY, {**state, "last_no": None})
        _queue_rerank(con)
    return True


def save_vote(job_id: int, vote: int, *, rank: float | None, given: str | None, before: dict | None) -> None:
    """Commit a vote, daily answer if present and its worker pass together."""
    with connect() as con:
        job_state.record_vote(con, job_id, vote, rank=rank)
        if given:
            _save_answer(con, job_id, given, before or {})
        _queue_rerank(con)


def save_skip(job_id: int, given: str, before: dict) -> None:
    """Advance the daily round without casting a vote or scheduling a rerank."""
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute(
            f"SELECT 1 FROM jobs WHERE id=? AND {VISIBLE_SOURCE}", (job_id, import_source())
        ).fetchone():
            _save_answer(con, job_id, given, before)


def _save_answer(con, job_id: int, given: str, before: dict) -> None:
    state = round_state(con)
    asked = job_id in (state.get("ids") or [])
    _save_meta(con, reason_key(job_id), {
        "answer": given, "asked": asked, "rank_before": None, **before, "at": now_iso(),
    })
    job_events._add(con, job_id, "judgement", given, detail={"asked": asked})
    if not ANSWERS[given]:
        state["skipped"] = [*(state.get("skipped") or []), job_id][-MAX_SKIPPED:]
    state["last_no"] = job_id if given == "nee" else None
    if asked:
        state["ids"].remove(job_id)
        state["done"] = int(state.get("done") or 0) + 1
    _save_meta(con, ROUND_KEY, state)
