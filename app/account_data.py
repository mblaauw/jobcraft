"""Export or permanently delete everything belonging to one account."""

from __future__ import annotations

import io
import json
import logging
import shutil
import zipfile
from pathlib import Path

from . import account_lifecycle, config, tenancy
from . import store as store
from .auth.users import deactivation_problem
from .publication import published
from .store import account_records

# The first account shares its root with the database and *all* member workspaces.
_LEGACY_FILES = ("profile", "jobs", "templates", "ai-log", "activity")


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
    documents: set[str] = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        def write_table(table: str, rows: list[dict]) -> None:
            if table == "documents":
                documents.update(
                    row[field] for row in rows for field in ("docx_path", "pdf_path")
                    if row["job_id"] is not None and row[field]
                )
            name = "zelf_toegevoegde_vacatures" if table == "jobs" else table
            archive.writestr(f"gegevens/{name}.json", json.dumps(rows, ensure_ascii=False, indent=2))

        account_records.export_tables(owner, write_table)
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
        try:
            if workspace.exists():
                try:
                    shutil.rmtree(workspace)
                except OSError:  # a file in use or a full disk: try once more, then tell the operator where it is
                    shutil.rmtree(workspace, ignore_errors=True)
                    if workspace.exists():
                        logging.getLogger(__name__).error(
                            "De map van een verwijderd account kon niet worden weggehaald; verwijder hem met de hand: users/%s", owner)
        finally:
            if not account_records.checkpoint():
                logging.getLogger(__name__).warning("Checkpoint na accountverwijdering uitgesteld door actieve lezer.")


def _delete_rows(owner: str) -> None:
    problem = account_records.delete_rows(owner, deactivation_problem)
    if problem == "last_admin":
        raise account_lifecycle.AccountBusy("De laatste beheerder kan niet worden verwijderd.")
    if problem == "running":
        raise account_lifecycle.AccountBusy("Er loopt nog een taak. Wacht tot die klaar is en probeer het opnieuw.")
    if problem:
        raise account_lifecycle.AccountBusy("Dit account kan hier niet worden verwijderd.")
