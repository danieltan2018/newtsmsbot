"""Release gates: Community isolation, legacy action logs and PTB compatibility."""
import asyncio
import json
import runpy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import httpx
import pytest
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import Application, ExtBot
from telegram.request import HTTPXRequest

import ai
import lambda_function as lf


@pytest.fixture
def release(monkeypatch):
    user = NS(id=1, full_name="Test User", username="test")
    chat = NS(**{name: AsyncMock() for name in (
        "send_message", "send_action", "send_media_group", "send_audio",
        "send_video", "send_document",
    )})
    message = NS(text="28", reply_html=AsyncMock(), reply_chat_action=AsyncMock())
    query = NS(data="", answer=AsyncMock())
    update = NS(effective_user=user, effective_chat=chat, message=message, callback_query=query)
    logs = []
    monkeypatch.setattr(lf, "COMMUNITY_ENABLED", False)
    monkeypatch.setattr(lf, "saveLog", lambda u, e, req, resp: logs.append((e, req, resp)))
    monkeypatch.setattr(lf, "getDbUser", lambda u: {"Item": {"id": 1, "phone": "65", "state": 3}})
    monkeypatch.setattr(lf, "updateState", AsyncMock())
    for name in ("get_active_group", "leave_group", "try_mark_sent"):
        monkeypatch.setattr(lf.groups, name, Mock(side_effect=AssertionError("Community accessed while off")))
    monkeypatch.setattr(lf.groups, "process_search_event", AsyncMock(side_effect=AssertionError("Community search while off")))
    return update, NS(), logs


def test_search_with_community_off_preserves_hit_log(release):
    update, ctx, logs = release
    asyncio.run(lf.search(update, ctx))
    assert ("SEARCH_HIT", "28", f"TSMS 28 {lf.TITLES['TSMS 28']}") in logs
    buttons = update.effective_chat.send_message.call_args_list[0].kwargs["reply_markup"]
    assert all(not b.callback_data.startswith(("CS ", "CM ")) for row in buttons.inline_keyboard for b in row)
    lf.groups.get_active_group.assert_not_called()
    lf.groups.process_search_event.assert_not_called()


@pytest.mark.parametrize("title,expected,other_results", [
    ("We plough the fields", "TSMS 729", "1 results"),
    ("We plough the fields, and scatter", "HGG 704", None),
])
def test_title_wordings_keep_existing_song_choices(release, monkeypatch, title, expected, other_results):
    update, ctx, logs = release
    update.message.text = title
    send_song = AsyncMock()
    monkeypatch.setattr(lf, "send_song", send_song)
    asyncio.run(lf.search(update, ctx))
    assert send_song.await_args.args[2] == expected
    if other_results:
        assert ("SEARCH_ALSO_FOUND", title, other_results) in logs
    else:
        assert not any(event == "SEARCH_ALSO_FOUND" for event, _, _ in logs)


def test_old_community_button_is_rejected_without_group_access(release):
    update, ctx, logs = release
    update.callback_query.data = "GROUP_SEND TSMS 28"
    asyncio.run(lf.answer_callback(update, ctx))
    update.callback_query.answer.assert_awaited_once_with(text=lf.templates.community_disabled, show_alert=True)
    assert logs == []
    lf.groups.get_active_group.assert_not_called()


def test_leave_while_disabled_has_no_membership_side_effect(release):
    update, ctx, logs = release
    asyncio.run(lf.leave(update, ctx))
    assert logs == []
    lf.groups.leave_group.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_command_menu_matches_feature_flag(monkeypatch, enabled):
    monkeypatch.setenv("COMMUNITY_ENABLED", str(enabled).lower())
    script = Path(__file__).resolve().parents[1] / "utilities" / "set_commands.py"
    commands = runpy.run_path(str(script))["COMMANDS"]
    assert [c.command for c in commands] == ["start", "help"] + (["leave"] if enabled else [])


@pytest.mark.parametrize("action", ["SONG", "CHORDS", "SCORE", "MP3", "PIANO", "VIDEO", "PPT", "EXPLAIN"])
def test_existing_callback_log_payloads(release, monkeypatch, action):
    update, ctx, logs = release
    arg = next(iter(lf.CALLBACK_LOOKUP[action]))
    update.callback_query.data = f"{action} {arg}"
    monkeypatch.setattr(ai, "explainSong", AsyncMock(return_value=ai.Explanation(text="Explanation")))
    monkeypatch.setattr(lf, "make_ppt", lambda number: BytesIO(b"pptx"))
    asyncio.run(lf.answer_callback(update, ctx))
    assert [row for row in logs if row[0] == "CALLBACK"] == [("CALLBACK", action, arg)]


