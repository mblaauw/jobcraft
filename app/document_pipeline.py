"""From plan to finished document: write, check, have a recruiter read along, lay out."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from docx import Document
from pypdf import PdfReader

from . import (
    application_plan,
    config,
    docs,
    document_contact,
    document_design,
    document_letter,
    document_versions,
    standards,
    store,
    tenancy,
)
from .ai_budget import BudgetExceeded, budget_reached
from .document_content import (
    STYLE_RULE,
    CriticReview,
    CvContent,
    LetterContent,
    check_points,
    still_doubted,
)
from .document_content import (
    hard_problems as _hard_problems,
)
from .llm_client import LLMError
from .util import now_iso, now_local
from .workspace_edits import editing

log = logging.getLogger("jobcraft")

ACCEPT_SCORE = 85
OWN_LAYOUT = "eigen"
STYLE_KEY = "doc_style"
TONES = {
    "warmer": "Maak de toon warmer en persoonlijker, zonder overdreven te worden.",
    "zakelijker": "Maak de toon zakelijker en rustiger, en houd hem menselijk.",
    "korter": "Maak het duidelijk korter en houd alleen het sterkste over.",
    "gedurfder": "Maak het gedurfder en opvallender: een sterkere opening en een eigen stem.",
}


CHECKED = "nagekeken"  # a rewrite that takes the points under "Controleer dit" away
def _instruction(tone: str, meta: dict) -> str:
    if tone == CHECKED:
        points = "\n".join(f"- {item}" for item in check_points(meta.get("review") or {}))
        return (
            "Verander alleen wat nodig is zodat deze punten niet meer gelden: haal wat niet in de "
            "gegevens staat weg, of zeg alleen wat er wel staat. Houd de rest en de stem gelijk.\n"
            + application_plan.source_block(points)
        )
    return TONES[tone]


def _write_prompt(kind: str, job: dict, plan: dict, feedback: str = "", draft: dict | None = None) -> str:
    rules = standards.standards_block(("cv-brief-standaarden",))
    shape = (
        "Geef JSON met: headline, profile, highlights (3 of 4), experience (elk {role, organisation, "
        "period, bullets}), education (elk {title, organisation, period}), skills, languages. "
        # The same limits the answer is checked against: unsaid, a long career cost three paid tries.
        "Hoogstens 12 functies, 7 punten per functie, 8 opleidingen en 20 vaardigheden; een period "
        "is kort, zoals '2019 tot heden'. Bij meer functies, punten, opleidingen of vaardigheden "
        "selecteer je de relevantste en bij gelijke relevantie de recentste. Laat de rest weg. "
        "Voeg nooit functies samen."
        if kind == "resume"
        else "Geef JSON met: salutation, paragraphs (3 of 4 alinea's)."
    )
    revision = (
        f"\n\n## Je vorige versie\n{json.dumps(draft, ensure_ascii=False)}\n\n"
        f"## Commentaar van de recruiter\n{feedback}"
        if draft
        else ""
    )
    guidance = (
        "Beoordeel het commentaar aan de hand van de feiten. Behoud de eigen stem en haal "
        "ongefundeerde beweringen weg.\n" if draft else ""
    )
    return application_plan.source_block(
        f"## Vacature\n{job.get('title')} bij {job.get('company') or 'onbekende organisatie'}\n"
        f"{str(job.get('description') or '')[:7000]}\n\n"
        f"## Bronmateriaal over de persoon (de enige toegestane feiten)\n"
        f"{application_plan.person_source(plan)}\n\n"
        f"## Sollicitatieplan\n{application_plan.writing_brief(plan)}{revision}"
    ) + f"{rules}\n\n{STYLE_RULE}\n{guidance}{shape}"


def _critic_prompt(kind: str, job: dict, plan: dict, content: dict, hard: list[str]) -> str:
    known = f"\n\nAl automatisch gevonden, neem dit mee: {'; '.join(hard)}" if hard else ""
    return application_plan.source_block(
        f"## Vacature\n{job.get('title')} bij {job.get('company') or 'onbekende organisatie'}\n"
        f"{str(job.get('description') or '')[:6000]}\n\n"
        f"## Toegestane feiten over de persoon\n{application_plan.person_source(plan)}\n\n"
        f"## Toegestane feiten over de werkgever\n"
        f"{json.dumps((plan.get('research') or {}).get('employer_facts') or [], ensure_ascii=False)}\n"
        f"Contactpersoon: {(plan.get('research') or {}).get('contact_person') or 'onbekend'}\n\n"
        f"## Te beoordelen\n{json.dumps(content, ensure_ascii=False)}{known}"
    ) + (
        f"Dit is een {'cv' if kind == 'resume' else 'motivatiebrief'}.\n{STYLE_RULE}\n"
        "Geef JSON met: score, first_impression (wat een recruiter in zes seconden ziet), strongest, "
        "unsupported, fixes."
    )


def write_reviewed(mgr, job: dict, kind: str, plan: dict, emit=lambda stage: None, *, revision: str | None = None) -> tuple[dict, dict]:
    """A draft, a critical read, and one revision when it needs it. Returns content and review."""
    agent, model = ("cv_writer", CvContent) if kind == "resume" else ("letter_writer", LetterContent)
    ref = f"job:{job['id']}"
    source = application_plan.person_source(plan)
    call = partial(application_plan.call_json, revision=revision, expected_profile=application_plan.profile_key(source))
    emit("cv" if kind == "resume" else "letter")
    content = call(mgr, _write_prompt(kind, job, plan), agent=agent, model=model, ref=ref)
    employer = application_plan.employer_source(job, plan)
    hard = _hard_problems(kind, content, source, employer, final=False)
    if budget_reached():
        return content, {"score": None, "warnings": _hard_problems(kind, content, source, employer)}
    def paid(step: str, prompt: str, **how) -> dict | None:
        """None when this step failed: the text that is already written and paid for is kept."""
        try:
            return call(mgr, prompt, ref=ref, **how)
        except application_plan.Outdated:
            raise
        except (ValueError, LLMError, BudgetExceeded):  # the budget can run out between the look and the call
            log.warning("document %s failed for job %s; the finished text is kept", step, job["id"])
            return None

    def critique() -> dict | None:
        emit("review")
        return paid("check", _critic_prompt(kind, job, plan, content, hard), agent="doc_critic", model=CriticReview)

    review = critique()
    if review is None:
        return content, {"score": None, "warnings": _hard_problems(kind, content, source, employer)}
    if (hard or review["unsupported"] or review["score"] < ACCEPT_SCORE) and not budget_reached():
        emit("revise")
        notes = "\n".join(f"- {item}" for item in [*hard, *review["unsupported"], *review["fixes"]])
        better = paid("rewrite", _write_prompt(kind, job, plan, notes, content), agent=agent, model=model)
        better_hard = _hard_problems(kind, better, source, employer, final=False) if better else hard
        if better and len(better_hard) <= len(hard):
            content, hard = better, better_hard
            review = {"score": None}  # the previous review applied to a different draft
            if not budget_reached():
                review = critique() or review
    return content, {**review, "warnings": _hard_problems(kind, content, source, employer)}


# ---------------------------------------------------------------- layout and versions


def preferred_style() -> dict:
    try:
        saved = json.loads(store.meta_get(STYLE_KEY) or "{}")
    except ValueError:
        saved = {}
    return {
        "design": saved.get("design") or document_design.DEFAULT_DESIGN,
        "colour": saved.get("colour") or document_design.DEFAULT_COLOUR,
    }


def own_layout_available() -> bool:
    from . import cv_uploads

    path = config.user_path(docs.CV_TEMPLATE, "templates")
    if not path.exists() or cv_uploads.is_generated():
        return False
    try:
        docs.require_public(Document(str(path)))
        return True
    except (OSError, ValueError):
        return False


def _pages(pdf: Path | None) -> int:
    if not pdf:
        return 0
    try:
        return len(PdfReader(str(pdf)).pages)
    except Exception:
        return 0


def _convert(docx_path: Path) -> tuple[Path | None, str | None]:
    error = None
    for _attempt in range(2):  # the converter sometimes fails once when two documents start it together
        try:
            return docs.convert_pdf(docx_path), None
        except (subprocess.SubprocessError, OSError) as exc:
            error = type(exc).__name__
    return None, error


def _render_own(job: dict, content: dict, docx_path: Path, contact: dict) -> None:
    raw = config.user_path(docs.CV_TEMPLATE, "templates").read_bytes()
    count = docs.template_count(Document(io.BytesIO(raw)))
    points = [*content["highlights"], *content["skills"]][:count]
    points += [""] * (count - len(points))
    docs.render_cv(job, {"profile": content["profile"], "strong_points": points}, docx_path, template_bytes=raw, contact=contact)


def _render_fitted(kind: str, job: dict, content: dict, docx_path: Path, design: str, colour: str, language: str, contact: dict):
    """Tighten step by step until it fits; a long career may take a second CV page."""
    date_line = ", ".join(
        part for part in (contact.get("place"), now_local().strftime("%d-%m-%Y")) if part
    )
    if kind == "resume" and design == OWN_LAYOUT:
        _render_own(job, content, docx_path, contact)
        pdf, error = _convert(docx_path)
        return pdf, error, _pages(pdf)

    def attempt(density: int):
        the_look = document_design.look(design, colour, density)
        if kind == "resume":
            document_design.render_cv(content, contact, docx_path, the_look, language=language)
        else:
            document_letter.render_letter(content, contact, job, date_line, docx_path, the_look, language=language)
        return _convert(docx_path)

    pdf, error = None, None
    for density in range(len(document_design.DENSITIES)):
        pdf, error = attempt(density)
        if _pages(pdf) <= 1:
            return pdf, error, _pages(pdf)
    if kind == "resume":
        for density in range(1, len(document_design.DENSITIES)):  # two comfortable pages beat one unreadable one
            pdf, error = attempt(density)
            if _pages(pdf) <= 2:
                break
    return pdf, error, _pages(pdf)


OLD_STORY = "Deze versie kan privégegevens of een verwijderd verhaal bevatten. Schrijf eerst een nieuwe tekst vanuit je plan."


def can_rewrite(meta: dict) -> bool:
    return (
        meta.get("story_revision", "") == (store.meta_get(application_plan.REMOVED_AT) or "")
        and meta.get("profile_key") == application_plan.profile_key()
    )


def checked_review(content: dict, review: dict | None) -> dict:
    if not review:
        return {}
    key = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if review.get("content_digest", key) != key:
        return {}
    return {**review, "content_digest": key}


def save_version(
    job: dict,
    kind: str,
    content: dict,
    *,
    design: str | None = None,
    colour: str | None = None,
    review: dict | None = None,
    extra: dict | None = None,
    generated_at_revision: str | None = None,
) -> dict:
    """Always a new file: a generated document is never overwritten."""
    style = preferred_style()
    design = design or style["design"]
    colour = colour or style["colour"]
    plan = application_plan.load(job["id"]) or {}
    language = (plan.get("research") or {}).get("language", "nl")
    directory = docs._job_dir(job)
    docs._job_json(job, directory)
    minimum = docs._next_document_version(directory, kind, store.list_documents(job["id"]))
    version = document_versions.reserve(job["id"], kind, minimum)
    stem = f"{kind}-v{version}"
    contact = document_contact.for_document()
    with document_versions.staging(directory) as work:
        docx_path = work / f"{stem}.docx"
        pdf, pdf_error, pages = _render_fitted(kind, job, content, docx_path, design, colour, language, contact)
        meta = {
            "format": 2,
            "kind": kind,
            "version": version,
            "job_id": job["id"],
            "created_at": now_iso(),
            "content": content,
            "design": design,
            "colour": colour,
            "language": language,
            "pages": pages,
            "review": checked_review(content, review) if design != OWN_LAYOUT else {},
            "story_revision": store.meta_get(application_plan.REMOVED_AT) or "",
            "profile_key": application_plan.profile_key(),
            "angle": plan.get("angle"),
            "pdf_error": pdf_error,
            "contact_key": document_contact.key(contact),
            **(extra or {}),
        }
        with editing():
            if generated_at_revision is not None and generated_at_revision != (store.meta_get(application_plan.REMOVED_AT) or ""):
                raise ValueError(OLD_STORY)
            if generated_at_revision is not None and meta["profile_key"] != application_plan.profile_key():
                raise ValueError("Je profiel is intussen gewijzigd. Maak het plan opnieuw.")
            document_id = document_versions.publish(docx_path, pdf, meta)
    return {"id": document_id, "version": version, "meta": meta}


def create(mgr, job: dict, kind: str, emit=lambda stage: None) -> dict:
    """Write one document from the plan, making the plan first when there is none."""
    revision = store.meta_get(application_plan.REMOVED_AT) or ""
    plan = application_plan.load(job["id"])
    if not plan or plan.get("needs_strategy"):
        plan = application_plan.make(mgr, job, emit)
    with docs._generation_lock(tenancy.user_id(), job["id"], kind):
        profile_key = application_plan.profile_key()
        content, review = write_reviewed(mgr, job, kind, plan, emit, revision=revision)
        if revision != (store.meta_get(application_plan.REMOVED_AT) or ""):
            raise ValueError(OLD_STORY)
        emit("layout")
        return save_version(job, kind, content, review=review, generated_at_revision=revision,
                            extra={"profile_key": profile_key})


def create_all(mgr, job: dict, kinds: tuple[str, ...], emit=lambda stage: None) -> int | None:
    """CV and letter at the same time, from one plan, so nobody waits for them in turn."""
    plan = application_plan.load(job["id"])
    if not plan or plan.get("needs_strategy"):
        application_plan.make(mgr, job, emit)
    if len(kinds) == 1:
        return create(mgr, job, kinds[0], emit)["version"]
    with ThreadPoolExecutor(max_workers=len(kinds)) as pool:
        futures = {kind: pool.submit(tenancy.capture(create), mgr, job, kind, emit) for kind in kinds}
    version, done, failed, cause = None, [], [], None
    for kind, future in futures.items():
        try:
            version = future.result()["version"]
            done.append(kind)
        except Exception as exc:
            failed.append(kind)
            cause = exc
    if failed and done:
        raise Partly(done, failed) from cause
    if cause:
        raise cause
    return version


class Partly(RuntimeError):
    """One document was written and saved, another failed: say which, and redo only that one."""

    def __init__(self, done: list[str], failed: list[str]):
        super().__init__(f"written: {done}; failed: {failed}")
        self.done, self.failed = done, failed


def retone(mgr, job: dict, kind: str, content: dict, meta: dict, tone: str) -> dict:
    """Paid, on request. The same fact checks apply as to a first draft."""
    plan = application_plan.load(job["id"]) or {}
    agent, model = ("cv_writer", CvContent) if kind == "resume" else ("letter_writer", LetterContent)
    if not can_rewrite(meta):
        raise ValueError(OLD_STORY)
    prompt = _write_prompt(kind, job, plan, draft=content) + "\n" + _instruction(tone, meta)
    with docs._generation_lock(tenancy.user_id(), job["id"], kind):
        better = application_plan.call_json(
            mgr, prompt, agent=agent, model=model, ref=f"job:{job['id']}",
            revision=meta.get("story_revision", ""), expected_profile=meta["profile_key"],
        )
        source = application_plan.person_source(plan)
        return save_version(
            job,
            kind,
            better,
            design=None if meta.get("design") == OWN_LAYOUT else meta.get("design"),
            colour=meta.get("colour"),
            review={"score": None, "warnings": _hard_problems(kind, better, source, application_plan.employer_source(job, plan)), "unsupported": still_doubted(meta.get("review") or {}, better)},
            extra={"tone": tone, "profile_key": meta["profile_key"]}, generated_at_revision=meta.get("story_revision", ""),
        )
