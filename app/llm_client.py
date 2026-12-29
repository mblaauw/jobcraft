"""Minimal OpenAI-compatible Chat Completions client (no SDK dependency)."""

from __future__ import annotations

import json
import logging
import math
import random
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from . import ai_budget
from .config import env

log = logging.getLogger("jobcraft.llm")

# How hard a model may think before it answers. Reasoning models think by default, which on a
# short JSON verdict is most of the wait: measured on the matcher, 80% of its output tokens.
REASONING_EFFORTS = ("low", "medium", "high")
REASONING_OFF = "off"
RETRY_CAP_SECONDS = 30


def reasoning_body(reasoning: str | None) -> dict[str, Any]:
    """The request fields for a reasoning setting; nothing for the default or an unknown value.

    Effort is the OpenAI-style field (gpt, Anthropic and most gateways). "off" is the
    DeepSeek-style switch; Anthropic models refuse it, so it is for DeepSeek only."""
    if reasoning in REASONING_EFFORTS:
        return {"reasoning_effort": reasoning}
    if reasoning == REASONING_OFF:
        return {"thinking": {"type": "disabled"}}
    return {}


class LLMError(RuntimeError):
    pass


class LLMAuthError(LLMError):
    pass


class LLMRateLimited(LLMError):
    pass


class SchemaRefused(LLMError):
    """The provider explicitly rejected a response format that was sent."""


def _rejected_field(response: httpx.Response) -> str:
    """Only trust a named error field or a direct rejection, never an echoed request."""
    if response.status_code not in (400, 422):
        return ""
    try:
        data = response.json()
    except (ValueError, RecursionError):
        data = {"message": response.text[:256]}
    error = data.get("error", data) if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return ""
    if isinstance(error.get("param"), str) and error["param"]:
        field = error["param"].split(".")[0]
    else:
        message = str(error.get("message", "")).casefold().strip().replace("'", "").replace('"', "")
        key = r"(response_format|json_schema|thinking|reasoning_effort)\b"
        rejected = r"(?:unsupported|unknown|invalid|not supported|cannot be represented|not allowed)"
        match = re.match(key + r"[: ]+(?:is )?" + rejected, message) or re.match(
            rejected + r"(?: parameter| field)?[: ]+" + key, message
        ) or re.match(  # two wordings providers are known to use; anything looser also matches other errors
            r"unrecogni[sz]ed request arguments? supplied: " + key, message
        ) or re.match(r"this (response_format) type is unavailable", message)
        field = match[1] if match else ""
    return "response_format" if field == "json_schema" else field


class PromptTooLarge(LLMError):
    """Local limit, safe to retry after reconfiguration."""


class LLMSchemaError(LLMError):
    def __init__(self, message: str, usage: dict | None = None):
        super().__init__(message)
        self.usage = usage or {}


@dataclass
class Completion:
    text: str
    usage: dict[str, Any]
    model: str
    parsed: Any | None = None


