"""Hand edits become a new immutable version; no AI call, no overwritten file."""

from __future__ import annotations

import difflib
import io
import json
import subprocess

from docx import Document

from . import (
    application_plan,
    config,
    docs,
    document_versions,
    llm_schemas,
    profile,
    runtime,
    store,
    tenancy,
)
from .docs import template_count
from .document_content import (
    STYLE_RULE,
    cv_lines,
    is_structured_cv,
    is_structured_letter,
    letter_lines,
)
from .util import now_iso, parse_json_object
from .workflows import _budget_reached
from .workspace_paths import document_file

REWRITE_STYLES = {
    "korter": "Maak de tekst duidelijk korter en behoud de sterkste punten.",
    "formeler": "Maak de toon formeler en zakelijker.",
}


def edit_problem(exc: Exception) -> str:
    """The checks speak English for the model; a person gets the rule in plain Dutch."""
    message = str(exc)
    if "strong point" in message:
        return "Houd evenveel sterke punten aan als in het voorbeeld, elk hoogstens 70 tekens."
    if "profile must" in message:
        return "Het profielstuk moet tussen 120 en 800 tekens lang zijn."
    if "rendered lines" in message:
        return "De brief past zo niet op één pagina. Maak hem wat korter."
    if "paragraph" in message:
        return "Schrijf minstens één alinea."
    return "Dit kon niet worden opgeslagen. Controleer de tekst en probeer het opnieuw."


def save_edited_version(job, kind: str, content: dict) -> int:
    docs.ensure_templates()
    with docs._generation_lock(tenancy.user_id(), job["id"], kind):
        with docs.template_lock():
            template_path = config.user_path(docs.CV_TEMPLATE, "templates")
            template_bytes = template_path.read_bytes() if template_path.exists() else None
        if kind == "resume":
            strong_count = (
                template_count(Document(io.BytesIO(template_bytes))) if template_bytes else 5
            )
            clean = docs.parse_cv_tailoring(json.dumps(content), strong_count)
        else:
            clean = {"paragraphs": docs.parse_letter(json.dumps(content))}
        directory = docs._job_dir(job)
        minimum = docs._next_document_version(directory, kind, store.list_documents(job["id"]))
        version = document_versions.reserve(job["id"], kind, minimum)
        stem = f"{kind}-v{version}"
        with document_versions.staging(directory) as work:
            docx_path = work / f"{stem}.docx"
            if kind == "resume":
                docs.render_cv(job, clean, docx_path, template_bytes=template_bytes)
            else:
                docs.render_letter(job, clean["paragraphs"], docx_path)
            pdf_path, pdf_error = None, None
            try:
                pdf_path = docs.convert_pdf(docx_path)
            except (subprocess.SubprocessError, OSError) as exc:
                pdf_error = type(exc).__name__
            meta = {
                "kind": kind,
                "version": version,
                "job_id": job["id"],
                "created_at": now_iso(),
                "edited": True,
                "content": clean,
                "pdf_error": pdf_error,
            }
            document_versions.publish(docx_path, pdf_path, meta)
    return version


def _public_copy(kind: str, content: dict) -> dict:
    """Only legacy document text. Check the whole document so a heading also hides later fields."""
    field = "strong_points" if kind == "resume" else "paragraphs"
    parts = list(content.get(field) or [])
    if kind == "resume":
        parts.insert(0, content.get("profile") or "")
    text = "\n".join(parts)
    if profile.public_excerpt(text, len(text)) != text.strip():
        raise ValueError("Je document bevat afgeschermde gegevens.")
    clean = [application_plan.public_facts(part) for part in parts]
    return {"profile": clean[0], field: clean[1:]} if kind == "resume" else {field: clean}


def rewrite(job, kind: str, content: dict, style: str) -> int | None:
    """Paid, on request only. The profile, plan and contact fields are never attached.

    Returns None when the AI is unavailable or the budget is spent.
    """
    manager = runtime.manager
    if manager is None or manager.client is None or _budget_reached():
        return None
    prompt = (
        f"Herschrijf dit document voor de vacature. {REWRITE_STYLES[style]} "
        f"Gebruik alleen feiten die er al in staan en verzin niets. {STYLE_RULE}\n\n"
        + application_plan.source_block(
            f"Vacature: {job['title']}\nDocument:\n{json.dumps(_public_copy(kind, content), ensure_ascii=False)}"
        )
        + "Antwoord met alleen JSON in precies dezelfde vorm."
    )
    if kind == "resume":
        text, usage = manager.generate(
            prompt,
            agent="cv_writer",
            schema=llm_schemas.cv_tailoring_model(
                len(content.get("strong_points") or [])
            ).model_json_schema(),
        )
    else:
        text, usage = manager.generate(prompt, agent="letter_writer")
    docs._record_generation_usage(kind, usage)
    return save_edited_version(job, kind, parse_json_object(text))


def _lines(content: dict) -> list[str]:
    if is_structured_cv(content):
        return cv_lines(content)
    if is_structured_letter(content):
        return letter_lines(content)
    return [content["profile"], *content["strong_points"]] if "profile" in content else list(
        content.get("paragraphs") or []
    )


def changes(old: dict, new: dict) -> list[dict]:
    """Whole lines added, removed or kept between two versions."""
    marks = {"+ ": "add", "- ": "del", "  ": "same"}
    return [
        {"kind": marks[line[:2]], "text": line[2:]}
        for line in difflib.ndiff(_lines(old), _lines(new))
        if line[:2] in marks
    ]


def comparable_ids(documents: list) -> set[int]:
    """Versions with saved text that have an earlier version with saved text to compare to."""
    seen: set[str] = set()
    found: set[int] = set()
    for row in sorted(documents, key=lambda item: item["version"]):
        if json.loads(row["meta_json"] or "{}").get("content"):
            if row["kind"] in seen:
                found.add(row["id"])
            seen.add(row["kind"])
    return found


def detail_context(documents: list) -> dict:
    """What the job page needs to offer the right next step for documents."""
    has_profile = profile.profile_exists()
    return {
        "documents_ready": tenancy.user_id() == tenancy.LEGACY_ID or has_profile,
        "needs_profile": not has_profile,
        "comparable": comparable_ids(documents),
    }


def remove(job_id: int, document_id: int) -> str | None:
    """Deletes one version and its files; returns its kind, or None when it is not yours."""
    row = store.get_document(document_id)
    if not row or row["job_id"] != job_id:
        return None
    store.delete_document(document_id)
    for fmt in ("docx", "pdf"):
        path = document_file(row[fmt + "_path"], fmt, missing_ok=True)
        if path is None:
            continue
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        for page in range(1, 5):
            path.with_name(f"{path.stem}-p{page}.png").unlink(missing_ok=True)
    return row["kind"]
