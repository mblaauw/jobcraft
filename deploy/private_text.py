"""Optional local overlap check for trusted historical Jobcraft files. Return counts only."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

from app import profile_sections

MAX_BYTES = 16 * 1024**2


def _normal(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def _private(text):
    for section in profile_sections.split_sections(text):
        body = section["text"]
        if not profile_sections.is_hidden_heading(section["heading"]):
            _, body = profile_sections.partition_body(body)
        for line in body.splitlines():
            value = _normal(line)
            if len(value) >= 24 and not line.startswith("#"):
                yield value


def _text(path: Path):
    if path.stat().st_size > MAX_BYTES:
        raise ValueError
    if path.suffix.lower() == ".docx":
        with zipfile.ZipFile(path) as archive:
            if len(archive.filelist) > 1000 or sum(i.file_size for i in archive.filelist) > 2 * MAX_BYTES:
                raise ValueError
            for name in archive.namelist():
                if name.startswith("word/") and name.endswith(".xml"):
                    xml = archive.read(name)
                    if b"<!DOCTYPE" in xml.upper():
                        raise ValueError
                    for paragraph in ElementTree.fromstring(xml).iter():
                        if paragraph.tag.endswith("}p"):
                            yield "".join(paragraph.itertext())
    elif path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path, strict=True)
        if len(reader.pages) > 100:
            raise ValueError
        for page in reader.pages:
            yield page.extract_text()
    else:
        yield path.read_text(encoding="utf-8")


def scan(root: Path, files: list[Path], *, database: bool) -> dict:
    """Compare exact normalized lines across owners. Never emit matched content or names."""
    counts = Counter()
    hidden, public = set(), []

    def learn(text):
        hidden.update(_private(text))
        public.append(profile_sections.public_excerpt(text, max_chars=len(text) * 2))

    # Missing, unsupported or WAL-backed databases are flagged separately in the inventory.
    if database:
        with closing(sqlite3.connect((root / "app.db").as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            for row in con.execute("SELECT profile_md FROM profiles"):
                learn(row[0])
    candidates = []
    for path in files:
        parts = path.relative_to(root).parts
        if path.name == "profile.md" or ("history" in parts and path.suffix == ".md"):
            try:
                learn(next(_text(path)))
            except (OSError, ValueError):
                counts["unreadable"] += 1
        elif (set(parts) & {"jobs", "ai-log", "vacancy-readings", "drafts"}
              and path.suffix.lower() in {".docx", ".pdf", ".json", ".jsonl", ".txt", ".md"}):
            candidates.append(path)
    counts["private_lines"] = len(hidden)

    def matches(text):
        comparable = _normal(text)
        return any(line in comparable for line in hidden)

    counts["public_projections_with_overlap"] = sum(matches(text) for text in public)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # malformed PDFs can include literal contents in warnings
    try:
        for path in candidates:
            try:
                contents = "\n".join(_text(path))
                if not contents.strip():
                    raise ValueError
                if path.suffix == ".json" and "drafts" in path.relative_to(root).parts:
                    # Private sections are expected in a proposal. Check only the public projection.
                    draft = json.loads(contents)
                    contents = profile_sections.public_excerpt(draft["profile_md"], max_chars=len(contents) * 2)
                counts["checked_outputs"] += 1
                counts["outputs_with_overlap"] += matches(contents)
            except Exception:
                counts["unreadable"] += 1
    finally:
        logging.disable(previous)
    return dict(counts)