def _retry_delay(header: str | None, attempt: int) -> float:
    delay = 2 ** min(attempt, 5)
    if header:
        try:
            seconds = float(header)
        except ValueError:
            try:
                when = parsedate_to_datetime(header)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                delay = max(0, when.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass  # Keep exponential backoff for malformed dates.
        else:
            if math.isfinite(seconds) and seconds >= 0:
                delay = seconds
    return min(RETRY_CAP_SECONDS, delay + random.uniform(0, 0.25))


class OpenAICompatClient:
    def _session_headers(self, session_key: str | None) -> dict:
        # Only the OpenCode gateway uses this; other providers need not see session keys.
        return {"x-opencode-session": session_key} if session_key and "opencode" in self.base_url else {}

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 120.0,
        max_retries: int = 2,
        structured: str = "json_schema",
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.structured = structured
        self.max_retries = max_retries
        # (model, reasoning) pairs a model refused: sent without the setting from then on.
        self._refused: set[tuple[str, str]] = set()
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=10.0),
            headers={
                "authorization": f"Bearer {api_key}",
                "user-agent": f"jobcraft/{env('JOBCRAFT_VERSION')}",
            },
        )

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _answer_room(body: dict) -> int:
        # Asking for the whole ceiling as output let prompt plus answer pass it: the paid answer
        # was then thrown away and the account stopped for the day.
        room = ai_budget.answer_room(json.dumps(body, ensure_ascii=False))
        if not room:
            raise PromptTooLarge("De vraag is te lang voor de limiet per aanroep (LLM_MAX_CALL_TOKENS).")
        return room

    def stream_complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        session_key: str | None = None,
        reasoning: str | None = None,
        agent: str = "llm",
    ) -> Iterator[dict[str, Any]]:
        body: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if (body["model"], reasoning) not in self._refused:
            body.update(reasoning_body(reasoning))
        headers = self._session_headers(session_key)
        room = self._answer_room(body)
        reservation = ai_budget.reserve(agent)
        body["max_tokens"] = room
        raw = None
        finished = False
        conflicting = False
        with self._client.stream(
            "POST", "/chat/completions", json=body, headers=headers
        ) as response:
            if response.status_code in (401, 403):
                raise LLMAuthError("LLM-provider weigert de API-key")
            if response.status_code == 429:
                raise LLMRateLimited("LLM-provider rate limit")
            if response.status_code >= 400:
                raise LLMError(f"LLM-provider HTTP {response.status_code}")
            for line in response.iter_lines():
                if not line:
                    continue
                text = line.strip()
                if not text.startswith("data:"):
                    continue
                payload_text = text[5:].strip()
                if payload_text == "[DONE]":
                    finished = True
                    break
                try:
                    payload = json.loads(payload_text)
                except json.JSONDecodeError:
                    continue
                usage = payload.get("usage")
                if usage:
                    if isinstance(usage, dict):
                        reservation.check_progress(usage)
                    # Multiple differing reports might be deltas. Only refund on an unambiguous final bill.
                    if raw is not None and usage != raw:
                        conflicting = True
                    raw = usage
                choices = payload.get("choices") or []
                if not choices:
                    continue
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    yield {"type": "token", "text": delta}
        yield {"type": "usage", "usage": reservation.settle(raw, complete=finished and not conflicting)}

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        schema: dict | None = None,
        session_key: str | None = None,
        reasoning: str | None = None,
        agent: str = "llm",
    ) -> Completion:
        extra = {} if (model or self.model, reasoning) in self._refused else reasoning_body(reasoning)
        body: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            **extra,
        }
        if schema and self.structured != "none":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": schema, "strict": True},
            }
        headers = self._session_headers(session_key)
        room = self._answer_room(body)
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            reservation = ai_budget.reserve(agent)
            body["max_tokens"] = room
            try:
                response = self._client.post("/chat/completions", json=body, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                if response.status_code in (401, 403):
                    raise LLMAuthError("LLM-provider weigert de API-key") from None
                if response.status_code == 429:
                    last_error = LLMRateLimited("LLM-provider rate limit")
                    if attempt < self.max_retries:
                        time.sleep(_retry_delay(response.headers.get("retry-after"), attempt))
                        continue
                    raise last_error
                if response.status_code >= 500:
                    last_error = LLMError(f"LLM-provider HTTP {response.status_code}")
                elif "response_format" in body and _rejected_field(response) == "response_format":
                    raise SchemaRefused("De AI-dienst weigert het antwoordformaat.")
                elif extra and _rejected_field(response) in extra:
                    # A model that does not take this reasoning setting answers without it,
                    # rather than failing someone's verdict or letter over a tuning knob.
                    log.warning("model %s refused reasoning=%s; asking again without it", body["model"], reasoning)
                    completion = self.complete(messages, model=model, schema=schema, session_key=session_key, agent=agent)
                    self._refused.add((body["model"], str(reasoning)))  # it was the setting: skip it next time
                    return completion
                elif response.status_code >= 400:
                    raise LLMError(f"LLM-provider HTTP {response.status_code}")
                else:
                    try:
                        payload = response.json()
                    except (ValueError, RecursionError):
                        payload = None
                    if not isinstance(payload, dict):  # a proxy's error page with status 200
                        raise LLMError("LLM response is not JSON")
                    usage = reservation.settle(payload.get("usage"))
                    choices = payload.get("choices") or []
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        raise LLMError("LLM response has no choices")
                    if choices[0].get("finish_reason") == "length":
                        # Half an answer: asking again would buy the same half twice more.
                        raise LLMSchemaError("Het antwoord paste niet binnen de limiet per aanroep (LLM_MAX_CALL_TOKENS).", usage)
                    message = choices[0].get("message")
                    if message is not None and not isinstance(message, dict):
                        raise LLMError("LLM response has no text message")
                    text = message.get("content") if message else None
                    if not isinstance(text, str | None):
                        raise LLMError("LLM response has no text")
                    # An empty answer is a verdict failure, unlike a malformed provider envelope.
                    return Completion(text=text or "", usage=usage, model=body["model"])
            if attempt < self.max_retries:
                time.sleep(_retry_delay("", attempt))
        raise LLMError(str(last_error or "LLM request failed"))


class FakeLLMClient:
    """Test client: queued replies, recorded calls, no network."""

    def __init__(self, replies: list[str] | None = None):
        self.replies = list(replies or ['{"ok": true}'])
        self.calls: list[dict] = []

    def close(self) -> None:
        pass

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        schema: dict | None = None,
        session_key: str | None = None,
        reasoning: str | None = None,
    ) -> Completion:
        self.calls.append(
            {"messages": messages, "model": model, "schema": schema, "session_key": session_key, "reasoning": reasoning}
        )
        if not self.replies:
            raise LLMError("FakeLLMClient has no queued reply")
        text = self.replies.pop(0)
        return Completion(text=text, usage={}, model=model or "fake")

    def stream_complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        session_key: str | None = None,
        reasoning: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.calls.append(
            {"messages": messages, "model": model, "schema": None, "session_key": session_key, "reasoning": reasoning}
        )
        if not self.replies:
            raise LLMError("FakeLLMClient has no queued reply")
        text = self.replies.pop(0)
        # Yield in small chunks so streaming UI can be exercised.
        for i in range(0, len(text), 12):
            yield {"type": "token", "text": text[i : i + 12]}
        yield {"type": "usage", "usage": {}}