@pytest.fixture
def official_song_callback(monkeypatch):
    song = "CA 1"
    monkeypatch.setitem(lf.SONGS, song, "CA 1 SYNTHETIC\n\nSynthetic body")
    monkeypatch.setitem(lf.TITLES, song, "SYNTHETIC")
    monkeypatch.setitem(lf.SONG_PAGES, song, "https://cityalight.com/song/example/")
    return song


def test_song_callback_with_official_page_is_logged_after_one_successful_send(release, official_song_callback):
    update, ctx, logs = release
    update.callback_query.data = f"SONG {official_song_callback}"
    asyncio.run(lf.answer_callback(update, ctx))
    update.effective_chat.send_message.assert_awaited_once()
    markup = update.effective_chat.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[-1][0].url == "https://cityalight.com/song/example/"
    assert logs == [("CALLBACK", "SONG", official_song_callback)]


def test_song_callback_send_failure_does_not_log_success(release, official_song_callback):
    update, ctx, logs = release
    update.callback_query.data = f"SONG {official_song_callback}"
    update.effective_chat.send_message.side_effect = RuntimeError("song send failed")
    with pytest.raises(RuntimeError, match="song send failed"):
        asyncio.run(lf.answer_callback(update, ctx))
    assert not any(e == "CALLBACK" for e, _, _ in logs)


def test_video_attempt_is_logged_before_toast_failure(release):
    update, ctx, logs = release
    arg = next(iter(lf.CALLBACK_LOOKUP["VIDEO"]))
    update.callback_query.data = f"VIDEO {arg}"
    update.callback_query.answer.side_effect = BadRequest("expired callback")
    with pytest.raises(BadRequest, match="expired callback"):
        asyncio.run(lf.answer_callback(update, ctx))
    assert logs == [("CALLBACK", "VIDEO", arg)]


@pytest.mark.parametrize("allowed", [False, True])
def test_registration_logs_keep_existing_payload(release, dynamo, allowed):
    update, ctx, logs = release
    update.message.contact = NS(phone_number="+6512345678", user_id=1 if allowed else 2)
    asyncio.run(lf.contact(update, ctx))
    assert logs == [("CONTACT", "6512345678", "Allowed" if allowed else "Blocked")]


def test_help_log_is_unchanged(release):
    update, ctx, logs = release
    asyncio.run(lf.help_command(update, ctx))
    assert logs == [("HELP", None, None)]


@pytest.mark.parametrize("text,event,response", [
    ("Z" * 201, "SEARCH_TOO_LONG", None),
    ("QZXWQZXWQZXWQZXW", "SEARCH_NONE", None),
    ("grace amazing", "SEARCH_RESULTS", "9 results"),
])
def test_search_logs_keep_existing_payload(release, text, event, response):
    update, ctx, logs = release
    update.message.text = text
    asyncio.run(lf.search(update, ctx))
    assert (event, text, response) in logs


def test_log_row_schema_is_unchanged(dynamo):
    user = NS(id=42, full_name="Test", username=None)
    lf.saveLog(user, "CALLBACK", "SONG", "TSMS 28")
    row = dynamo.Table("test_logs").scan()["Items"][0]
    assert set(row) == {"user_id", "name", "username", "timestamp", "timestamp_iso", "event", "request", "response"}
    assert (row["event"], row["request"], row["response"]) == ("CALLBACK", "SONG", "TSMS 28")
    assert row["timestamp_iso"].endswith("+08:00")


def test_powerpoint_generation_with_current_dependencies():
    result = lf.make_ppt("TSMS 28")
    with ZipFile(result) as archive:
        assert "ppt/presentation.xml" in archive.namelist()
        assert "ppt/slides/slide1.xml" in archive.namelist()


