"""Search handler: explicit book/number lookups never degrade to fuzzy lyrics."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import lambda_function as lf


@pytest.fixture
def search_harness(monkeypatch):
    monkeypatch.setattr(lf, "SONGS", {
        "TSMS 1": "", "TSMS 9": "", "TSMS 009": "", "HGG 12": "",
        "G 7": "", "G 007": "", "G 004": "",
    })
    monkeypatch.setattr(lf, "SONG_BOOKS", frozenset({"TSMS", "HGG", "G"}))
    monkeypatch.setattr(lf, "TITLES", {
        "TSMS 1": "Sample One", "TSMS 9": "Sample Nine", "TSMS 009": "Padded Nine",
        "HGG 12": "Sample Two", "G 7": "Sample Three", "G 007": "Padded Three",
        "G 004": "Sample Four",
    })
    monkeypatch.setattr(lf, "TITLES_LOOKUP", {"SAMPLE ONE": ["TSMS 1", "HGG 12"], "PSALM": ["G 7"]})
    monkeypatch.setattr(lf, "getDbUser", Mock(return_value={}))
    registration = AsyncMock(return_value=True)
    monkeypatch.setattr(lf, "require_registration", registration)
    send = AsyncMock()
    reply = AsyncMock()
    state = AsyncMock()
    fuzzy = Mock(return_value=[("EXAMPLE", 95, "G 7")])
    monkeypatch.setattr(lf, "send_song", send)
    monkeypatch.setattr(lf, "reply_and_log", reply)
    monkeypatch.setattr(lf, "updateState", state)
    monkeypatch.setattr(lf.process, "extract", fuzzy)

    def run(text, *, registered=True):
        registration.return_value = registered
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            message=SimpleNamespace(text=text, reply_chat_action=AsyncMock()),
        )
        asyncio.run(lf.search(update, SimpleNamespace()))
        if registered:
            state.assert_awaited_once()
        else:
            state.assert_not_awaited()
        return send, reply, fuzzy

    return run


@pytest.mark.parametrize("query, expected, hint", [
    ("1", "TSMS 1", False),
    (" 001 ", "TSMS 1", False),
    ("tsms001", "TSMS 1", True),
    ("HGG 12", "HGG 12", False),
    ("hgg\t0012", "HGG 12", False),
    ("G7", "G 7", False),
    ("G 004", "G 004", False),
    ("g004", "G 004", False),
    ("G\t004", "G 004", False),
    ("G007", "G 007", False),
    ("G 7", "G 7", False),
    ("G0007", "G 7", False),
    ("009", "TSMS 9", False),
    ("TSMS009", "TSMS 009", True),
])
def test_exact_song_number(search_harness, query, expected, hint):
    send, reply, fuzzy = search_harness(query)
    send.assert_awaited_once()
    assert send.await_args.args[2:] == (expected, {}, "SEARCH_HIT", query)
    fuzzy.assert_not_called()
    assert [call.args[2] for call in reply.await_args_list] == (["SEARCH_HINT"] if hint else [])


@pytest.mark.parametrize("query", ["999999", "TSMS 999999", "HGG9999", "000", "G 0", "G4", "G 0004", "9" * 4301])
def test_missing_explicit_id_is_not_fuzzy(search_harness, query):
    send, reply, fuzzy = search_harness(query)
    send.assert_not_awaited()
    fuzzy.assert_not_called()
    reply.assert_awaited_once()
    assert reply.await_args.args[2] == "SEARCH_NONE"
    assert reply.await_args.kwargs["request"] == query


def test_title_search_still_lists_other_editions(search_harness):
    send, reply, fuzzy = search_harness("Sample One")
    assert send.await_args.args[2] == "TSMS 1"
    reply.assert_awaited_once()
    assert reply.await_args.args[2] == "SEARCH_ALSO_FOUND"
    assert reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "SONG HGG 12"
    fuzzy.assert_not_called()


def test_numbered_title_with_unknown_prefix_is_not_book_id(search_harness):
    send, reply, fuzzy = search_harness("Psalm 23")
    assert send.await_args.args[2] == "G 7"
    reply.assert_not_awaited()
    fuzzy.assert_not_called()


def test_fuzzy_lyrics_remain_available(search_harness):
    send, reply, fuzzy = search_harness("placeholder words")
    fuzzy.assert_called_once()
    send.assert_not_awaited()
    assert reply.await_args.args[2] == "SEARCH_RESULTS"


def test_registration_denied_has_no_search_side_effects(search_harness):
    send, reply, fuzzy = search_harness("TSMS 1", registered=False)
    send.assert_not_awaited()
    reply.assert_not_awaited()
    fuzzy.assert_not_called()
