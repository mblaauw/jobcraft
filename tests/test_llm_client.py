from __future__ import annotations

import json

import httpx
import pytest

from app.llm_client import LLMAuthError, LLMError, LLMSchemaError, OpenAICompatClient


@pytest.fixture(autouse=True)
def known_provider_caps(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0.05")
    monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "4096")
    monkeypatch.setenv("SYSTEMONE_MAX_CALL_USD", "0.001")


def _client(handler, *, retries=0):
    client = OpenAICompatClient(
        base_url="https://llm.example/v1",
        api_key="test-key",
        model="fixture-model",
        max_retries=retries,
    )
    client._client = httpx.Client(
        base_url="https://llm.example/v1",
        transport=httpx.MockTransport(handler),
        headers={"authorization": "Bearer test-key", "user-agent": "jobcraft/test"},
    )
    return client


def test_complete_sends_model_messages_and_reads_usage():
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.read().decode()
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "model": "fixture-model",
                "choices": [{"message": {"content": "hallo"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    completion = _client(handler).complete([{"role": "user", "content": "Hoi"}])
    assert completion.text == "hallo"
    assert completion.usage["input_tokens"] == 12
    assert completion.usage["output_tokens"] == 3
    assert '"model"' in seen["body"] and "fixture-model" in seen["body"]
    assert seen["auth"] == "Bearer test-key"


def test_complete_retries_rate_limit_then_succeeds():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}}], "usage": {}},
        )

    completion = _client(handler, retries=1).complete([{"role": "user", "content": "Hoi"}])
    assert completion.text == "ok"
    assert len(calls) == 2


def test_auth_error_is_typed():
    def handler(request: httpx.Request):
        return httpx.Response(401, json={"error": "nope"})

    with pytest.raises(LLMAuthError):
        _client(handler).complete([{"role": "user", "content": "Hoi"}])


def test_server_error_raises_llm_error():
    def handler(request: httpx.Request):
        return httpx.Response(500)

    with pytest.raises(LLMError):
        _client(handler, retries=0).complete([{"role": "user", "content": "Hoi"}])


def test_stream_complete_yields_tokens_and_usage():
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.read().decode()
        body = (
            'data: {"choices":[{"delta":{"content":"Hal"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            'data: {"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body.encode())

    events = list(_client(handler).stream_complete([{"role": "user", "content": "Hoi"}]))
    assert [event["text"] for event in events if event["type"] == "token"] == ["Hal", "lo"]
    usage = next(event["usage"] for event in events if event["type"] == "usage")
    assert usage["input_tokens"] == 5
    assert usage["output_tokens"] == 2
    assert '"stream":true' in seen["body"]
    assert "include_usage" in seen["body"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("3600", 30),
        ("Thu, 01 Jan 1970 00:00:10 GMT", 10.1),
        ("bad", 1.1),
        ("NaN", 1.1),
        ("-1", 1.1),
    ],
)
def test_retry_after(monkeypatch, header, expected):
    delays = []
    monkeypatch.setattr("app.llm_client.time.time", lambda: 0)
    monkeypatch.setattr("app.llm_client.time.sleep", delays.append)
    monkeypatch.setattr("app.llm_client.random.uniform", lambda a, b: 0.1)
    responses = iter(
        [
            httpx.Response(429, headers={"retry-after": header}),
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
        ]
    )
    assert _client(lambda request: next(responses), retries=1).complete([]).text == "ok"
    assert delays == [expected]


@pytest.mark.parametrize(
    "body",
    [
        "<html>",
        "[]",
        '{"choices":[null]}',
        '{"choices":[{"message":{"content":[]}}]}',
    ],
)
def test_invalid_provider_response(body):
    with pytest.raises(LLMError):
        _client(lambda request: httpx.Response(200, text=body)).complete([])


@pytest.mark.parametrize("header", ["Wed, 21 Oct 2026 07:28:00 GMT", "86400", "nan"])
def test_a_retry_after_header_cannot_crash_or_stall_the_worker(header, monkeypatch):
    waits = []
    monkeypatch.setattr("app.llm_client.time.sleep", waits.append)
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": header})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    assert _client(handler, retries=1).complete([{"role": "user", "content": "Hoi"}]).text == "ok"
    assert waits and max(waits) <= 31


@pytest.mark.parametrize("choice", [{"message": {"content": None}}, {"message": None}, {}])
def test_an_answer_without_text_is_empty_not_a_client_error(choice):
    # Paid and unreadable: the match round sets that vacancy aside rather than buying it every round.
    empty = {"choices": [choice], "usage": {}}
    assert _client(lambda request: httpx.Response(200, json=empty)).complete([{"role": "user", "content": "x"}]).text == ""


def test_an_answer_that_is_not_json_is_a_client_error():
    with pytest.raises(LLMError, match="not JSON"):
        _client(lambda request: httpx.Response(200, text="<html>Gateway</html>")).complete([{"role": "user", "content": "Hoi"}])


def test_the_answer_may_only_fill_what_the_prompt_leaves_under_the_ceiling():
    seen = []

    def handler(request: httpx.Request):
        seen.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    client = _client(handler)
    client.complete([{"role": "user", "content": "x" * 4000}])
    assert 3000 <= seen[0] <= 3096  # ceiling 4096: the prompt's share is taken off
    # A prompt that leaves no room is refused unpaid: it would stop the account for the day.
    with pytest.raises(LLMSchemaError, match="te lang"):  # the kind a match round sets aside for the day
        client.complete([{"role": "user", "content": "x" * 16000}])
    assert len(seen) == 1


@pytest.mark.parametrize("message", [{"content": '{"a": "half'}, None])
def test_a_cut_off_answer_is_one_failure_not_three_purchases(message):
    cut = {"choices": [{"message": message, "finish_reason": "length"}], "usage": {}}
    calls = []
    client = _client(lambda request: calls.append(1) or httpx.Response(200, json=cut))
    with pytest.raises(LLMSchemaError, match="paste niet"):
        client.complete([{"role": "user", "content": "x"}])
    assert len(calls) == 1
