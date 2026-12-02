"""The plan behind one application: what they want, your proof, and the story to tell."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from . import employer_research, profile, standards, store
from .llm_client import LLMError
from .util import now_iso, now_local, parse_json_object

STORIES = "doc_stories"
REMOVED_AT = "story_removed_at"
MAX_STORIES = 20
# Constraints that strict structured output rejects on some models; they are checked here.
_LOOSE = {"title", "default", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"}


class EmployerFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact: str
    source_url: str


class Research(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Literal["nl", "en"]
    formality: Literal["je", "u"]
    contact_person: str
    role_in_one_line: str
    real_problem: str
    must_haves: list[str]
    nice_to_haves: list[str]
    keywords: list[str]
    culture_signals: list[str]
    employer_facts: list[EmployerFact]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    need: str
    proof: str
    strength: Literal["sterk", "deels", "ontbreekt"]


class Angle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    story: str


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    question: str
    why: str


class Gap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gap: str
    how_to_handle: str


class Strategy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fit_summary: str
    evidence: list[Evidence]
    angles: list[Angle]
    recommended_angle: str
    questions: list[Question]
    gaps: list[Gap]


def schema_for(model: type[BaseModel]) -> dict:
    def clean(node, *, names: bool = False):
        if isinstance(node, list):
            return [clean(item) for item in node]
        if not isinstance(node, dict):
            return node
        if names:  # Keys here are field names, and a field may well be called "title".
            return {key: clean(value) for key, value in node.items()}
        return {
            key: clean(value, names=key in ("properties", "$defs"))
            for key, value in node.items()
            if key not in _LOOSE
        }

    return clean(model.model_json_schema())


def record_usage(usage: dict, agent: str) -> None:
    store.record_usage(
        None,
        "documents",
        int(usage.get("input_tokens") or 0),
        int(usage.get("output_tokens") or 0),
        float(usage.get("cost_usd") or 0.0),
        agent=agent,
    )


_MONTHS = ("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
           "september", "oktober", "november", "december")


def today_line() -> str:
    """Without it a model counts "maart 2022 – heden" up to its own idea of now."""
    today = now_local()
    return f"Vandaag is {today.day} {_MONTHS[today.month - 1]} {today.year}. Reken een periode tot 'heden' tot vandaag."


def call_json(mgr, prompt: str, *, agent: str, model: type[BaseModel], ref: str) -> dict:
    """One model call that must come back valid; a second try is told what was wrong."""
    schema: dict | None = schema_for(model)
    problem = ""
    prompt = f"{prompt}\n\n{today_line()}"  # last, so the long fixed part of the prompt stays the same
    for attempt in range(3):
        request = prompt + (f"\n\nJe vorige antwoord was ongeldig: {problem} Geef het hele antwoord opnieuw." if problem else "")
        try:
            text, usage = mgr.generate(request, agent=agent, schema=schema, ref=ref)
        except LLMError as exc:
            # Not every model takes a strict schema; the prompt itself also states the shape.
            if schema is not None and "HTTP 4" in str(exc) and attempt == 0:
                schema = None
                continue
            raise
        record_usage(usage, agent)
        try:
            return model.model_validate(parse_json_object(text)).model_dump()
        except (ValueError, ValidationError) as exc:
            problem = str(exc)[:600]
    raise ValueError(f"{agent}: geen geldig antwoord: {problem}")


# ---------------------------------------------------------------- stored per job


def _key(job_id: int) -> str:
    return f"plan:{job_id}"


def load(job_id: int) -> dict | None:
    raw = store.meta_get(_key(job_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def save(job_id: int, plan: dict) -> None:
    store.meta_set(_key(job_id), json.dumps(plan, ensure_ascii=False))


def choose(job_id: int, angle: str, answers: dict[str, str], note: str, remember: bool = True) -> dict:
    """Keep what someone chose and told us; their stories also serve later applications."""
    plan = load(job_id) or {}
    known = {item["id"]: item for item in plan.get("strategy", {}).get("angles", [])}
    if angle in known:
        plan["angle"] = angle
    questions = {item["id"]: item["question"] for item in plan.get("strategy", {}).get("questions", [])}
    kept = {key: value.strip()[:1500].rstrip() for key, value in answers.items() if key in questions and value.strip()}
    plan["answers"] = kept
    plan["note"] = note.strip()[:2000]
    save(job_id, plan)
    for key, value in kept.items() if remember else ():
        add_story(questions[key], value)
    return plan


def keep_draft(job_id: int, form) -> None:
    """Keep what was typed in the plan when another form on that page is sent. Nothing becomes
    a story yet: that happens when the person asks for the writing."""
    if "toelichting" not in form or not load(job_id):
        return
    answers = {key.removeprefix("antwoord_"): str(value) for key, value in form.items() if key.startswith("antwoord_")}
    choose(job_id, str(form.get("invalshoek") or ""), answers, str(form.get("toelichting") or ""), remember=False)


# ---------------------------------------------------------------- stories


def stories() -> list[dict]:
    try:
        data = json.loads(store.meta_get(STORIES) or "[]")
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)]


def add_story(question: str, answer: str) -> None:
    new = (question, answer)
    kept = [item for item in stories() if (item.get("question"), item.get("answer")) != new]
    kept.append({"question": question, "answer": answer})
    store.meta_set(STORIES, json.dumps(kept[-MAX_STORIES:], ensure_ascii=False))


def remove_story(index: int) -> None:
    kept = stories()
    if 0 <= index < len(kept):
        gone = kept.pop(index)
        store.meta_set(STORIES, json.dumps(kept, ensure_ascii=False))
        store.meta_set(REMOVED_AT, now_iso())
        _forget_answer(gone.get("question"), str(gone.get("answer")).strip())


def _forget_answer(question: str, answer: str) -> None:
    """Removed means removed: no plan of this account keeps it, to send or to bring back."""
    for key, raw in store.meta_like(_key("")):
        try:
            plan = json.loads(raw)
        except ValueError:
            continue
        asked = {item["id"]: item["question"] for item in (plan.get("strategy") or {}).get("questions", [])}
        answers = plan.get("answers") or {}
        left = {name: value for name, value in answers.items() if (asked.get(name), value.strip()) != (question, answer)}
        if left != answers:
            plan["answers"] = left
            store.meta_set(key, json.dumps(plan, ensure_ascii=False))


def _story_lines() -> list[str]:
    """The newest whole stories that fit, oldest first."""
    lines, size = [], 0
    for item in reversed(stories()):
        line = f"- {item['question']}: {item['answer']}"[:2000]  # one long one must not crowd out the rest
        size += len(line) + 1
        if size > 5000:
            break
        lines.append(line)
    return lines[::-1]


def person_source(plan: dict | None = None) -> str:
    """Everything a document may say about the person. Name and contact are never in here."""
    parts = [profile.read_document_excerpt(12000)]
    told = _story_lines()
    if told:
        parts.append("## Aanvullingen van de gebruiker\n" + "\n".join(told))
    # Answers still in the plan count as the person's own words too: the writer gets them.
    asked = {item["id"]: item["question"] for item in ((plan or {}).get("strategy") or {}).get("questions", [])}
    answered = [f"- {asked.get(key, key)}: {value}" for key, value in ((plan or {}).get("answers") or {}).items()]
    if fresh := [line for line in answered if line not in told]:
        parts.append("## Antwoorden van de gebruiker voor deze sollicitatie\n" + "\n".join(fresh))
    if plan and plan.get("note"):
        parts.append("## Toelichting van de gebruiker voor deze sollicitatie\n" + plan["note"])
    return "\n\n".join(part for part in parts if part)


def employer_source(job: dict, plan: dict | None) -> str:
    pages = (plan or {}).get("pages") or []
    return "\n\n".join(
        [
            f"{job.get('title') or ''} bij {job.get('company') or ''}",
            str(job.get("description") or ""),
            *(page.get("text") or "" for page in pages),
        ]
    )


# ---------------------------------------------------------------- making the plan


def research_prompt(job: dict, pages: list[dict]) -> str:
    analysis = standards.standards_block(("vacature-analyse",), heading="## Zo lees je een vacature")
    found = "\n\n".join(f"### {page['url']}\n{page['text']}" for page in pages) or "(niets gevonden)"
    return (
        f"## Vacature\n{job.get('title')} bij {job.get('company') or 'onbekende organisatie'}\n"
        f"Plaats: {job.get('location') or 'onbekend'}\n{str(job.get('description') or '')[:9000]}\n\n"
        f"## Openbare pagina's over de werkgever\n{found}\n\n{analysis}\n\n"
        "Geef JSON met: language, formality, contact_person, role_in_one_line, real_problem, "
        "must_haves (hoogstens 6), nice_to_haves (hoogstens 4), keywords (5 tot 12), "
        "culture_signals (hoogstens 4), employer_facts (hoogstens 5, elk {fact, source_url})."
    )


def strategy_prompt(job: dict, research: dict, earlier: dict | None = None) -> str:
    return (
        f"## Vacature\n{job.get('title')} bij {job.get('company') or 'onbekende organisatie'}\n\n"
        f"## Analyse van vacature en werkgever\n{json.dumps(research, ensure_ascii=False)}\n\n"
        f"## Wat we van de gebruiker weten\n{person_source(earlier)}\n\n"
        "Geef JSON met: fit_summary (twee zinnen, eerlijk), evidence (elke belangrijke eis met "
        "{need, proof, strength}), angles (precies 3, elk {id, title, story}; id is a, b of c; "
        "story vertelt in twee zinnen het verhaal van deze invalshoek), recommended_angle, "
        "questions (0 tot 3, elk {id, question, why}; id is q1, q2 of q3), "
        "gaps (hoogstens 3, elk {gap, how_to_handle})."
    )


def _carry_choices(earlier: dict, plan: dict) -> None:
    """A new plan may ask other things. What was answered becomes a story, so it is kept and shown;
    an answer or a chosen story line returns to the plan where the new one has the same wording."""
    before = earlier.get("strategy", {})
    asked = {item["id"]: item["question"] for item in before.get("questions", [])}
    new_ids = {item["question"]: item["id"] for item in plan["strategy"].get("questions", [])}
    for key, value in (earlier.get("answers") or {}).items():
        if question := asked.get(key):
            add_story(question, value)
            if question in new_ids:
                plan["answers"][new_ids[question]] = value
    chosen = next((item for item in before.get("angles", []) if item["id"] == earlier.get("angle")), None)
    # Only a line someone picked themselves; the old recommendation gives way to the new one.
    if not chosen or chosen["id"] == before.get("recommended_angle"):
        return
    angles = plan["strategy"]["angles"]
    same = next((item for item in angles if item["title"] == chosen["title"]), None)
    if not same:  # worded differently now: the line they picked stays on offer, and chosen
        # unless a story was removed since it was written: its wording may rest on that story.
        removed = store.meta_get(REMOVED_AT)
        if removed and removed >= str(earlier.get("created_at") or ""):
            return
        same = {**chosen, "id": "eerder"}
        angles.append(same)
    plan["angle"] = same["id"]


def make(mgr, job: dict, emit=lambda stage: None) -> dict:
    ref = f"job:{job['id']}"
    emit("research")
    pages = employer_research.gather(job)
    research = call_json(mgr, research_prompt(job, pages), agent="doc_researcher", model=Research, ref=ref)
    research["employer_facts"] = _sourced_facts(research["employer_facts"], pages)
    emit("strategy")
    strategy = call_json(mgr, strategy_prompt(job, research, load(job["id"])), agent="doc_strategist", model=Strategy, ref=ref)
    if strategy["recommended_angle"] not in {item["id"] for item in strategy["angles"]} and strategy["angles"]:
        strategy["recommended_angle"] = strategy["angles"][0]["id"]
    earlier = load(job["id"]) or {}
    plan = {
        "created_at": now_iso(),
        "pages": pages,
        "research": research,
        "strategy": strategy,
        "angle": strategy["recommended_angle"],
        "answers": {},
        "note": earlier.get("note", ""),
    }
    _carry_choices(earlier, plan)
    save(job["id"], plan)
    return plan


def _sourced_facts(facts: list[dict], pages: list[dict]) -> list[dict]:
    """Only an address we really read counts as a source; a fact without one is dropped."""
    known = {page["url"] for page in pages}
    return [fact for fact in facts if fact.get("source_url") in known]


def writing_brief(plan: dict) -> str:
    """The part of the plan a writer works from."""
    research = plan.get("research") or {}
    strategy = plan.get("strategy") or {}
    angle = next(
        (item for item in strategy.get("angles", []) if item["id"] == plan.get("angle")), None
    )
    questions = {item["id"]: item["question"] for item in strategy.get("questions", [])}
    answers = [f"- {questions.get(key, key)}: {value}" for key, value in (plan.get("answers") or {}).items()]
    return "\n".join(
        part
        for part in (
            f"Taal: {research.get('language', 'nl')}. Aanspreekvorm: {research.get('formality', 'je')}.",
            f"Contactpersoon: {research.get('contact_person')}." if research.get("contact_person") else "",
            f"Wat deze rol moet oplossen: {research.get('real_problem', '')}",
            "Eisen: " + "; ".join(research.get("must_haves") or []),
            "Kernwoorden: " + ", ".join(research.get("keywords") or []),
            "Sfeer: " + "; ".join(research.get("culture_signals") or []),
            "Feiten over de werkgever: "
            + "; ".join(f"{item['fact']}" for item in research.get("employer_facts") or []),
            "Bewijs per eis: " + json.dumps(strategy.get("evidence") or [], ensure_ascii=False),
            f"Gekozen invalshoek: {angle['title']}. {angle['story']}" if angle else "",
            "Nieuwe antwoorden van de gebruiker:\n" + "\n".join(answers) if answers else "",
        )
        if part and not re.fullmatch(r"[^:]*:\s*", part)
    )
