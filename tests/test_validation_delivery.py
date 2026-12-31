"""Only confirmed deliveries and truly invalid verdicts should finish a day's work."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from app import (
    digest,
    llm_client,
    matching,
    profile,
    runtime,
    scheduler,
    store,
    systemone,
    tasks,
    tenancy,
)
from tests.factories import add_job


def test_failed_digest_is_requeued_until_exactly_one_success(client, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("SMTP_FROM", "from@example.test")
    monkeypatch.setenv("DIGEST_TIME", "00:00")
    profile.write_profile("## Werk\nPlanning", "test")
    store.meta_set("digest_email", "to@example.test")
    store.meta_set("digest_enabled", "1")
    store.meta_set("digest_last_tick", digest.now_local().date().isoformat())
    job_id = add_job()
    monkeypatch.setattr(digest, "top_jobs", lambda: [store.get_job(job_id)])
    attempts = []

    def deliver(message):
        attempts.append(message["Subject"])
        if len(attempts) == 1:
            raise OSError("offline")

    monkeypatch.setattr(digest, "deliver", deliver)
    assert scheduler.run_digest_due()
    assert not scheduler.run_digest_due()  # a task is already waiting
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    assert tasks.latest("digest", owner=tenancy.user_id())["status"] == "error"
    assert not store.meta_get("digest_last_date")
    assert not store.meta_get("digest_last_sent")
    assert not scheduler.run_digest_due()  # not again every minute: a pause first
    later = digest.now_local() + scheduler.DIGEST_RETRY + scheduler.timedelta(minutes=1)
    if later.date() != digest.now_local().date():
        pytest.skip("the retry falls on the next day")
    assert scheduler.run_digest_due(later)
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    assert tasks.latest("digest", owner=tenancy.user_id())["status"] == "done"
    assert store.meta_get("digest_last_sent") == store.get_job(job_id)["first_seen"]
    assert not scheduler.run_digest_due()
    assert digest.send_if_due() == "already"
    assert attempts == ["1 nieuwe vacature voor je"] * 2


def test_digest_task_only_for_opted_in_owners_until_confirmed_empty(client, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("SMTP_FROM", "from@example.test")
    monkeypatch.setenv("DIGEST_TIME", "00:00")
    profile.write_profile("## Werk\nPlanning", "test")
    store.meta_set("digest_email", "to@example.test")
    assert not scheduler.run_digest_due()
    store.meta_set("digest_enabled", "1")
    assert scheduler.run_digest_due()
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    assert digest.send_if_due() == "already"
    assert not scheduler.run_digest_due()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0.05")
    monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "4096")
    monkeypatch.setenv("SYSTEMONE_MAX_CALL_USD", "0.001")
    client = llm_client.OpenAICompatClient(
        base_url="https://llm.example.test/v1", api_key="fixture", model="fixture", max_retries=1,
    )
    client.close()
    responses = []
    with httpx.Client(
        base_url=client.base_url, transport=httpx.MockTransport(lambda request: responses.pop(0))
    ) as transport:
        client._client = transport
        yield client, responses


@pytest.mark.parametrize("header", ["999999999", "HTTP-date", "nan", "unexpected"])
def test_total_retry_wait_is_bounded_even_with_jitter(provider, monkeypatch, header):
    client, responses = provider
    waits = []
    monkeypatch.setattr(llm_client.time, "sleep", waits.append)
    monkeypatch.setattr(llm_client.random, "uniform", lambda start, end: end)
    future = format_datetime(datetime.now(UTC) + timedelta(days=1), usegmt=True)
    responses.extend([
        httpx.Response(429, headers={"Retry-After": future if header == "HTTP-date" else header}),
        httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
    ])
    assert client.complete([{"role": "user", "content": "Hoi"}]).text == "ok"
    assert waits == [30 if header in {"999999999", "HTTP-date"} else 1.25]


@pytest.mark.parametrize("choices", [{"unexpected": 1}, [None], [{"message": []}], [{"message": {"content": 1}}]])
def test_provider_envelope_errors_are_typed(provider, choices):
    client, responses = provider
    responses.append(httpx.Response(200, json={"choices": choices}))
    with pytest.raises(llm_client.LLMError) as caught:
        client.complete([{"role": "user", "content": "Hoi"}])
    assert not isinstance(caught.value, llm_client.LLMSchemaError)


@pytest.mark.parametrize("failure", ["html", "date", "provider", "bad_choices", "bad_verdict", "cutoff", "size"])
def test_only_invalid_verdict_content_puts_the_job_aside_for_the_day(provider, monkeypatch, failure):
    client, responses = provider
    job_id = add_job()
    monkeypatch.setattr(systemone, "enabled", lambda: False)
    monkeypatch.setattr(matching.ranking, "escalation_candidates", lambda *args: [store.get_job(job_id)])
    monkeypatch.setattr(matching.ranking, "calibration_sample", lambda *args: [])
    monkeypatch.setattr(matching.ranking, "queue_depth", lambda *args: 0)
    monkeypatch.setattr(llm_client.time, "sleep", lambda delay: None)
    if failure == "size":
        monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "256")
    elif failure == "cutoff":
        responses.append(httpx.Response(200, json={
            "choices": [{"message": {"content": "{"}, "finish_reason": "length"}],
            "usage": {"cost_usd": 0.02, "prompt_tokens": 70, "completion_tokens": 10},
        }))
    elif failure == "date":
        responses.extend([httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})] * 2)
    elif failure == "bad_choices":
        responses.append(httpx.Response(200, json={"choices": {"unexpected": True}}))
    elif failure == "html":
        responses.append(httpx.Response(200, text="<html>Gateway</html>"))
    elif failure == "bad_verdict":
        responses.append(httpx.Response(200, json={"choices": [{"message": {"content": '{"score": "?"}'}}]}))

    class Manager:
        def generate(self, *args, **kwargs):
            if failure == "provider":
                raise ValueError("provider response unusable")
            result = client.complete([{"role": "user", "content": "Hoi"}])
            return result.text, result.usage

    summary = matching.match_jobs(Manager(), limit=1)
    assert summary["failed"] == 1 and not responses
    assert matching._failed_today() == ({job_id} if failure in ("bad_verdict", "cutoff") else set())
    assert summary["cost_usd"] == pytest.approx(store.daily_usage_cost())
    if failure == "size":
        assert summary["cost_usd"] == 0
        monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "4096")
        responses.append(httpx.Response(200, json={"choices": [{"message": {"content": '{"score": 74}'}}]}))
        assert matching.match_jobs(Manager(), limit=1)["matched"] == 1
        assert not responses


def test_digest_is_not_retried_after_message_accepted_but_quit_failed(client, monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.setenv("SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("SMTP_FROM", "from@example.test")
    store.meta_set("digest_email", "to@example.test")
    store.meta_set("digest_enabled", "1")
    job_id = add_job()
    monkeypatch.setattr(digest, "top_jobs", lambda: [store.get_job(job_id)])
    smtp = MagicMock()
    monkeypatch.setattr(digest.smtplib, "SMTP", smtp)
    smtp.return_value.__exit__.side_effect = digest.smtplib.SMTPResponseException(500, b"QUIT")
    assert digest.send_if_due().startswith("sent:")
    assert digest.send_if_due() == "already"
    smtp.return_value.__enter__.return_value.send_message.assert_called_once()
