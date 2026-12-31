"""SQLite usage operations."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .. import tenancy
from .connection import connect, now


def record_usage(
    session_id: str | None,
    kind: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    agent: str | None = None,
) -> None:
    with connect() as con:
        con.execute(
            "INSERT INTO usage_log"
            "(session_id, kind, input_tokens, output_tokens, cost_usd, created_at, agent,owner) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                kind,
                input_tokens,
                output_tokens,
                cost_usd,
                now(),
                agent,
                tenancy.user_id(),
            ),
        )



def usage_total() -> dict:
    with connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(input_tokens),0) AS tin, "
            "COALESCE(SUM(output_tokens),0) AS tout, "
            "COALESCE(SUM(cost_usd),0) AS cost, COUNT(*) AS calls FROM usage_log WHERE owner=?",
            (tenancy.user_id(),),
        ).fetchone()
    return dict(row)



def daily_usage_calls(kind: str, owner: str | None = None) -> int:
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect() as con:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM usage_log WHERE owner=? AND kind=? AND created_at >= ?",
            (owner or tenancy.user_id(), kind, start),
        ).fetchone()
    return int(row["n"])


def daily_usage_cost(owner: str | None = None) -> float:
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(cost_usd),0) AS cost FROM usage_log "
            "WHERE owner=? AND created_at >= ?",
            (owner or tenancy.user_id(), start),
        ).fetchone()
    return float(row["cost"] or 0.0)


def daily_usage_tokens(owner: str | None = None) -> int:
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect() as con:
        row = con.execute(
            # Jev decisions cost a fraction of a cent per thousand; a full pass over all
            # vacancies must not use up the day's room for CVs and letters.
            "SELECT COALESCE(SUM(input_tokens+output_tokens),0) AS tokens FROM usage_log "
            "WHERE owner=? AND created_at >= ? AND kind <> 'systemone'",
            (owner or tenancy.user_id(), start),
        ).fetchone()
    return int(row["tokens"])


def usage_today_per_owner() -> list[dict]:
    """Per account today: the tokens its daily limit counts (Jev left out) and its Jev calls,
    so the overview measures each limit against what that limit actually counts."""
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    with connect() as con:
        rows = con.execute(
            "SELECT owner, "
            "COALESCE(SUM(CASE WHEN kind <> 'systemone' THEN input_tokens+output_tokens END),0) AS tokens, "
            # A single day is a small fraction of history. Otherwise SQLite
            # prefers a full scan in owner order to avoid a tiny GROUP BY sort.
            "SUM(kind = 'systemone') AS jev FROM usage_log WHERE likelihood(created_at >= ?,0.02) GROUP BY owner",
            (start,),
        ).fetchall()
    return [{"owner": row["owner"], "tokens": int(row["tokens"]), "jev": int(row["jev"] or 0)} for row in rows]


def usage_overview(days: int = 14) -> dict:
    """Totals for the whole installation; never split per person."""
    start = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with connect() as con:
        by_day = con.execute(
            "SELECT substr(created_at,1,10) AS day, COUNT(*) AS calls, "
            "COALESCE(SUM(input_tokens+output_tokens),0) AS tokens, "
            "COALESCE(SUM(cost_usd),0) AS cost FROM usage_log WHERE created_at >= ? "
            "GROUP BY day ORDER BY day DESC",
            (start,),
        ).fetchall()
        by_kind = con.execute(
            "SELECT kind, COUNT(*) AS calls, "
            "COALESCE(SUM(input_tokens+output_tokens),0) AS tokens, "
            "COALESCE(SUM(cost_usd),0) AS cost, "
            "SUM(CASE WHEN session_id GLOB 'reserved:*' OR session_id='unconfirmed' THEN 1 ELSE 0 END) AS held, "
            "COALESCE(SUM(COALESCE(cost_usd,0) = 0),0) AS unpriced FROM usage_log WHERE created_at >= ? "
            "GROUP BY kind ORDER BY tokens DESC",
            (start,),
        ).fetchall()
    return {"days": [dict(row) for row in by_day], "kinds": [dict(row) for row in by_kind]}


@dataclass(frozen=True)
class Ledger:
    """One account and transaction. Pricing policy stays in ai_budget."""

    con: sqlite3.Connection
    owner: str

    def blocked(self, day: str) -> bool:
        # Workers may still hold a captured identity after deactivation.
        # Standalone offline workspaces can predate the auth schema.
        with_accounts = self.con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        if with_accounts and not self.con.execute("SELECT 1 FROM users WHERE id=? AND active=1", (self.owner,)).fetchone():
            return True
        return bool(self.con.execute(
            "SELECT 1 FROM user_meta WHERE owner=? AND key='ai_ceiling_breach' AND value>=?",
            (self.owner, day),
        ).fetchone())

    def attempts(self, day: str) -> sqlite3.Cursor:
        return self.con.execute(
            "SELECT kind,cost_usd,input_tokens,output_tokens FROM usage_log WHERE owner=? AND created_at>=?",
            (self.owner, day),
        )

    def reserve(self, receipt: str, agent: str, kind: str, at: str, dollars: float, tokens: int) -> None:
        self.con.execute(
            "INSERT INTO usage_log(owner,session_id,agent,kind,created_at,cost_usd,input_tokens,output_tokens)"
            " VALUES(?,?,?,?,?,?,?,0)",
            (self.owner, receipt, agent, kind, at, dollars, tokens),
        )


@contextmanager
def ledger(owner: str, *, writing: bool = False) -> Iterator[Ledger]:
    with connect() as con:
        con.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
        yield Ledger(con, owner)


def settle(owner: str, receipt: str, before: int, after: int, dollars: float, *,
           uncertain: bool, breach_day: str | None) -> bool:
    with connect() as con:
        result = con.execute(
            "UPDATE usage_log SET session_id=?,input_tokens=?,output_tokens=?,cost_usd=? "
            "WHERE owner=? AND session_id=?",
            ("unconfirmed" if uncertain else None, before, after, dollars, owner, receipt),
        )
        if result.rowcount != 1:
            con.rollback()
            return False
        if breach_day:
            con.execute(
                "INSERT OR REPLACE INTO user_meta(owner,key,value) VALUES(?,'ai_ceiling_breach',?)",
                (owner, breach_day),
            )
        return True
