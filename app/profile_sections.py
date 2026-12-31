"""A profile is markdown in named sections: taking it apart and back, and the part of it
that may be shown to an AI or an employer."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator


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
        header = re.match(r"^\s*(#{1,2})\s+(.+)$", line)
        title = header[2].strip() if header else ""
        if header and (header[1] == "##" or seen_text or is_hidden_heading(title) or is_conversation(title)):
            if heading or any(part.strip() for part in lines):
                sections.append({"heading": heading, "text": "\n".join(lines).strip(), "level": level})
            heading, level = title, len(header[1])
            lines = []
        else:
            lines.append(line)
        seen_text = seen_text or bool(line.strip())
    if heading or any(part.strip() for part in lines):
        sections.append({"heading": heading, "text": "\n".join(lines).strip(), "level": level})
    _mark_visibility(sections)
    return sections


def section_body(text: str) -> str:
    """Keep pasted headings inside the section whose visibility the editor promised."""
    return "\n".join(re.sub(r"^\s*#{1,2}\s+", "### ", line) for line in text.splitlines())


def keeping(proposal: str, current: str, headings: tuple[str, ...]) -> str:
    """A proposal that leaves one of these parts out does not delete it: the part stays as it is."""
    parts = split_sections(proposal)
    def public_part(item: dict) -> bool:
        return item["heading"] in headings and not item["private"] and not item["conversation"]

    parts = [part for part in parts if not public_part(part) or part["text"].strip()]
    have = set()
    for part in parts:
        if not public_part(part):
            continue
        visible, _ = partition_body(part["text"], skip=(ANSWERS_HEADING.casefold(),))
        if visible:
            have.add(part["heading"])
        else:
            # A hidden-only duplicate would shadow the retained job in the CV editor.
            part["heading"] = f"Privé — {part['heading']}"
    missing = []
    for part in split_sections(current):
        if public_part(part) and part["heading"] not in have:
            visible, _ = partition_body(part["text"])  # save_draft carries the private lines separately
            if visible:
                missing.append({**part, "text": visible, "level": 2})
    # Keep the preamble first. Never append a CV under a private or interview parent.
    start = 1 if parts and not parts[0]["heading"] else 0
    return join_sections(parts[:start] + missing + parts[start:]) + "\n"


def join_sections(sections: list[dict]) -> str:
    """Preserve inherited privacy even if an edit removed or split the parent block."""
    parts = [{"level": 2, **item} for item in sections]
    _mark_visibility(parts)
    for old, part in zip(sections, parts, strict=True):
        if old.get("private") and not part["private"]:
            part["heading"] = f"Privé — {part['heading']}"
        elif old.get("conversation") and not part["conversation"] and not part["private"]:
            part["text"] = f"### {part['heading']}\n{part['text']}"
            part["heading"] = ANSWERS_HEADING
    return "\n\n".join(
        (f"{'#' * item.get('level', 2)} {item['heading']}\n" if item["heading"] else "") + item["text"]
        for item in parts
    )


ANSWERS_HEADING = "Uit het gesprek"

# One vocabulary for headings, plain-text CV labels and historical flattened answers.
_PRIVATE = re.compile(
    r"(?<![a-z])(?:priv[ée](?!kliniek)|(?:open[^a-z]+vragen|persoonsgegevens|persoonlijke[^a-z]+gegevens|"
    r"contactgegevens|geboorte(?:datum|plaats)|woonadres|adres|postcode)(?![a-z]))", re.IGNORECASE,
)


def _normalized(text: str) -> str:
    # Dropping all non-ASCII characters joins words across en dashes and bullets.
    plain = unicodedata.normalize("NFKD", text or "")
    return "".join(char for char in plain if not unicodedata.combining(char)).casefold()


def is_hidden_heading(heading: str) -> bool:
    """In a heading the privacy label can come last, as in 'Werk en privé'."""
    return bool(_PRIVATE.search(_normalized(heading)))


def _label(line: str) -> bool:
    """In prose a label must start a line or a flattened Word table cell."""
    plain = _normalized(line)
    return any(_PRIVATE.match(re.sub(r"^[^a-z]+", "", cell)) for cell in plain.split("|"))


# An unrecognised sibling ("Schulden", for example) does not end a private block.
_PUBLIC = {
    "gewenste functies", "uit het gesprek", "aanvullend", "energie en ritme", "afknappers",
    "kern", "verder", "profiel", "over mij", "samenvatting", "werk", "werkervaring", "ervaring",
    "opleiding", "opleidingen", "vaardigheden", "competenties", "talen", "cursussen", "certificaten",
    "interesses", "projecten", "zoekprofiel", "werkvoorkeuren", "vrijwilligerswerk", "motivatie",
}


def _heading(name: str) -> str:
    return " ".join(name.strip(" :#*_").casefold().split())


def is_conversation(name: str) -> bool:
    return _heading(name) == ANSWERS_HEADING.casefold()


def _public_heading(name: str) -> bool:
    return name.strip(" :#*").casefold() in _PUBLIC


def _mark_visibility(sections: list[dict]) -> list[str]:
    """Keep ambiguous siblings private, including during local edits and restoration.

    Returns, for each section, the line in an earlier section that keeps it private; empty
    when it is public or its own heading says so."""
    hidden, cause, causes = 0, "", []
    conversation = 0
    for part in sections:
        if part["level"] <= conversation:
            conversation = 0
        if not conversation and is_conversation(part["heading"]):
            conversation = part["level"]
        part["conversation"] = bool(conversation)
        own = is_hidden_heading(part["heading"])
        if own:
            cause = cause if hidden and part["level"] > hidden else ""
            hidden = min(hidden or 6, part["level"])
        elif hidden and part["level"] <= hidden and _public_heading(part["heading"]):
            hidden = 0
        part["private"] = bool(hidden)
        causes.append(cause if hidden and not own else "")
        label = "" if hidden else next(
            (line for line in part["text"].splitlines() if not _SUBHEADING.match(line) and _label(line)), "")
        if label:
            hidden, cause = part["level"], label
    return causes


def public_answer(text: str) -> str:
    """Project each answer before adding a prompt label or flattening Markdown."""
    safe, *cut = _PRIVATE.split(unicodedata.normalize("NFC", text), maxsplit=1)
    # Only a cut leaves loose heading marks behind; an answer that ends in "C#" keeps them.
    return " ".join(public_excerpt(safe.rstrip(" #*") if cut else safe, 2000).split())


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[#*]+", " ", text).split())


def left_out(text: str) -> bool:
    """Whether `public_answer` drops part of what was typed, so the caller can keep that elsewhere."""
    return _plain(public_answer(text)) != _plain(unicodedata.normalize("NFC", text))


_SUBHEADING = re.compile(r"^\s*(#{3,6})\s+(.*)$")


def body_lines(body: str, *, conversation: bool = False, skip: tuple[str, ...] = (),
               whole_lines: bool = False) -> Iterator[tuple[str, bool]]:
    """One visibility walk for prompts and local edits, in original line order."""
    hidden_level = 0
    for line in unicodedata.normalize("NFC", body).splitlines():
        found = _SUBHEADING.match(line)
        if hidden_level == 1 and not found and _public_heading(line):
            hidden_level = 0  # Plain-text CV exports often lose the Markdown markers.
        if not found and not hidden_level and (_label(line) or _heading(line) in skip):
            hidden_level = 1  # A flattened label hides the rest of the section.
        if found and hidden_level and len(found.group(1)) <= hidden_level and _public_heading(found.group(2)):
            hidden_level = 0
        if found and not hidden_level and (
            is_hidden_heading(found.group(2)) or _heading(found.group(2)) in skip
        ):
            hidden_level = len(found.group(1))
        if not hidden_level and (conversation or line.lstrip().startswith("**Antwoord:**") or "##" in line):
            marker = _PRIVATE.search(line)
            if marker:
                if not whole_lines:
                    yield line[:marker.start()], False
                    line = line[marker.start():]
                hidden_level = len(found[1]) if found else 1
        yield line, bool(hidden_level)


def partition_body(body: str, *, conversation: bool = False, skip: tuple[str, ...] = ()) -> tuple[str, str]:
    """Project public text and retain the excluded lines locally for consolidation."""
    kept: list[str] = []
    private: list[str] = []
    for line, hidden in body_lines(body, conversation=conversation, skip=skip):
        (private if hidden else kept).append(line)
    return "\n".join(kept).strip(), "\n".join(private).strip()


def _review_lines(part: dict) -> list[tuple[str, bool]]:
    """Include the whole source line locally. Never offer interview or private subtrees."""
    result = []
    protected = 1 if part["conversation"] else 0
    for line, hidden in body_lines(part["text"], conversation=part["conversation"], whole_lines=True):
        sub = _SUBHEADING.match(line)
        if sub and protected and len(sub[1]) <= protected and _public_heading(sub[2]):
            protected = 0
        if sub and is_conversation(sub[2]):
            protected = protected or len(sub[1])
        elif not sub and (is_conversation(line) or line.lstrip().startswith(("**Antwoord:**", "**Vraag:**"))):
            protected = 1
        if line.strip() and (part["private"] or hidden):
            result.append((line, bool(protected)))
        if not protected and sub and is_hidden_heading(sub[2]):
            # A hidden heading may itself be a job title. Never offer the text beneath it.
            protected = len(sub[1])
    return result


def unread(markdown: str, *, lines: bool = False) -> list[dict]:
    """For the person's own page, never for a prompt: each section AI does not read in full,
    with the text where reading stops or the earlier line that keeps the whole section apart."""
    sections, found = split_sections(markdown), []
    for part, cause in zip(sections, _mark_visibility(sections), strict=True):
        if not part["private"]:
            rest = partition_body(part["text"], conversation=part["conversation"])[1]
            cause = rest.splitlines()[0] if rest else ""
            # Display the matching phrase without splitting the stored heading.
            subheading = _SUBHEADING.match(cause)
            if subheading and not _label(subheading[2]) and (marker := _PRIVATE.search(cause)):
                cause = cause[marker.start():]
        if cause.strip():
            line = re.sub(r"^\s*(?:#{1,6}|[-*•])\s+", "", cause).strip()
            item = {"heading": part["heading"] or "Inleiding", "whole": part["private"], "line": line}
            if lines:
                item["hidden"] = _review_lines(part)
            found.append(item)
    return found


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
    skip = tuple(_heading(name) for name in skip)
    for section in split_sections(markdown):
        heading = section["heading"]
        if section["conversation"] and ANSWERS_HEADING.casefold() in skip:
            continue
        if section["private"] or _heading(heading) in skip:
            continue
        body, _ = partition_body(section["text"], conversation=section["conversation"], skip=skip)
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
