"""Worker-only calls for short onboarding conversations and old document versions."""

import json
from uuid import uuid4

from . import store, tasks, tenancy


def enqueue_question():
    owner = tenancy.user_id()
    token = uuid4().hex
    tasks.enqueue("question", owner=owner, dedupe_key=f"question:{owner}",
                  payload={"token": token}, pending={"question_request": token})


@tasks.handler("question")
def ask(task):
    from . import onboarding

    tenancy.require_owner(task)
    token = json.loads(task["payload_json"])["token"]
    exchanges = onboarding.exchanges_saved()
    if (store.meta_get("question_request") != token or len(exchanges) >= onboarding.MAX_QUESTIONS
            or any(item["answer"] is None for item in exchanges)):
        return {}
    question = onboarding.ask_next(exchanges)
    if not question:
        return tasks.Failed("De vragen zijn nu niet beschikbaar.")
    exchanges.append({"id": token, "question": question, "answer": None})
    store.save_question(token, exchanges)
    return {}


def enqueue_rewrite(job_id: int, document_id: int, style: str) -> int:
    owner = tenancy.user_id()
    return tasks.enqueue("rewrite", owner=owner, dedupe_key=f"rewrite:{owner}:{document_id}",
                         payload={"job_id": job_id, "document_id": document_id, "style": style})


def rewrite_status(job_id: int, raw: str) -> str:
    if raw.isascii() and raw.isdigit() and len(raw) < 19:
        task = tasks.get(int(raw), owner=tenancy.user_id())
        if task and task["kind"] == "rewrite" and json.loads(task["payload_json"])["job_id"] == job_id:
            return task["status"]
    return ""


@tasks.handler("rewrite")
def rewrite(task):
    from . import document_edits

    tenancy.require_owner(task)
    data = json.loads(task["payload_json"])
    job = store.get_job(data["job_id"])
    document = store.get_document(data["document_id"])
    failure = tasks.Failed("Herschrijven is niet gelukt. Je document is niet veranderd.")
    if not job or not document or document["job_id"] != job["id"] or data["style"] not in document_edits.REWRITE_STYLES:
        return failure
    meta = json.loads(document["meta_json"] or "{}")
    if meta.get("format") == 2 or not meta.get("content"):
        return failure
    if document_edits.rewrite(job, document["kind"], meta["content"], data["style"]) is None:
        return failure
    return {}
