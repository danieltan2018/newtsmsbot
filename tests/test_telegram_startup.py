"""Startup and dispatch through PTB with Telegram HTTP mocked."""

from collections import deque
from types import SimpleNamespace

import httpx
import pytest
from telegram.error import TimedOut
from telegram.ext import Application, MessageHandler, filters
from telegram.request import HTTPXRequest

import lambda_function as lf


@pytest.fixture
def startup(monkeypatch):
    outcomes = deque()
    calls = []
    handled = []
    handler_errors = []

    async def respond(request):
        assert request.url.path.endswith("/getMe")
        calls.append("getMe")
        behavior = outcomes.popleft()
        if behavior == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if behavior == "stalled":
            await lf.asyncio.Future()
        if behavior == "unauthorized":
            return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        return httpx.Response(200, json={"ok": True, "result": {
            "id": 123, "is_bot": True, "first_name": "Test", "username": "test_bot",
        }})

    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(respond)})
    app = Application.builder().bot(lf.StartupRetryBot("1:secret-token", request=request)).build()

    async def handle(update, context):
        handled.append(update.update_id)
        if update.effective_message.text == "fail":
            raise TimedOut("Handler timeout")

    async def handle_error(update, context):
        handler_errors.append(context.error)

    app.add_handler(MessageHandler(filters.TEXT, handle))
    app.add_error_handler(handle_error)
    monkeypatch.setattr(lf, "app", app)
    monkeypatch.setattr(lf.random, "uniform", lambda *_: 0)

    def invoke(update_id=1, *, text="song", remaining_ms=30_000):
        update = {"update_id": update_id, "message": {
            "message_id": update_id, "date": 0, "chat": {"id": 1, "type": "private"},
            "from": {"id": 1, "is_bot": False, "first_name": "User"}, "text": text,
        }}
        context = SimpleNamespace(get_remaining_time_in_millis=lambda: remaining_ms)
        assert lf.lambda_handler({lf.ASYNC_KEY: update}, context) == {"statusCode": 200}

    return SimpleNamespace(outcomes=outcomes, calls=calls, handled=handled,
                           handler_errors=handler_errors, invoke=invoke)


def startup_logs(caplog):
    return [row for row in caplog.records if getattr(row, "feature", None) == "telegram_startup"]


def test_startup_timeout_recovers_before_dispatch(startup, caplog):
    startup.outcomes.extend(["timeout", "ok"])
    startup.invoke()
    assert startup.calls == ["getMe"] * 2
    assert startup.handled == [1]
    assert [(row.outcome, row.attempts, row.levelname) for row in startup_logs(caplog)] == [
        ("recovered", 2, "WARNING"),
    ]


def test_exhausted_startup_recovers_on_next_warm_invocation(startup, caplog):
    startup.outcomes.extend(["timeout", "timeout", "ok"])
    startup.invoke()
    assert startup.handled == []
    startup.invoke(2)
    assert startup.calls == ["getMe"] * 3
    assert startup.handled == [2]
    assert [(row.outcome, row.attempts, row.levelname) for row in startup_logs(caplog)] == [
        ("exhausted", 2, "ERROR"),
    ]


def test_startup_skips_retry_without_handler_time(startup, caplog):
    startup.outcomes.append("timeout")
    startup.invoke(remaining_ms=19_000)
    assert startup.calls == ["getMe"]
    assert startup.handled == []
    assert [(row.outcome, row.attempts, row.levelname) for row in startup_logs(caplog)] == [
        ("skipped_for_deadline", 1, "ERROR"),
    ]


def test_stalled_startup_attempt_is_cancelled_and_retried(startup, monkeypatch, caplog):
    monkeypatch.setattr(lf, "GET_ME_TIMEOUT_SECONDS", 0.05)
    startup.outcomes.extend(["stalled", "ok"])
    startup.invoke()
    assert startup.calls == ["getMe"] * 2
    assert startup.handled == [1]
    assert [row.outcome for row in startup_logs(caplog)] == ["recovered"]


def test_invalid_token_does_not_retry_or_leak_credentials(startup, caplog):
    startup.outcomes.append("unauthorized")
    startup.invoke()
    assert startup.calls == ["getMe"]
    assert startup.handled == []
    assert "secret-token" not in caplog.text
    assert "Telegram rejected the configured bot token" in caplog.text


def test_handler_timeout_does_not_restart_dispatch(startup, caplog):
    startup.outcomes.append("ok")
    startup.invoke(text="fail")
    assert startup.calls == ["getMe"]
    assert startup.handled == [1]
    assert isinstance(startup.handler_errors[0], TimedOut)
    assert startup_logs(caplog) == []
