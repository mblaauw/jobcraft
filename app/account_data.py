"""Export or permanently delete everything belonging to one account."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

from . import account_lifecycle, config, store, tenancy
from .auth.users import deactivation_problem
from .publication import job_reference, published
from .store.jobs import JOB_FIELDS, VISIBLE_SOURCE

# Sign-in data is never part of an export.
_NOT_EXPORTED = {"auth_sessions", "users"}
_SHARED = {"jobs", "meta", "sources", "source_configs", "token_df"}
# The first account shares its root with the database and *all* member workspaces.
_LEGACY_FILES = ("profile", "jobs", "templates", "ai-log", "activity")


def _owned_tables(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Read from the live schema, so a future table cannot be silently forgotten."""
    tables = [
        row["name"]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if not row["name"].startswith("sqlite_")
    ]
    owned = []
    for table in tables:
        columns = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()}
        if "owner" in columns:
            owned.append((table, "owner"))
        elif "user_id" in columns:
            owned.append((table, "user_id"))
    return owned


def _workspace() -> Path:
    root = config.DATA_DIR / "users"
    path = config.workspace_dir()
    if (
        path.parent != root
        or path.name in ("", ".", "..")
        or root.is_symlink()
        or path.is_symlink()
    ):
        raise ValueError("Dit account heeft geen eigen map.")
    return path


def _export_files(archive: zipfile.ZipFile, owner: str, documents: set[str]) -> None:
    if owner == tenancy.LEGACY_ID:
        workspace = config.DATA_DIR
        roots = [workspace / name for name in _LEGACY_FILES]
    else:
        workspace = _workspace()
        roots = [workspace]
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(workspace)
            # Raw sidecars, orphaned previews and unassigned job folders are not evidence
            # of ownership. Current document metadata is already in the database export.
            if relative.parts[0] == "jobs" and path.relative_to(config.DATA_DIR).as_posix() not in documents:
                continue
            if not published(relative.parts, own_logs=True):
                continue
            if not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1:
                archive.write(path, f"bestanden/{relative.as_posix()}")


def export_zip() -> bytes:
    owner = tenancy.user_id()
    buffer = io.BytesIO()
    documents = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        with store.connect() as con:
            con.execute("BEGIN")
            foreign = {row[0] for row in con.execute(
                "SELECT id FROM jobs WHERE source_id LIKE 'import:%' AND source_id<>?", (store.import_source(owner),)
            )}
            for table, column in _owned_tables(con):
                if table in _NOT_EXPORTED:
                    continue
                sql = f'SELECT * FROM "{table}" WHERE "{column}"=?'
                params = [owner]
                if table in {"job_states", "documents", "feedback", "job_events"}:
                    sql += f" AND (job_id IS NULL OR job_id IN (SELECT id FROM jobs WHERE {VISIBLE_SOURCE}))"
                    params.append(store.import_source(owner))
                elif table == "feedback_profiles":
                    sql += " AND CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.public_corpus')=1 ELSE 0 END"
                elif table == "user_meta":
                    sql += " AND key NOT GLOB 'invite:*'"
                    # Old ownership migrations copied shared metadata wholesale.
                    sql += (" AND (key NOT GLOB 'job_facts:*' OR key IN "
                            "(SELECT 'job_facts:'||id FROM jobs WHERE source_id=?))")
                    params.append(store.import_source(owner))
                rows = con.execute(sql, params).fetchall()
                if table == "documents":
                    documents = {row[field] for row in rows for field in ("docx_path", "pdf_path")
                                 if row["job_id"] is not None and row[field]}
                if table == "user_meta" and foreign:
                    rows = [r for r in rows if job_reference(r["key"]) not in foreign]
                archive.writestr(
                    f"gegevens/{table}.json",
                    json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2),
                )
            imported = con.execute(
                f"SELECT {','.join(JOB_FIELDS)} FROM jobs WHERE source_id=?", (store.import_source(owner),)
            ).fetchall()
            archive.writestr(
                "gegevens/zelf_toegevoegde_vacatures.json",
                json.dumps([dict(row) for row in imported], ensure_ascii=False, indent=2),
            )
        _export_files(archive, owner, documents)
    return buffer.getvalue()


def delete_account() -> None:
    """Remove rows first, then files; a failed file removal leaves nothing readable by login."""
    owner = tenancy.user_id()
    if owner == tenancy.LEGACY_ID:
        raise ValueError("Het oorspronkelijke account kan hier niet worden verwijderd.")
    workspace = _workspace()
    with account_lifecycle.access(owner, delete=True):
        _delete_rows(owner)
        if workspace.exists():
            shutil.rmtree(workspace)


def _delete_rows(owner: str) -> None:
    with store.connect() as con:
        # Serialize the active-work check with claim_next and the last-admin check
        # with other administrative changes. Queued work is removed in this transaction.
        con.execute("BEGIN IMMEDIATE")
        problem = deactivation_problem(con, owner)
        if problem == "last_admin":
            raise account_lifecycle.AccountBusy("De laatste beheerder kan niet worden verwijderd.")
        if problem:
            raise account_lifecycle.AccountBusy("Dit account kan hier niet worden verwijderd.")
        if con.execute("SELECT 1 FROM tasks WHERE owner=? AND status='running' LIMIT 1", (owner,)).fetchone():
            raise account_lifecycle.AccountBusy("Er loopt nog een taak. Wacht tot die klaar is en probeer het opnieuw.")
        con.execute("PRAGMA defer_foreign_keys=ON")
        for table, column in _owned_tables(con):
            if table not in _SHARED:
                con.execute(f'DELETE FROM "{table}" WHERE "{column}"=?', (owner,))
        private = [
            row["id"]
            for row in con.execute(
                "SELECT id FROM jobs WHERE source_id=?", (store.import_source(owner),)
            ).fetchall()
        ]
        con.executemany("DELETE FROM meta WHERE key=?", [(f"job_facts:{i}",) for i in private])
        con.execute(
            "DELETE FROM job_states WHERE job_id IN (SELECT id FROM jobs WHERE source_id=?)",
            (store.import_source(owner),),
        )
        con.execute("DELETE FROM jobs WHERE source_id=?", (store.import_source(owner),))
        con.execute("DELETE FROM users WHERE id=?", (owner,))
