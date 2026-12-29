"""A profile is markdown in named sections: taking it apart and back, and the part of it
that may be shown to an AI or an employer."""

from __future__ import annotations

import re
import unicodedata


def split_sections(markdown: str) -> list[dict]:
    """Split markdown on '# ' and '## ' headings; the preamble becomes heading ''.

    Level-one headings count too, except a public title on the first line: a pasted
    document often uses them for whole parts (notes, sources), and those must not run
    into the section above. The level is kept so that writing a section back leaves
    the person's own markup alone.
    """
    sections: list[dict] = []
    heading, level = "", 2
    lines: list[str] = []
    seen_text = False
    for line in (markdown or "").splitlines():
        marker = "## " if line.startswith("## ") else "# " if line.startswith("# ") and (seen_text or is_hidden_heading(line[2:])) else ""
        seen_text = seen_text or bool(line.strip())  # a "# " on the first line is the title
        if marker:
            if heading or any(part.strip() for part in lines):
                sections.append({"heading": heading, "text": "\n".join(lines).strip(), "level": level})
            heading, level = line[len(marker) :].strip(), len(marker) - 1
            lines = []
        else:
            lines.append(line)
    if heading or any(part.strip() for part in lines):
        sections.append({"heading": heading, "text": "\n".join(lines).strip(), "level": level})
    _mark_visibility(sections)
    return sections


def section_body(text: str) -> str:
    """Keep pasted headings inside the section whose visibility the editor promised."""
    return "\n".join(re.sub(r"^\s*#{1,2}\s+", "### ", line) for line in text.splitlines())


def join_sections(sections: list[dict]) -> str:
    """The reverse of split_sections, keeping each heading's level."""
    return "\n\n".join(
        (f"{'#' * item.get('level', 2)} {item['heading']}\n" if item["heading"] else "") + item["text"]
        for item in sections
    )


ANSWERS_HEADING = "Uit het gesprek"

# One vocabulary for headings, plain-text CV labels and historical flattened answers.
_PRIVATE = re.compile(
    r"(?<![a-z])(?:priv[ée](?!kliniek)|(?:open[^a-z]+vragen|persoonsgegevens|persoonlijke[^a-z]+gegevens|"
    r"contactgegevens|geboorte(?:datum|plaats)|woonadres|adres|postcode)(?![a-z]))", re.IGNORECASE,
)


# Hiding stays the rule. These are the known ordinary uses of a private word: "werk en privé" where
# the clause ends there, an employer, and job titles. Anything else is still treated as private.
_ORDINARY = re.compile(
    r"(?<![a-z])(?:werk|zakelijk)\s*(?:en|&|/|-)\s*priv[ée](?:\s*-?\s*balans(?![a-z])|(?=\s*(?:[,.;!?)]|$)))|"
    r"postcode\s*-?\s*loterij|"
    r"priv[ée]-?(?:chauffeur|detective|lera(?:ar|res)|docent|bankier|sector|kok|chef)(?:s|en)?(?![a-z])", re.IGNORECASE,
)


def _private(text: str) -> re.Match | None:
    """The first private word in the text that is not part of an ordinary phrase."""
    ordinary = [found.span() for found in _ORDINARY.finditer(text)]
    for found in _PRIVATE.finditer(text):
        if not any(start <= found.start() < end for start, end in ordinary):
            return found
    return None


def is_hidden_heading(heading: str) -> bool:
    """Treat a private label in any flattened Word table cell as applying to the row."""
    plain = unicodedata.normalize("NFKD", heading or "").encode("ascii", "ignore").decode().casefold()
    cells = [re.sub(r"^[^a-z]+", "", cell) for cell in plain.split("|")]
    # After an ordinary opening ("Postcode Loterij, …") a later private word still makes the cell a label.
    return any(_PRIVATE.match(cell) and _private(cell) for cell in cells)


# An unrecognised sibling ("Schulden", for example) does not end a private block.
_PUBLIC = {
    "gewenste functies", "uit het gesprek", "aanvullend", "energie en ritme", "afknappers",
    "kern", "verder", "profiel", "over mij", "samenvatting", "werk", "werkervaring", "ervaring",
    "opleiding", "opleidingen", "vaardigheden", "competenties", "talen", "cursussen", "certificaten",
    "interesses", "projecten", "zoekprofiel", "werkvoorkeuren", "vrijwilligerswerk", "motivatie",
}


