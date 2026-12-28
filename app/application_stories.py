"""Owner-scoped answers and their dependent strategies, invalidated together."""

import hashlib
import json

from . import store, tenancy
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
        with store.connect() as con:
            con.executemany("INSERT INTO user_meta(owner, key, value) VALUES(?, ?, ?) "
                            "ON CONFLICT(owner, key) DO UPDATE SET value=excluded.value",
                            [(tenancy.user_id(), key, value) for key, value in changes.items()])
        return True
    return False


def _forget_answer(question: str, answer: str) -> dict[str, str]:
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
