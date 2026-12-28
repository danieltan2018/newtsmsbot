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



def test_official_links_loaded_and_sent_on_existing_song_message(tmp_path, monkeypatch):
    """Exercise the generated source map and real song-send handler together."""
    import runpy
    from pathlib import Path
    from telegram.constants import ChatType

    utilities = Path(__file__).resolve().parents[1] / "utilities"
    monkeypatch.syspath_prepend(str(utilities))
    monkeypatch.chdir(tmp_path)
    for directory in ("books", "media", "lambda"):
        (tmp_path / directory).mkdir()
    expected = {
        "CA 1": "https://cityalight.com/song/example/",
        "SGM 1": "https://sovereigngracemusic.com/music/songs/example/",
        "G 1": "https://gettymusic.store/products/example/",
    }
    long_body = "Synthetic first line\nSecond line\n" * 115
    for book, filename in (("CA", "ca_links.txt"), ("SGM", "sgm_links.txt"), ("G", "g_links.txt")):
        (tmp_path / f"books/{book}.txt").write_text("1 EXAMPLE\n\n" + long_body + "\n")
        (tmp_path / f"media/{filename}").write_text(
            f"1\nOfficial song page|{expected[book + ' 1']}\n\n"
        )
    (tmp_path / "books/TSMS.txt").write_text("1 OTHER\n\nSynthetic first line\nSecond line\n\n")
    for filename in ("tsms_chords.txt", "cm_chords.txt"):
        (tmp_path / f"media/{filename}").write_text("1 SYNTHETIC\nSynthetic chord\n")
    for filename in ("scores.txt", "mp3.txt", "wilds_piano.txt", "videos.txt"):
        (tmp_path / f"media/{filename}").write_text("")
    runpy.run_path(str(utilities / "cacheloader.py"))
    generated = runpy.run_path(str(tmp_path / "lambda/cache.py"))
    assert generated["SONG_PAGES"] == expected
    monkeypatch.setattr(lf, "SONG_PAGES", generated["SONG_PAGES"])
    monkeypatch.setattr(lf, "SONGS", generated["SONGS"])
    monkeypatch.setattr(lf, "TITLES", generated["TITLES"])
    monkeypatch.setattr(lf, "COMMUNITY_ENABLED", False)
    monkeypatch.setattr(lf, "CHORDS", {"CA 1": "synthetic"})
    monkeypatch.setattr(lf, "SCORES", {"CA 1": ["synthetic-score"]})
    monkeypatch.setattr(lf, "MP3", {"CA 1": ["synthetic-mp3"]})
    monkeypatch.setattr(lf, "PIANO", {"EXAMPLE": "synthetic-piano"})
    monkeypatch.setattr(lf, "VIDEOS", {"EXAMPLE": ["synthetic-video"]})
    saved = Mock()
    monkeypatch.setattr(lf, "saveLog", saved)
    user = SimpleNamespace(id=1)
    for song in (*expected, "TSMS 1"):
        chat = SimpleNamespace(type=ChatType.PRIVATE, send_message=AsyncMock())
        update = SimpleNamespace(effective_chat=chat, effective_user=user)
        asyncio.run(lf.send_song(update, SimpleNamespace(), song, {}, "CALLBACK", "synthetic"))
        chat.send_message.assert_awaited_once()
        kwargs = chat.send_message.await_args.kwargs
        assert kwargs["text"] == generated["SONGS"][song]
        if song in expected:
            assert 3500 < len(kwargs["text"]) < 4096
        buttons = [button for row in kwargs["reply_markup"].inline_keyboard for button in row]
        assert [button.url for button in buttons if button.url] == (
            [expected[song]] if song in expected else []
        )
        if song in expected:
            assert buttons[-1].text == "Official song page"
        if song == "CA 1":
            assert {b.callback_data for b in buttons[:-1]} == {
                "CHORDS CA 1", "SCORE CA 1", "MP3 CA 1", "PIANO EXAMPLE",
                "VIDEO EXAMPLE", "PPT CA 1", "EXPLAIN CA 1",
            }
        saved.assert_called_with(user, "CALLBACK", "synthetic", song)

    chat = SimpleNamespace(type=ChatType.PRIVATE, send_message=AsyncMock())
    update = SimpleNamespace(effective_chat=chat, effective_user=user)
    asyncio.run(lf.send_song(update, SimpleNamespace(), "G 1", {}, "SEARCH_HIT", "example"))
    chat.send_message.assert_awaited_once()
    saved.assert_called_with(user, "SEARCH_HIT", "example", "G 1 EXAMPLE")

    # Reject incomplete, old, malformed, mismatched, or duplicate mappings
    # before replacing the already generated cache.
    ca = tmp_path / "media/ca_links.txt"
    cache = tmp_path / "lambda/cache.py"
    valid = ca.read_text()
    old_cache = cache.read_bytes()
    row = "Official song page|https://cityalight.com/song/example/"
    for bad in (
        "1\nOther resource|https://example.org/old\n\n",
        f"1\n{row}|unexpected\n\n",
        f"1\n{row}\n\n1\n{row}\n\n",
        f"2\n{row}\n\n",
        f"1\n{row}\n{row}\n\n",
        "1\nOfficial song page|http://cityalight.com/song/example/\n\n",
        "1\nOfficial song page|https://other.example/song/example/\n\n",
        "",
    ):
        ca.write_text(bad)
        with pytest.raises(SystemExit, match="[Oo]fficial song page"):
            runpy.run_path(str(utilities / "cacheloader.py"))
        assert cache.read_bytes() == old_cache
    ca.write_text(valid)
    with (tmp_path / "books/CA.txt").open("a") as file:
        file.write("2 SECOND EXAMPLE\n\nSynthetic body\n\n")
    with pytest.raises(SystemExit, match="IDs do not match"):
        runpy.run_path(str(utilities / "cacheloader.py"))
    assert cache.read_bytes() == old_cache
    (tmp_path / "books/CA.txt").write_text("1 EXAMPLE\n\nSynthetic body\n\n")
    (tmp_path / "media/g_links.txt").unlink()
    with pytest.raises(SystemExit, match="Missing official song pages"):
        runpy.run_path(str(utilities / "cacheloader.py"))
    assert cache.read_bytes() == old_cache
