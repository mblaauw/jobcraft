"""Status reports for the SQLite task queue."""
import re
from datetime import UTC, datetime, timedelta

from .. import store

INTERRUPTED = "Onderbroken door een herstart."


def list_for_owner(owner: str, limit: int = 20) -> list[dict]:
    with store.connect() as con:
        rows = con.execute(
            "SELECT * FROM tasks WHERE owner=? ORDER BY id DESC LIMIT ?", (owner, limit)
        ).fetchall()
    return [dict(row) for row in rows]


def failures_overview(days: int = 7) -> list[dict]:
    """Failed work per kind. No error text or owner: admins may not see people's data."""
    start = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with store.connect() as con:
        rows = con.execute(
            "SELECT kind, COUNT(*) AS n, MAX(finished_at) AS last FROM tasks "
            "WHERE status='error' AND finished_at >= ? GROUP BY kind ORDER BY last DESC",
            (start,),
        ).fetchall()
    return [dict(row) for row in rows]


def waiting(kind: str, owner: str | None, key_prefix: str) -> bool:
    """Whether such work is still queued or running: slow, perhaps, but not lost."""
    escaped = key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with store.connect() as con:
        row = con.execute(
            "SELECT 1 FROM tasks WHERE kind=? AND owner IS ? AND dedupe_key LIKE ? ESCAPE '\\' "
            "AND status IN ('queued','running') LIMIT 1",
            (kind, owner, escaped + "%"),
        ).fetchone()
    return row is not None


def prune(days: int = 30) -> int:
    """Drop work that ended long ago: every poll for new work reads past the finished rows."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with store.connect() as con:
        return con.execute(
            "DELETE FROM tasks WHERE status NOT IN ('queued','running') AND COALESCE(finished_at, created_at) < ?",
            (cutoff,),
        ).rowcount


def open_count() -> int:
    """Work waiting or running right now."""
    with store.connect() as con:
        row = con.execute("SELECT COUNT(*) AS n FROM tasks WHERE status IN ('queued','running')").fetchone()
    return int(row["n"] or 0)


_EXCEPTION_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*(Error|Exception|Timeout|Warning)\b")


def failure_kinds(days: int = 7) -> list[dict]:
    """Failed work per kind that has not succeeded since for the same account, with the
    exception's name only: never its message, which may quote a person.

    `n` counts real failures, `interrupted` the runs a restart cut off; `error` names the
    latest real failure. Only the marker this module writes counts as a restart."""
    start = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with store.connect() as con:
        rows = con.execute(
            "SELECT kind, error, finished_at FROM tasks t WHERE status='error' AND finished_at >= ? "
            "AND NOT EXISTS (SELECT 1 FROM tasks d WHERE d.kind=t.kind AND d.owner IS t.owner "
            "AND d.status='done' AND d.id > t.id) ORDER BY id",
            (start,),
        ).fetchall()
    kinds: dict[str, dict] = {}
    for row in rows:
        error = (row["error"] or "").strip()
        item = kinds.setdefault(row["kind"], {"kind": row["kind"], "n": 0, "interrupted": 0, "error": ""})
        item["last"] = row["finished_at"]
        if error.startswith(INTERRUPTED):
            item["interrupted"] += 1
            continue
        match = _EXCEPTION_NAME.match(error)
        item.update(n=item["n"] + 1, error=match.group(0) if match else "")
    return sorted(kinds.values(), key=lambda item: item["last"] or "", reverse=True)


def get(task_id: int, *, owner: str | None = None) -> dict | None:
    with store.connect() as con:
        row = con.execute(
            "SELECT * FROM tasks WHERE id=? AND owner IS ?", (task_id, owner)
        ).fetchone()
    return dict(row) if row else None


def latest(kind: str, *, owner: str | None = None, key: str | None = None) -> dict | None:
    sql = "SELECT * FROM tasks WHERE kind=? AND owner IS ?"
    args = [kind, owner]
    if key is not None:
        sql += " AND dedupe_key=?"
        args.append(key)
    with store.connect() as con:
        row = con.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return dict(row) if row else None
