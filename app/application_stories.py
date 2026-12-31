"""Owner-scoped answers and their dependent strategies, invalidated together."""

import hashlib
import json

from . import store
from .util import now_iso
from .workspace_edits import editing

STORIES = "doc_stories"
REMOVED_AT = "story_removed_at"
MAX_STORIES = 20


def story_id(story: dict) -> str:
    return hashlib.sha256(json.dumps(story, sort_keys=True).encode()).hexdigest()


def stories() -> list[dict]:
    try:
        data = json.loads(store.meta_get(STORIES) or "[]")
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)]


@editing()
def add_story(question: str, answer: str) -> None:
    new = (question, answer)
    kept = [item for item in stories() if (item.get("question"), item.get("answer")) != new]
    kept.append({"question": question, "answer": answer})
    store.meta_set(STORIES, json.dumps(kept[-MAX_STORIES:], ensure_ascii=False))


@editing()
def remove_story(index: int, expected: str = "") -> bool:
    kept = stories()
    if expected:
        index = next((i for i, story in enumerate(kept) if story_id(story) == expected), -1)
    if 0 <= index < len(kept):
        gone = kept.pop(index)
        changes = {STORIES: json.dumps(kept, ensure_ascii=False), REMOVED_AT: now_iso()}
        changes.update(_forget_answer(gone.get("question"), str(gone.get("answer")).strip()))
        store.save_personal_settings(changes)
        return True
    return False


def _forget_answer(question: str | None, answer: str) -> dict[str, str]:
    """Removed means removed: no plan of this account keeps it, to send or to bring back."""
    changes = {}
    for key, raw in store.meta_like("plan:"):
        try:
            plan = json.loads(raw)
        except ValueError:
            continue
        asked = {item["id"]: item["question"] for item in (plan.get("strategy") or {}).get("questions", [])}
        answers = plan.get("answers") or {}
        left = {name: value for name, value in answers.items() if (asked.get(name), value.strip()) != (question, answer)}
        # Strategies may paraphrase a past story even on other jobs. There is
        # no reliable substring test for that. Retain independent answers and
        # employer research, but require a new strategy before writing again.
        plan["answers"] = left
        plan["strategy"] = {"questions": [
            {"id": name, "question": asked[name], "why": ""}
            for name in left if name in asked
        ], "angles": [], "evidence": [], "gaps": []}
        plan["angle"] = ""
        plan["needs_strategy"] = True
        changes[key] = json.dumps(plan, ensure_ascii=False)
    return changes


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
        # Older strategies may have been written from notes or now private profile facts.
        if earlier.get("profile_key") != plan["profile_key"]:
            return
        # unless a story was removed since it was written: its wording may rest on that story.
        removed = store.meta_get(REMOVED_AT)
        if removed and removed >= str(earlier.get("created_at") or ""):
            return
        same = {**chosen, "id": "eerder"}
        angles.append(same)
    plan["angle"] = same["id"]