def _public_heading(name: str) -> bool:
    return name.strip(" :#*").casefold() in _PUBLIC


def _mark_visibility(sections: list[dict]) -> None:
    """Keep ambiguous siblings private, including during local edits and restoration."""
    hidden = 0
    for part in sections:
        if is_hidden_heading(part["heading"]):
            hidden = min(hidden or 6, part["level"])
        elif hidden and part["level"] <= hidden and _public_heading(part["heading"]):
            hidden = 0
        part["private"] = bool(hidden)
        if not hidden and any(not _SUBHEADING.match(line) and is_hidden_heading(line) for line in part["text"].splitlines()):
            hidden = part["level"]


def public_answer(text: str) -> str:
    """Project each answer before adding a prompt label or flattening Markdown."""
    safe = unicodedata.normalize("NFC", text)
    marker = _private(safe)
    safe = safe[:marker.start()] if marker else safe
    return " ".join(public_excerpt(safe.rstrip(" #*"), 2000).split())


_SUBHEADING = re.compile(r"^(#{3,6})\s+(.*)$")


def partition_body(body: str, *, conversation: bool = False) -> tuple[str, str]:
    """Project public text and retain the excluded lines locally for consolidation."""
    kept, private = [], []
    hidden_level = 0
    for line in unicodedata.normalize("NFC", body).splitlines():
        found = _SUBHEADING.match(line)
        if hidden_level == 1 and _public_heading(line):
            hidden_level = 0  # Plain-text CV exports often lose the Markdown markers.
        if not found and not hidden_level and is_hidden_heading(line):
            hidden_level = 1  # A flattened label hides the rest of the section.
        if found and hidden_level and len(found.group(1)) <= hidden_level and _public_heading(found.group(2)):
            hidden_level = 0
        if found and not hidden_level and is_hidden_heading(found.group(2)):
            hidden_level = len(found.group(1))
        if not hidden_level and (conversation or line.startswith("**Antwoord:**") or "##" in line):
            marker = _private(line)
            if marker:
                kept.append(line[:marker.start()])
                line = line[marker.start():]
                hidden_level = 1
        (private if hidden_level else kept).append(line)
    return "\n".join(kept).strip(), "\n".join(private).strip()


def _shortened(chunk: str, room: int) -> str:
    """As much of a section as fits, ending on a whole paragraph or line."""
    if room < 200:
        return ""
    cut = chunk[:room]
    for mark in ("\n\n", "\n", ". "):
        at = cut.rfind(mark)
        if at >= room // 2:
            return cut[: at + (1 if mark == ". " else 0)].rstrip()
    return cut.rstrip()


def public_excerpt(markdown: str, max_chars: int = 6000, skip: tuple[str, ...] = (), fill: bool = False) -> str:
    """Sections safe for letters/CVs/matching: no private or open-questions blocks.

    Over the limit the text stops at the last section that fits whole. With `fill`, every
    section keeps a fair share instead, so one long section cannot push out all the others.
    """
    chunks: list[str] = []
    for section in split_sections(markdown):
        heading = section["heading"]
        if section["private"] or heading in skip:
            continue
        body, _ = partition_body(section["text"], conversation=heading.casefold() == ANSWERS_HEADING.casefold())
        if not body and not heading:
            continue
        chunks.append(f"## {heading}\n{body}".rstrip() if heading else body)
    truncated = False
    if fill and sum(len(chunk) for chunk in chunks) > max_chars:
        truncated = True
        room, left = max(0, max_chars - 2 * len(chunks)), len(chunks)  # the blank lines between them count
        share: dict[int, int] = {}
        for index in sorted(range(len(chunks)), key=lambda item: len(chunks[item])):
            share[index] = min(len(chunks[index]), room // left)
            room, left = room - share[index], left - 1
        chunks = [
            chunk if share[index] >= len(chunk) else _shortened(chunk, share[index])
            for index, chunk in enumerate(chunks)
        ]
        parts = [chunk for chunk in chunks if chunk]
    else:
        parts, total = [], 0
        for chunk in chunks:
            if total + len(chunk) > max_chars:
                truncated = True
                break
            parts.append(chunk)
            total += len(chunk)
    text = "\n\n".join(parts).strip()
    if truncated:
        text += "\n\n[profiel-excerpt afgekapt op veilige sectiegrens]"
    return text
