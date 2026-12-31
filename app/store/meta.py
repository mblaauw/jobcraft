"""SQLite meta operations."""
from __future__ import annotations

import json

from .. import tenancy
from .connection import connect

SHARED_KEYS = {
    "scan_status",
    "scan_summary",
    "ownership_v1",
    "token_df_total",
    "token_df_public_total",
    "token_df_catalogue",
    "scheduler_last_fire",
    "scheduler_not_before",
    "source_health",
    "digest_last_tick",
    "worker_heartbeat",
    "model_routes",
    "model_reasoning",
    "scan_schedule_enabled",
    "scan_schedule_times",
}


def count_event(name: str) -> None:
    """Simple per-account counters, so progress need not be queried by hand."""
    key = f"counter:{name}"
    with connect() as con:
        con.execute(
            "INSERT INTO user_meta(owner,key,value) VALUES (?,?,'1') "
            "ON CONFLICT(owner,key) DO UPDATE SET value=value+1", (tenancy.user_id(), key),
        )


def load_token_df() -> tuple[dict[str, int], int] | None:
    with connect() as con:
        con.execute("BEGIN")
        rows = con.execute("SELECT token, n FROM token_df").fetchall()
        total = con.execute("SELECT value FROM meta WHERE key='token_df_public_total'").fetchone()
    if total is None:
        return None
    return {row["token"]: int(row["n"]) for row in rows}, int(total["value"])


def common_tokens(words: set[str], share: float) -> set[str]:
    """The given words that occur in more than ``share`` of all vacancies."""
    if not words:
        return set()
    with connect() as con:
        total = con.execute("SELECT value FROM meta WHERE key='token_df_public_total'").fetchone()
        if total is None or not int(total["value"]):
            return set()
        listed = sorted(words)[:500]
        rows = con.execute(
            "SELECT token FROM token_df WHERE n > ? AND token IN (" + ",".join("?" for _ in listed) + ")",
            (share * int(total["value"]), *listed),
        ).fetchall()
    return {row["token"] for row in rows}



def save_token_df(counter: dict[str, int], total: int, stamp: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM token_df")
        con.execute("INSERT OR REPLACE INTO meta VALUES('token_df_catalogue',?)", (stamp,))
        con.execute("DELETE FROM meta WHERE key='token_df_total'")
        con.executemany(
            "INSERT INTO token_df(token, n) VALUES (?, ?)",
            [(token, int(count)) for token, count in counter.items()],
        )
        con.execute(
            "INSERT INTO meta(key,value) VALUES ('token_df_public_total',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(total),),
        )



def meta_like(prefix: str) -> list[tuple[str, str]]:
    """This account's settings whose key starts with a fixed prefix."""
    with connect() as con:
        rows = con.execute(
            "SELECT key, value FROM user_meta WHERE owner=? AND key >= ? AND key < ?",
            (tenancy.user_id(), prefix, prefix + "\U0010ffff"),
        ).fetchall()
    return [(row["key"], row["value"]) for row in rows]


def meta_get(key: str, default: str | None = None) -> str | None:
    with connect() as con:
        if key in SHARED_KEYS:
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        else:
            row = con.execute(
                "SELECT value FROM user_meta WHERE owner=? AND key=?", (tenancy.user_id(), key)
            ).fetchone()
    return row["value"] if row else default



def meta_set(key: str, value: str) -> None:
    with connect() as con:
        if key in SHARED_KEYS:
            con.execute(
                "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        else:
            con.execute(
                "INSERT INTO user_meta(owner,key,value) VALUES (?,?,?) ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                (tenancy.user_id(), key, value),
            )



def save_question(token: str, exchanges: list[dict]) -> None:
    """Discard responses that arrive after the person skipped the conversation."""
    owner = tenancy.user_id()
    with connect() as con:
        con.execute(
            "INSERT OR REPLACE INTO user_meta(owner,key,value) SELECT ?, 'start_questions', ? "
            "WHERE EXISTS (SELECT 1 FROM user_meta WHERE owner=? AND key='question_request' AND value=?)",
            (owner, json.dumps(exchanges, ensure_ascii=False), owner, token),
        )


def save_personal_settings(changes: dict[str, str]) -> None:
    """Apply a group of related account updates as one transaction."""
    if SHARED_KEYS.intersection(changes):
        raise ValueError("Shared settings cannot be written for a single account.")
    with connect() as con:
        con.executemany(
            "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
            [(tenancy.user_id(), key, value) for key, value in changes.items()],
        )