@pytest.mark.parametrize("error,expected", [
    (None, "explanation_sent"),
    (BadRequest("chat unavailable"), "telegram_send_failed"),
    (TimedOut(), "telegram_send_unknown"),
    (NetworkError("connection lost"), "telegram_send_unknown"),
    (TimeoutError(), "telegram_send_unknown"),
])
def test_explain_outcome_is_logged_once_without_an_extra_dynamo_record(
        release, monkeypatch, caplog, error, expected):
    update, ctx, logs = release
    update.callback_query.data = "EXPLAIN TSMS 28"
    update.callback_query.answer.side_effect = BadRequest("expired callback")
    update.effective_chat.send_action.side_effect = BadRequest("typing unavailable")
    explanation = ai.Explanation(text="Explanation", attempts=2, first_http_status=503, final_http_status=200)
    generate = AsyncMock(return_value=explanation)
    monkeypatch.setattr(ai, "explainSong", generate)
    if error:
        update.effective_chat.send_message.side_effect = error

    asyncio.run(lf.answer_callback(update, ctx))

    assert logs == [("CALLBACK", "EXPLAIN", "TSMS 28")]
    generate.assert_awaited_once()
    update.effective_chat.send_message.assert_awaited_once()
    outcomes = [row for row in caplog.records if row.message == "Explain Song outcome"]
    assert len(outcomes) == 1
    assert outcomes[0].outcome == expected
    assert outcomes[0].levelname == ("ERROR" if error else "WARNING")
    assert outcomes[0].first_http_status == 503
    assert outcomes[0].final_http_status == 200


def test_explain_continues_when_the_bounded_tap_log_fails(release, monkeypatch, caplog):
    from botocore.exceptions import ClientError

    import db

    update, ctx, _ = release
    update.callback_query.data = "EXPLAIN TSMS 28"
    generate = AsyncMock(return_value=ai.Explanation(text="Explanation"))
    monkeypatch.setattr(ai, "explainSong", generate)
    attempts = []

    def unavailable(user, event, request, response):
        update.callback_query.answer.assert_awaited_once()
        config = db.table("logs").meta.client.meta.config
        assert config.connect_timeout == config.read_timeout == 0.5
        assert config.retries["total_max_attempts"] == 1
        attempts.append((event, request, response))
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    monkeypatch.setattr(lf, "saveLog", unavailable)
    asyncio.run(lf.answer_callback(update, ctx))

    assert attempts == [("CALLBACK", "EXPLAIN", "TSMS 28")]
    assert not db.bounded_log_write.get()
    generate.assert_awaited_once()
    update.effective_chat.send_message.assert_awaited_once()
    outcomes = [row for row in caplog.records if row.message == "Explain Song outcome"]
    assert len(outcomes) == 1
    assert outcomes[0].outcome == "explanation_sent"
    assert outcomes[0].tap_log_failure == "ClientError"
    assert outcomes[0].levelname == "WARNING"


def test_explain_refreshes_typing_and_stops_before_sending(release, monkeypatch):
    update, ctx, logs = release
    update.callback_query.data = "EXPLAIN TSMS 28"
    second_typing = asyncio.Event()
    typing_calls = []
    real_sleep = asyncio.sleep

    async def fast_refresh(seconds):
        assert seconds == 4
        await real_sleep(0)

    async def typing(action):
        typing_calls.append(action)
        if len(typing_calls) == 2:
            second_typing.set()

    async def generate(*args, **kwargs):
        await second_typing.wait()
        return ai.Explanation(failure_reason="http_error", attempts=2,
                              first_http_status=503, final_http_status=503)

    async def send(text, **kwargs):
        assert text == ai.UNAVAILABLE
        count = len(typing_calls)
        await real_sleep(0)
        assert len(typing_calls) == count == 2

    monkeypatch.setattr(lf.asyncio, "sleep", fast_refresh)
    monkeypatch.setattr(ai, "explainSong", generate)
    update.effective_chat.send_action.side_effect = typing
    update.effective_chat.send_message.side_effect = send
    asyncio.run(lf.answer_callback(update, ctx))
    assert typing_calls == ["typing", "typing"]


