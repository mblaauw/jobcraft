"""Publish a task and its initial status in one SQLite transaction."""

import json
import sqlite3
from typing import Any

from .. import store, tenancy

AGAIN = "_again"


def enqueue(
    kind: str,
    *,
    owner: str | None,
    payload: dict[str, Any] | None = None,
    dedupe_key: str | None = None,
    follow: bool = False,
    active_only: bool = False,
    pending: dict[str, str] | None = None,
) -> int:
    """Deduplicate queued work. Follow a running pass if its inputs changed.
    Fan-out callers use active_only and receive zero if the owner has since gone away."""
    with store.connect() as con:
        if pending or active_only:
            con.execute("BEGIN IMMEDIATE")
        if pending:
            if owner is None or owner != tenancy.user_id():
                raise ValueError("A task status must belong to the current account")
            prior = con.execute(
                "SELECT id,owner FROM tasks WHERE dedupe_key=? AND status IN ('queued','running')", (dedupe_key,)
            ).fetchone()
            if prior is not None:
                if prior["owner"] != owner:
                    raise ValueError("dedupe key belongs to another owner")
                return int(prior["id"])
        if active_only and not con.execute("SELECT 1 FROM users WHERE id=? AND active=1", (owner,)).fetchone():
            return 0
        task_id = enqueue_in(con, kind, owner=owner, payload=payload, dedupe_key=dedupe_key, follow=follow)
        if pending:
            con.executemany(
                "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) "
                "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                ((owner, key, value) for key, value in pending.items()),
            )
        return task_id


def enqueue_in(
    con: sqlite3.Connection,
    kind: str,
    *,
    owner: str | None,
    dedupe_key: str | None,
    follow: bool,
    payload: dict[str, Any] | None = None,
) -> int:
    """The caller commits the input change and its required work together."""
    row = con.execute(
        "INSERT INTO tasks(owner, kind, payload_json, dedupe_key, created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(dedupe_key) WHERE status IN ('queued','running') "
        "DO UPDATE SET payload_json=CASE WHEN ? AND tasks.status='running' "
        f"THEN json_set(tasks.payload_json,'$.{AGAIN}',1) ELSE tasks.payload_json END "
        "RETURNING id, owner",
        (owner, kind, json.dumps(payload or {}, ensure_ascii=False), dedupe_key, store.now(), follow),
    ).fetchone()
    if row["owner"] != owner:
        raise ValueError("dedupe key belongs to another owner")
    return int(row["id"])


def enqueue_cv(kind: str, pending: dict[str, str], after_import: int | None) -> bool:
    owner = tenancy.user_id()
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        busy = con.execute(
            "SELECT 1 FROM tasks WHERE owner=? AND kind IN ('cv_import','cv_coach') "
            "AND status IN ('queued','running') AND id IS NOT ?", (owner, after_import),
        ).fetchone()
        if busy:
            return False
        enqueue_in(con, f"cv_{kind}", owner=owner, dedupe_key=f"cv:{owner}:{kind}", follow=False)
        con.executemany(
            "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
            ((owner, key, value) for key, value in pending.items()),
        )
    return True
