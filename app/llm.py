"""LLM facade: direct OpenAI-compatible calls."""

from __future__ import annotations

import logging
import time
import uuid

from . import ai_budget, ai_log, config, model_routes, prompts
from .llm_client import (
    Completion,
    FakeLLMClient,
    LLMAuthError,
    LLMError,
    LLMRateLimited,
    LLMSchemaError,
    OpenAICompatClient,
)

log = logging.getLogger("jobcraft.llm")


class ServerManager:
    """Shared client and accounting for model calls."""

    def __init__(self) -> None:
        self.client: OpenAICompatClient | FakeLLMClient | None = None

    @property
    def base_url(self) -> str:
        return config.LLM_BASE_URL

    def start(self) -> None:
        if not config.LLM_BASE_URL or not config.LLM_API_KEY:
            log.warning("LLM_BASE_URL or LLM_API_KEY is missing; LLM features disabled")
            self.client = None
            return
        if not ai_budget.configured():
            log.warning("LLM disabled: check daily limits and LLM_MAX_CALL_USD / LLM_MAX_CALL_TOKENS")
            self.client = None
            return
        self.client = OpenAICompatClient(
            base_url=config.LLM_BASE_URL,
            api_key=config.LLM_API_KEY,
            model=config.LLM_MODEL,
            timeout=config.LLM_TIMEOUT,
            max_retries=config.LLM_MAX_RETRIES,
            structured=config.LLM_STRUCTURED,
        )

    def stop(self) -> None:
        if self.client is not None and hasattr(self.client, "close"):
            self.client.close()
        self.client = None

    def _logged_complete(
        self, agent: str, messages: list[dict], *, model: str, ref: str = "", **options
    ) -> Completion:
        started = time.monotonic()
        client = self.client
        if client is None:
            raise LLMError("LLM client is not configured")
        if isinstance(client, OpenAICompatClient):
            options["agent"] = "admin-test" if ref == "admin-test" else agent
        options.setdefault("reasoning", model_routes.reasoning_for(agent) or None)
        # The OpenCode gateway refuses a call without a session; callers that keep one pass it.
        options.setdefault("session_key", f"{agent}-{uuid.uuid4().hex}")
        try:
            completion = client.complete(messages, model=model, **options)
        except Exception as exc:
            ai_log.record(
                agent,
                model,
                messages,
                error=f"{type(exc).__name__}: {exc}",
                ref=ref,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        ai_log.record(
            agent,
            completion.model or model,
            messages,
            completion.text,
            usage=completion.usage,
            ref=ref,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return completion

    def generate(
        self,
        prompt: str,
        *,
        agent: str,
        timeout_note: str = "",
        schema: dict | None = None,
        ref: str = "",
    ) -> tuple[str, dict]:
        if self.client is None:
            raise LLMError("LLM client is not configured")
        system = prompts.load(agent)
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        completion = self._logged_complete(
            agent,
            messages,
            model=model_routes.model_for(agent),
            ref=ref,
            schema=schema,
        )
        return completion.text, completion.usage

__all__ = [
    "Completion",
    "FakeLLMClient",
    "LLMAuthError",
    "LLMError",
    "LLMRateLimited",
    "LLMSchemaError",
    "OpenAICompatClient",
    "ServerManager",
    ]
