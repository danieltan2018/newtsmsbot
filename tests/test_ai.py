"""Explain Song provider retries, deadline and Telegram-safe output."""

import asyncio
import json

import httpx
import pytest

import ai


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setattr(ai, "API_KEY", "test")
    async_client = httpx.AsyncClient

    def mock_transport(respond):
        monkeypatch.setattr(ai.httpx, "AsyncClient", lambda **kwargs: async_client(
            transport=httpx.MockTransport(respond), **kwargs
        ))

    return mock_transport


def answer(parts, finish="STOP"):
    return {"candidates": [{"finishReason": finish, "content": {"parts": parts}}]}


@pytest.mark.parametrize("response_statuses,expected", [
    ([200], "Love &lt;3 &amp; hope"),
    ([503, 200], "Love &lt;3 &amp; hope"),
    ([503, 503], None),
    ([429], None),
    ([400], None),
])
def test_provider_retries_only_a_first_503(gemini, monkeypatch, response_statuses, expected):
    remaining = iter(response_statuses)
    monkeypatch.setattr(ai.random, "uniform", lambda *args: 0)

    def respond(request):
        assert request.headers["x-goog-api-key"] == "test"
        body = json.loads(request.content)
        assert body["systemInstruction"]["parts"] == [{"text": ai.PROMPT}]
        assert "in English" in ai.PROMPT
        assert body["contents"] == [{"role": "user", "parts": [{"text": "Lyrics"}]}]
        status = next(remaining)
        return httpx.Response(status, json=answer([
            {"text": "Internal analysis", "thought": True}, {"text": "Love <3 & hope"},
        ]))

    gemini(respond)
    result = asyncio.run(ai.explainSong("Lyrics"))
    assert result.attempts == len(response_statuses)
    assert result.first_http_status == response_statuses[0]
    assert result.final_http_status == response_statuses[-1]
    assert result.message == (expected + ai.DISCLAIMER if expected else ai.UNAVAILABLE)
    assert result.failure_reason == (None if expected else "http_error")


def test_retry_after_beyond_budget_does_not_retry(gemini):
    gemini(lambda request: httpx.Response(503, headers={"Retry-After": "30"}))
    result = asyncio.run(ai.explainSong("Lyrics"))
    assert result.attempts == 1
    assert result.failure_reason == "http_error"


def test_stalled_request_is_cancelled_within_total_budget(gemini):
    async def respond(request):
        await asyncio.Future()

    gemini(respond)
    result = asyncio.run(ai.explainSong("Lyrics", budget_seconds=0.01))
    assert result.attempts == 1
    assert result.first_http_status is None
    assert result.failure_reason == "timeout"
    assert result.message == ai.UNAVAILABLE


@pytest.mark.parametrize("payload,reason", [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "blocked"),
    (answer([{"text": "Partial"}], finish="MAX_TOKENS"), "truncated"),
    (answer([{"text": "Only a thought", "thought": True}]), "empty_answer"),
    (answer([{"text": "🌟" * 2100}]), "oversized_answer"),
    (answer([{"text": 42}]), "invalid_response"),
])
def test_invalid_answers_use_fallback(gemini, payload, reason):
    gemini(lambda request: httpx.Response(200, json=payload))
    result = asyncio.run(ai.explainSong("Lyrics"))
    assert result.attempts == 1
    assert result.failure_reason == reason
    assert result.message == ai.UNAVAILABLE


def test_retry_after_within_budget_obeys_server_delay(gemini, monkeypatch):
    responses = iter([
        httpx.Response(503, headers={"Retry-After": "3"}),
        httpx.Response(200, json=answer([{"text": "An explanation."}])),
    ])
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(ai.asyncio, "sleep", sleep)
    gemini(lambda request: next(responses))
    result = asyncio.run(ai.explainSong("Lyrics"))
    assert sleeps == [3]
    assert result.text == "An explanation."
