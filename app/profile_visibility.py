"""Explicit work-line copies. Profile text itself never grants permission to bypass privacy."""

from __future__ import annotations

import re

from . import cv_text, profile_sections


def _fully_visible(body: str) -> bool:
    """Check both projections using the same rules as matching and document writing."""
    return all(profile_sections.partition_body(body, skip=skip) == (body, "")
               for skip in ((), (profile_sections.ANSWERS_HEADING.casefold(),)))


def review(markdown: str) -> list[dict]:
    """Server-owned choices. Only ambiguous cuts, never a private section or interview."""
    items = profile_sections.unread(markdown, lines=True)
    if not items:
        return []
    public = set(profile_sections.public_excerpt(markdown, 2 * len(markdown) + 100).splitlines())
    for i, item in enumerate(items):
        choices = []
        for j, (raw, protected) in enumerate(item.pop("hidden")):
            # Show the exact single line to be added, without Markdown heading or table delimiters.
            text = re.sub(r"^\s*(?:#{1,6}|[-*•])\s+", "", raw).strip()
            text = re.sub("[|\uff5c]", "—", text)
            copy = f"Werk: {text}"
            allowed = (text and not protected and "##" not in text and cv_text.redact(text) == text
                       and not any(ord(c) < 32 for c in text) and _fully_visible(copy))
            choices.append({"id": f"{i}-{j}", "raw": raw, "preview": copy if allowed else "",
                            "shared": bool(allowed and copy in public)})
        item["choices"] = choices
    return items


def share(markdown: str, selected: set[str]) -> str | None:
    """Append a separate public section. Never rewrite a private boundary or create CV roles."""
    copies = {choice["id"]: choice["preview"] for item in review(markdown) for choice in item["choices"]
              if choice["preview"] and not choice["shared"]}
    if not selected or not selected.issubset(copies):
        return None
    lines = dict.fromkeys(text for key, text in copies.items() if key in selected)
    last = profile_sections.split_sections(markdown)[-1]
    # "Verder" is already a public boundary at level one and is outside the
    # structured CV. Only extend a simple block of work lines, never an interview.
    append = (last["heading"] == "Verder" and not last["private"] and not last["conversation"]
              and _fully_visible(last["text"])
              and all(line.startswith("Werk: ") for line in last["text"].splitlines() if line.strip()))
    header = "" if append else "# Verder\n"
    return markdown.rstrip("\r\n") + "\n\n" + header + "\n".join(lines) + "\n"
