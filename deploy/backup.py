#!/usr/bin/env python3
"""Back up Jobcraft's data folder on the host: the database plus every account's files.

    python3 deploy/backup.py --data data --dest ../jobcraft-backups --label daily --keep 14
    python3 deploy/backup.py --verify ../jobcraft-backups/jobcraft-daily-<stamp>.tgz

Standard library only, so it runs on the host without the app's environment. The
database is copied with SQLite's online backup, which is safe while the app writes,
and the copy must pass an integrity check before it is kept. Caches and the meaning
index are left out: the app rebuilds them. Secrets (.env.local) are never included.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

# Personal files have two layouts. The original account lives directly under data/.
KEEP = ("users", "profile", "jobs", "templates", "vacancy-readings", "sources.yaml")
COUNTED = ("users", "jobs", "job_states", "user_meta", "documents")
MANIFEST = "document-sha256.json"


def _safe_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != name
        or "\\" in name
        or any(part.startswith(".") for part in path.parts)
    ):
        raise ValueError("ongeldig pad in de reservekopie")
    return path


def _document_paths(con: sqlite3.Connection) -> set[str]:
    """Only trust document references in the jobs folder of their recorded owner."""
    paths = set()
    for owner, docx, pdf in con.execute("SELECT owner, docx_path, pdf_path FROM documents"):
        if not owner or len(_safe_path(owner).parts) != 1:
            raise ValueError("ongeldige documenteigenaar")
        base = PurePosixPath("jobs") if owner == "legacy" else PurePosixPath("users", owner, "jobs")
        for name, suffix in ((docx, ".docx"), (pdf, ".pdf")):
            if name is None and suffix == ".pdf":
                continue
            path = _safe_path(name or "")
            if not path.is_relative_to(base) or path.suffix.lower() != suffix:
                raise ValueError("ongeldig documentpad of verkeerde documenteigenaar")
            paths.add(name)
    return paths


def _manifest(database: Path, data: Path) -> bytes:
    with closing(sqlite3.connect(database)) as con:
        paths = _document_paths(con)
    hashes = {}
    root = data.resolve()
    for name in paths:
        path = root / name
        if path.resolve() != path or not path.is_file() or not path.stat().st_size:
            raise ValueError("document ontbreekt of is geen geldig bestand")
        with path.open("rb") as source:
            hashes[name] = hashlib.file_digest(source, "sha256").hexdigest()
    return json.dumps(hashes, sort_keys=True).encode()


def _published(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    # Never follow links or include staged uploads with temporary session metadata.
    if not (member.isfile() or member.isdir()):
        return None
    if any(part.startswith(".") for part in PurePosixPath(member.name).parts):
        return None
    return member


def _copy_database(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source, timeout=30)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
        result = copy.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"de kopie van de database is niet in orde: {result}")


def backup(data: Path, dest: Path, label: str, keep: int) -> Path:
    database = data / "app.db"
    if not database.exists():
        raise FileNotFoundError(f"geen database in {data}")
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = dest / f"jobcraft-{label}-{stamp}.tgz"
    with tempfile.TemporaryDirectory(dir=dest, prefix=".backup-") as work:
        copy = Path(work) / "app.db"
        _copy_database(database, copy)
        manifest = _manifest(copy, data)
        partial = Path(work) / final.name
        with tarfile.open(partial, "w:gz") as archive:
            archive.add(copy, arcname="app.db")
            info = tarfile.TarInfo(MANIFEST)
            info.size = len(manifest)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(manifest))
            for name in KEEP:
                if (data / name).exists():
                    archive.add(data / name, arcname=name, filter=_published)
        verify(partial)
        os.chmod(partial, 0o600)
        os.replace(partial, final)
    for old in sorted(dest.glob(f"jobcraft-{label}-*.tgz"), reverse=True)[keep:]:
        old.unlink()
    return final


def verify(path: Path) -> dict:
    """Read the actual archived bytes, including every referenced Word and PDF file."""
    with tempfile.TemporaryDirectory(prefix="jobcraft-verify-") as work:
        database = Path(work) / "app.db"
        names, hashes, expected = set(), {}, None
        with tarfile.open(path, "r|gz") as archive:
            for entry in archive:
                name = entry.name
                member_path = _safe_path(name)
                if name not in ("app.db", MANIFEST) and member_path.parts[0] not in KEEP:
                    raise ValueError("onverwacht pad in de reservekopie")
                if name in names or not (entry.isfile() or entry.isdir()):
                    raise ValueError("dubbel pad of ongeldig bestand in de reservekopie")
                names.add(name)
                if entry.isdir():
                    continue
                if name == "app.db":
                    with archive.extractfile(entry) as source, database.open("xb") as target:
                        shutil.copyfileobj(source, target)
                elif name == MANIFEST:
                    with archive.extractfile(entry) as source:
                        expected = json.load(source)
                elif member_path.suffix.lower() in (".docx", ".pdf") and entry.size:
                    with archive.extractfile(entry) as source:
                        hashes[name] = hashlib.file_digest(source, "sha256").hexdigest()
        if not isinstance(expected, dict):
            raise ValueError("documentmanifest ontbreekt of is ongeldig")
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            counts = {table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in COUNTED}
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError("de database is niet in orde")
            paths = _document_paths(con)
            if paths != expected.keys() or any(
                name not in hashes or hashes[name] != expected[name] for name in paths
            ):
                raise ValueError("document ontbreekt of wijkt af van het manifest")
    return {"integrity": integrity, "files": len(names), **counts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--dest", type=Path, default=Path("../jobcraft-backups"))
    parser.add_argument("--label", default="daily")
    parser.add_argument("--keep", type=int, default=14)
    parser.add_argument("--verify", type=Path, help="check an existing backup instead of making one")
    args = parser.parse_args(argv)
    if not args.label.isalnum() or args.keep < 1:
        parser.error("--label must be letters/digits and --keep at least 1")
    try:
        if args.verify:
            print(verify(args.verify))
            return 0
        made = backup(args.data, args.dest, args.label, args.keep)
    except Exception as error:  # cron mails/logs this line; a half backup is never left behind
        print(f"{datetime.now(UTC).isoformat()} backup mislukt: {error}", file=sys.stderr)
        return 1
    print(f"{datetime.now(UTC).isoformat()} backup ok: {made.name} ({made.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
