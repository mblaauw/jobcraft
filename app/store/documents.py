"""SQLite documents operations."""
from __future__ import annotations

import sqlite3

from .. import tenancy
from .connection import connect, now
from .jobs import PUBLIC_SOURCE

_VISIBLE = ("EXISTS (SELECT 1 FROM jobs j WHERE j.id=documents.job_id AND "
            f"({PUBLIC_SOURCE} OR j.source_id='import:'||documents.owner))")


def add_document(
    job_id: int,
    kind: str,
    version: int,
    docx_path: str,
    pdf_path: str | None,
    meta_json: str,
) -> int:
    with connect() as con:
        cursor = con.execute(
            "INSERT INTO documents(job_id, kind, version, docx_path, pdf_path, meta_json, created_at,owner) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (job_id, kind, version, docx_path, pdf_path, meta_json, now(), tenancy.user_id()),
        )
        assert cursor.lastrowid is not None  # successful INSERT into a rowid table
        return cursor.lastrowid



def list_documents(job_id: int) -> list:
    with connect() as con:
        return con.execute(
            f"SELECT * FROM documents WHERE job_id=? AND owner=? AND {_VISIBLE} ORDER BY kind, version DESC",
            (job_id, tenancy.user_id()),
        ).fetchall()



def document_kinds() -> dict[int, set[str]]:
    """Which kinds of document each vacancy of this account has, in one query for a whole board."""
    with connect() as con:
        rows = con.execute(
            f"SELECT DISTINCT job_id, kind FROM documents WHERE owner=? AND {_VISIBLE}", (tenancy.user_id(),)
        ).fetchall()
    found: dict[int, set[str]] = {}
    for row in rows:
        found.setdefault(row["job_id"], set()).add(row["kind"])
    return found


def get_document(document_id: int) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute(
            f"SELECT * FROM documents WHERE id=? AND owner=? AND {_VISIBLE}", (document_id, tenancy.user_id())
        ).fetchone()



def delete_document(document_id: int) -> sqlite3.Row | None:
    """Removes the row and returns it, so the caller can remove its files."""
    with connect() as con:
        row = con.execute(
            f"SELECT * FROM documents WHERE id=? AND owner=? AND {_VISIBLE}", (document_id, tenancy.user_id())
        ).fetchone()
        if row:
            con.execute("DELETE FROM documents WHERE id=? AND owner=?", (document_id, tenancy.user_id()))
        return row



def count_documents() -> int:
    with connect() as con:
        return con.execute(
            f"SELECT COUNT(*) AS n FROM documents WHERE owner=? AND {_VISIBLE}", (tenancy.user_id(),)
        ).fetchone()["n"]



def reserve_version(job_id: int, kind: str, minimum: int) -> int:
    # A failed render consumes its number. The transaction ends before rendering,
    # so a slow converter cannot hold up edits, other accounts or another writer.
    key = f"document_sequence:{job_id}:{kind}"
    with connect() as con:
        row = con.execute(
            "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value="
            "MAX(CAST(value AS INTEGER)+1,CAST(excluded.value AS INTEGER)) RETURNING value",
            (tenancy.user_id(), key, minimum),
        ).fetchone()
        return int(row["value"])
