"""One allocation sequence per owner, vacancy and document kind, across processes."""
from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import config, store, tenancy


def reserve(job_id: int, kind: str, minimum: int) -> int:
    # A failed render consumes its number. The transaction ends before rendering,
    # so a slow converter cannot hold up edits, other accounts or another writer.
    key = f"document_sequence:{job_id}:{kind}"
    with store.connect() as con:
        row = con.execute(
            "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value="
            "MAX(CAST(value AS INTEGER)+1,CAST(excluded.value AS INTEGER)) RETURNING value",
            (tenancy.user_id(), key, minimum),
        ).fetchone()
        return int(row["value"])


@contextmanager
def staging(directory: Path) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir=directory, prefix=".pending-") as work:
        yield Path(work)


def publish(docx: Path, pdf: Path | None, meta: dict) -> int:
    """Link completed files without overwriting anything, then expose the row."""
    directory = docx.parent.parent
    payload = json.dumps(meta, ensure_ascii=False, indent=2)
    sidecar = docx.with_suffix(".json")
    sidecar.write_text(payload)
    linked = []
    try:
        for path in (docx, pdf, sidecar):
            if path is not None:
                target = directory / path.name
                os.link(path, target)
                linked.append(target)
        return store.add_document(
            meta["job_id"], meta["kind"], meta["version"],
            str((directory / docx.name).relative_to(config.DATA_DIR)),
            str((directory / pdf.name).relative_to(config.DATA_DIR)) if pdf else None,
            payload,
        )
    except Exception:
        for path in linked:
            path.unlink(missing_ok=True)
        raise