def test_ptb_processes_consecutive_warm_invocations(monkeypatch):
    """Use real PTB initialization/dispatch/HTTPX, with Telegram HTTP mocked."""
    calls = []

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            result = {"id": 123, "is_bot": True, "first_name": "Test", "username": "test_bot"}
        else:
            result = {"message_id": 10, "date": 0, "chat": {"id": 1, "type": "private"}, "text": "Welcome"}
        return httpx.Response(200, json={"ok": True, "result": result})

    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(respond)})
    bot = lf.StartupRetryBot("1:test", request=request)
    application = Application.builder().bot(bot).build()
    application.add_handler(lf.CommandHandler("start", lf.start))
    logs = []
    monkeypatch.setattr(lf, "saveLog", lambda u, e, req, resp: logs.append((e, req, resp)))
    event = {"update_id": 1, "message": {"message_id": 1, "date": 0,
        "chat": {"id": 1, "type": "private"},
        "from": {"id": 1, "is_bot": False, "first_name": "Test"},
        "text": "/start", "entities": [{"type": "bot_command", "offset": 0, "length": 6}]}}
    for update_id in (1, 2):
        event["update_id"] = update_id
        asyncio.run(lf.tg_bot_main(application, event))
    assert calls.count("sendMessage") == 2
    assert logs == [("START", None, None)] * 2


def test_community_round_trip_uses_real_telegram_request_serialization(dynamo, monkeypatch):
    from urllib.parse import parse_qs

    from telegram import Update
    from test_groups import register

    register(dynamo, 1, 2, 3)
    monkeypatch.setattr(lf, "COMMUNITY_ENABLED", True)
    calls = []

    def respond(request):
        method = request.url.path.rsplit("/", 1)[-1]
        params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        calls.append((method, params))
        if method == "getMe":
            result = {"id": 123, "is_bot": True, "first_name": "Bot", "username": "test_bot"}
        elif method == "answerCallbackQuery":
            result = True
        else:
            result = {"message_id": len(calls), "date": 0,
                      "chat": {"id": int(params["chat_id"]), "type": "private"},
                      "text": params.get("text", "")}
        return httpx.Response(200, json={"ok": True, "result": result})

    request = HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(respond)})
    application = Application.builder().bot(ExtBot("1:test", request=request)).build()
    application.add_handler(lf.MessageHandler(lf.filters.TEXT, lf.search))
    application.add_handler(lf.CallbackQueryHandler(lf.answer_callback))

    def message(uid, message_id):
        return {"message_id": message_id, "date": 0, "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "is_bot": False, "first_name": f"User {uid}"}, "text": "28"}

    async def tap(uid, message_id, button, markup=None):
        original = message(uid, message_id)
        if markup:
            original["reply_markup"] = markup
        update = {"update_id": message_id + uid, "callback_query": {
            "id": str(message_id + uid), "chat_instance": str(uid), "data": button["callback_data"],
            "from": original["from"], "message": original,
        }}
        await application.process_update(Update.de_json(update, application.bot))

    async def process():
        async with application:
            for uid in (1, 2, 3):
                update = {"update_id": uid, "message": message(uid, uid)}
                await application.process_update(Update.de_json(update, application.bot))
            invitations = [(params["chat_id"], json.loads(params["reply_markup"])["inline_keyboard"][0][0])
                           for method, params in calls
                           if method == "sendMessage" and params.get("text", "").startswith("Others are looking up")]
            assert sorted(uid for uid, _ in invitations) == ["1", "2", "3"]
            assert all("group" not in lf.getDbUser(NS(id=uid))["Item"] for uid in (1, 2, 3))
            for uid, button in invitations[:2]:
                await tap(int(uid), 10, button)
            await application.process_update(Update.de_json(
                {"update_id": 20, "message": message(1, 20)}, application.bot))
            latest = [params for method, params in calls if method == "sendMessage"][-1]
            markup = json.loads(latest["reply_markup"])
            send, roster = [row[0] for row in markup["inline_keyboard"][-2:]]
            assert send["text"] == "📢 Send to Community · 1 other"
            await tap(1, 20, roster, markup)
            await tap(1, 22, send, markup)

    asyncio.run(process())
    edits = [params for method, params in calls if method == "editMessageText"]
    assert len(edits) == 2
    assert edits[0]["text"] == edits[1]["text"]
    assert all("View Community Members" in params["reply_markup"] for params in edits)
    assert any(method == "sendMessage" and params["chat_id"] == "1" and
               params.get("text") == "2 members · You, User 2" for method, params in calls)
    received = [params for method, params in calls if method == "sendMessage"
                and "Sent by User 1" in params.get("text", "")]
    assert [params["chat_id"] for params in received] == ["2"]
    assert all(len(button.callback_data.encode()) <= 64
               for song in lf.SONGS for row in lf.community_markup("example-group", song, 1) for button in row)
