"""lambda_handler: envelope parsing, secret check, and the async handoff."""
import base64
import json
from types import SimpleNamespace

import pytest

import lambda_function as lf

UPDATE = {"update_id": 5, "message": {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"},
                                       "from": {"id": 1, "is_bot": False, "first_name": "A"}, "text": "hi"}}
CTX = SimpleNamespace(invoked_function_arn="arn:aws:lambda:eu-west-2:1:function:tsms-bot")


class FakeLambda:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def invoke(self, **kw):
        if self.fail:
            raise RuntimeError("no permission")
        self.calls.append(kw)
        return {"StatusCode": 202}


@pytest.fixture
def harness(monkeypatch):
    processed = []

    async def fake_main(app, update):
        processed.append(update["update_id"])
    monkeypatch.setattr(lf, "tg_bot_main", fake_main)
    monkeypatch.setattr(lf, "WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(lf, "ASYNC_HANDOFF", True)
    fake = FakeLambda()
    monkeypatch.setattr(lf, "_lambda", lambda: fake)
    return processed, fake


def envelope(update=UPDATE, secret="s3cret"):
    headers = {"x-telegram-bot-api-secret-token": secret} if secret else {}
    return {"version": "2.0", "requestContext": {"http": {"method": "POST"}},
            "body": json.dumps(update), "headers": headers}


def test_function_url_request_is_acknowledged_and_handed_off(harness):
    processed, fake = harness
    assert lf.lambda_handler(envelope(), CTX) == {"statusCode": 200}
    assert processed == []                                   # nothing done inline
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["InvocationType"] == "Event" and call["FunctionName"] == CTX.invoked_function_arn
    assert json.loads(call["Payload"]) == {lf.ASYNC_KEY: UPDATE}


def test_second_hop_processes_the_update(harness):
    processed, fake = harness
    assert lf.lambda_handler({lf.ASYNC_KEY: UPDATE}, CTX) == {"statusCode": 200}
    assert processed == [5] and fake.calls == []


def test_handoff_failure_falls_back_to_inline(harness, monkeypatch):
    processed, _ = harness
    monkeypatch.setattr(lf, "_lambda", lambda: FakeLambda(fail=True))
    assert lf.lambda_handler(envelope(), CTX) == {"statusCode": 200}
    assert processed == [5]


@pytest.mark.parametrize("configured", ["s3cret", ""])
def test_unknown_direct_update_rejected(harness, monkeypatch, configured):
    monkeypatch.setattr(lf, "WEBHOOK_SECRET", configured)
    processed, fake = harness
    assert lf.lambda_handler(dict(UPDATE), CTX) == {"statusCode": 401}
    assert processed == [] and fake.calls == []


@pytest.mark.parametrize("configured", ["", "invalid secret", "é", "a" * 257])
def test_invalid_webhook_configuration_fails_closed(harness, monkeypatch, configured):
    monkeypatch.setattr(lf, "WEBHOOK_SECRET", configured)
    processed, fake = harness
    assert lf.lambda_handler(envelope(secret=configured), CTX) == {"statusCode": 401}
    assert processed == [] and fake.calls == []


@pytest.mark.parametrize("headers", [
    None, "bad headers", [], {},
    {"x-telegram-bot-api-secret-token": "incorrect"},
    {"x-telegram-bot-api-secret-token": "é"},
    {"x-telegram-bot-api-secret-token": 123},
    {"x-telegram-bot-api-secret-token": ["s3cret"]},
    {"x-telegram-bot-api-secret-token": "s3cret", "X-Telegram-Bot-Api-Secret-Token": "s3cret"},
])
def test_invalid_webhook_headers_rejected(harness, headers):
    processed, fake = harness
    event = {**envelope(), "headers": headers}
    assert lf.lambda_handler(event, CTX) == {"statusCode": 401}
    assert processed == [] and fake.calls == []


def test_http_body_and_headers_envelope_is_supported(harness):
    processed, fake = harness
    event = envelope()
    del event["version"], event["requestContext"]
    assert lf.lambda_handler(event, CTX) == {"statusCode": 200}
    assert processed == [] and len(fake.calls) == 1


def test_webhook_header_is_case_insensitive(harness):
    processed, fake = harness
    event = {**envelope(), "headers": {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}}
    assert lf.lambda_handler(event, CTX) == {"statusCode": 200}
    assert processed == [] and len(fake.calls) == 1


@pytest.mark.parametrize("metadata", [{"version": "2.0"}, {"requestContext": {"http": {}}}, {"headers": {}}])
def test_bodyless_http_request_requires_authentication(harness, metadata):
    processed, fake = harness
    assert lf.lambda_handler(metadata, CTX) == {"statusCode": 401}
    assert processed == [] and fake.calls == []


def test_authenticated_request_requires_body(harness):
    processed, fake = harness
    event = envelope()
    del event["body"]
    assert lf.lambda_handler(event, CTX) == {"statusCode": 400}
    assert processed == [] and fake.calls == []


@pytest.mark.parametrize("internal_event", [{"healthCheck": 1}, {lf.ASYNC_KEY: UPDATE}])
def test_http_request_cannot_be_treated_as_internal_event(harness, internal_event):
    processed, fake = harness
    assert lf.lambda_handler({**envelope(secret=None), **internal_event}, CTX) == {"statusCode": 401}
    assert lf.lambda_handler(envelope(update=internal_event), CTX) == {"statusCode": 400}
    assert processed == [] and fake.calls == []


def test_base64_encoded_authenticated_request(harness):
    processed, fake = harness
    event = envelope()
    event["body"] = base64.b64encode(event["body"].encode()).decode()
    event["isBase64Encoded"] = True
    assert lf.lambda_handler(event, CTX) == {"statusCode": 200}
    assert processed == [] and len(fake.calls) == 1


@pytest.mark.parametrize("body", ["!!", "AA==", "☀", None, []])
def test_malformed_authenticated_base64_body(harness, body):
    processed, fake = harness
    event = {**envelope(), "body": body, "isBase64Encoded": True}
    assert lf.lambda_handler(event, CTX) == {"statusCode": 400}
    assert processed == [] and fake.calls == []


@pytest.mark.parametrize("payload", [None, [], {}, "invalid"])
def test_invalid_internal_async_payload(harness, payload):
    processed, fake = harness
    assert lf.lambda_handler({lf.ASYNC_KEY: payload}, CTX) == {"statusCode": 400}
    assert processed == [] and fake.calls == []


def test_internal_events_work_when_webhook_not_configured(harness, monkeypatch):
    processed, fake = harness
    monkeypatch.setattr(lf, "WEBHOOK_SECRET", "")
    assert lf.lambda_handler({"healthCheck": 1}, CTX) == {"statusCode": 200}
    assert lf.lambda_handler({lf.ASYNC_KEY: UPDATE}, CTX) == {"statusCode": 200}
    assert processed == [5] and fake.calls == []


def test_secret_and_body_checks_happen_before_handoff(harness):
    processed, fake = harness
    assert lf.lambda_handler(envelope(secret=None), CTX)["statusCode"] == 401
    assert lf.lambda_handler({**envelope(secret=None), "body": "{not json"}, CTX)["statusCode"] == 401
    assert lf.lambda_handler({**envelope(), "body": "{not json"}, CTX)["statusCode"] == 400
    assert lf.lambda_handler(envelope(update={"foo": 1}), CTX)["statusCode"] == 400
    assert processed == [] and fake.calls == []


def test_health_check(harness):
    assert lf.lambda_handler({"healthCheck": 1}, CTX) == {"statusCode": 200}


def test_handoff_can_be_disabled(harness, monkeypatch):
    processed, fake = harness
    monkeypatch.setattr(lf, "ASYNC_HANDOFF", False)
    lf.lambda_handler(envelope(), CTX)
    assert processed == [5] and fake.calls == []


def test_error_handler_notifies_and_logs(monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    logged, answered = [], []
    monkeypatch.setattr(lf, "saveLog", lambda u, e, req, resp: logged.append((u.id, e, req, resp)))

    class Q:
        data = "SCORE TSMS 1"
        async def answer(self, text=None, show_alert=False): answered.append(text)
    from telegram import Update
    upd = NS(callback_query=Q(), effective_chat=None, effective_user=NS(id=9), effective_message=None)
    monkeypatch.setattr(lf, "Update", NS)          # let the isinstance check pass for the stub
    asyncio.run(lf.on_error(upd, NS(error=KeyError("TSMS 1"))))
    assert answered == [lf.templates.generic_error]
    assert logged == [(9, "ERROR", "SCORE TSMS 1", "KeyError: 'TSMS 1' -> ALERT")]


def test_bot_rejects_alarm_sns_events_without_processing_telegram(harness, monkeypatch):
    from unittest.mock import Mock
    import alert_notifications
    monkeypatch.setenv("ALARM_EVENTS_TOPIC_ARN", "arn:aws:sns:eu-west-2:1:alarm-events")
    handle = Mock(return_value={"statusCode": 200})
    monkeypatch.setattr(alert_notifications, "handler", handle)
    event = {"Records": [{"EventSource": "aws:sns", "Sns": {
        "TopicArn": "arn:aws:sns:eu-west-2:1:alarm-events", "Message": "{}"}}]}
    assert lf.lambda_handler(event, CTX) == {"statusCode": 401}
    handle.assert_not_called()
    assert harness[0] == [] and harness[1].calls == []


def test_alarm_shaped_http_request_cannot_bypass_webhook_secret(harness, monkeypatch):
    from unittest.mock import Mock
    import alert_notifications
    handle = Mock()
    monkeypatch.setattr(alert_notifications, "handler", handle)
    event = {"body": "{}", "Records": [{"EventSource": "aws:sns"}]}
    assert lf.lambda_handler(event, CTX) == {"statusCode": 401}
    handle.assert_not_called()


def test_untrusted_sns_topic_is_rejected(harness, monkeypatch):
    from unittest.mock import Mock
    import alert_notifications
    monkeypatch.setenv("ALARM_EVENTS_TOPIC_ARN", "expected-topic")
    handle = Mock()
    monkeypatch.setattr(alert_notifications, "handler", handle)
    assert lf.lambda_handler({"Records": [{"EventSource": "aws:sns", "Sns": {
        "TopicArn": "other-topic"}}]}, CTX) == {"statusCode": 401}
    handle.assert_not_called()


def test_explain_deadline_uses_remaining_lambda_time_and_resets(monkeypatch):
    async def fake_main(app, update):
        assert lf._invocation_deadline.get() == 107.5

    monkeypatch.setattr(lf, "monotonic", lambda: 100)
    monkeypatch.setattr(lf, "tg_bot_main", fake_main)
    context = SimpleNamespace(get_remaining_time_in_millis=lambda: 7500)
    assert lf.lambda_handler({lf.ASYNC_KEY: UPDATE}, context) == {"statusCode": 200}
    assert lf._invocation_deadline.get() is None
