"""Synthetic offline tests for the scraper's fail-safe publication path."""
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from getty_scraper import (
    BASE_URL, START_URL, TIMEOUT, collect_song_links,
    fetch_document, main, publish_catalog, refresh_catalog,
)


def listing(links, next_link=None):
    cards = []
    for href in links:
        card = Mock()
        card.find.return_value = SimpleNamespace(attrs={"href": href})
        cards.append(card)
    result = Mock()
    result.find_all.return_value = cards
    result.find.return_value = (
        SimpleNamespace(attrs={"href": next_link}) if next_link else None
    )
    return result


def document(title, body):
    soup = Mock()
    if title is None:
        title_node = None
    else:
        title_node = SimpleNamespace(text=title)
    outer = Mock()
    if body is None:
        outer.find.return_value = None
    else:
        content = Mock()
        content.text = body
        content.find_all.return_value = []
        content.select.return_value = []
        outer.find.return_value = content
    soup.find.side_effect = [title_node, outer]
    return soup


def fixture_fetch(pages):
    return lambda url: pages[url]


def identity(text):
    return text


class GettyScraperSafetyTests(unittest.TestCase):
    def test_http_status_checked_before_parse(self):
        get = Mock(return_value=SimpleNamespace(status_code=429, content=b"unavailable"))
        parse = Mock()
        with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
            fetch_document(START_URL, get, parse)
        parse.assert_not_called()
        self.assertEqual(get.call_args.kwargs["timeout"], TIMEOUT)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_redirect_is_not_followed_or_parsed(self):
        get = Mock(return_value=SimpleNamespace(status_code=302, content=b"redirect"))
        parse = Mock()
        with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
            fetch_document(START_URL, get, parse)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        parse.assert_not_called()

    def test_listing_guards_empty_and_cycle(self):
        with self.assertRaisesRegex(RuntimeError, "No song links"):
            collect_song_links(fixture_fetch({START_URL: listing([])}))
        with self.assertRaisesRegex(RuntimeError, "Repeated listing page"):
            collect_song_links(fixture_fetch({START_URL: listing(["/a"], START_URL)}))

    def test_malformed_product_card_preserves_existing_catalog(self):
        for missing_href in (None, "", " "):
            with self.subTest(missing_href=missing_href), tempfile.TemporaryDirectory() as temp:
                target = Path(temp) / "catalog.txt"
                old = b"1 PREVIOUS\n\nold test body\n\n"
                target.write_bytes(old)
                fetch = fixture_fetch({START_URL: listing(["/a", missing_href])})
                with self.assertRaisesRegex(RuntimeError, "Missing song link in product card 2"):
                    refresh_catalog(target, fetch, identity)
                self.assertEqual(target.read_bytes(), old)

    def test_listing_nonlocal_link(self):
        with self.assertRaisesRegex(RuntimeError, "outside catalog site"):
            collect_song_links(fixture_fetch({START_URL: listing(["https://example.org/a"])}))

    def test_listing_relative_next_link(self):
        pages = {
            START_URL: listing(["/a"], "?page=2"),
            BASE_URL + "/collections/all-songs?page=2": listing(["/b"]),
        }
        self.assertEqual(
            collect_song_links(fixture_fetch(pages)), [BASE_URL + "/a", BASE_URL + "/b"]
        )

    def test_refresh_keeps_order_spacing_and_deduplicates(self):
        pages = {
            START_URL: listing(["/a", "/b", "/c"]),
            BASE_URL + "/a": document("Example A", "synthetic first line\nsecond line"),
            BASE_URL + "/b": document("Example B", "synthetic first line\nsecond line"),
            BASE_URL + "/c": document("Example C", "another first line\nsecond line"),
        }
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            count = refresh_catalog(target, fixture_fetch(pages), identity)
            self.assertEqual(count, 2)
            self.assertEqual(
                target.read_text(),
                "1 EXAMPLE A\n\nsynthetic first line\nsecond line\n\n"
                "2 EXAMPLE C\n\nanother first line\nsecond line\n\n",
            )

    def test_later_error_preserves_existing_bytes(self):
        old = b"1 PREVIOUS\n\nold test body\n\n"
        for second in (document(None, "body"), document("Example B", None)):
            with tempfile.TemporaryDirectory() as temp:
                target = Path(temp) / "catalog.txt"
                target.write_bytes(old)
                pages = {
                    START_URL: listing(["/a", "/b"]),
                    BASE_URL + "/a": document("Example A", "test first\nsecond"),
                    BASE_URL + "/b": second,
                }
                with self.assertRaisesRegex(RuntimeError, "Missing"):
                    refresh_catalog(target, fixture_fetch(pages), identity)
                self.assertEqual(target.read_bytes(), old)
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_empty_and_shrinking_catalogs_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            old = "1 FIRST\n\nold test body\n\n2 SECOND\n\nold test body\n\n"
            target.write_text(old)
            with self.assertRaisesRegex(RuntimeError, "No records"):
                publish_catalog(target, [])
            with self.assertRaisesRegex(RuntimeError, "would shrink"):
                publish_catalog(target, ["1 REPLACEMENT\n\nnew test body\n\n"])
            self.assertEqual(target.read_text(), old)

    def test_atomic_failure_cleanup_and_preserve_file_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            target.write_text("1 PREVIOUS\n\nold test body\n\n")
            target.chmod(0o640)
            records = ["1 NEW\n\nnew test body\n\n"]
            with patch("getty_scraper.os.replace", side_effect=OSError("disk failure")):
                with self.assertRaisesRegex(OSError, "disk failure"):
                    publish_catalog(target, records)
            self.assertIn("PREVIOUS", target.read_text())
            self.assertEqual(list(target.parent.iterdir()), [target])
            publish_catalog(target, records)
            self.assertEqual(target.read_text(), "".join(records))
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_command_entrypoint_preserves_file_on_http_429(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            target.write_text("1 PREVIOUS\n\nold test body\n\n")
            response = SimpleNamespace(status_code=429, content=b"unavailable")
            dependencies = {
                "requests": SimpleNamespace(get=Mock(return_value=response)),
                "bs4": SimpleNamespace(BeautifulSoup=Mock()),
                "unidecode": SimpleNamespace(unidecode=identity),
            }
            with patch.dict(sys.modules, dependencies):
                with self.assertRaises(SystemExit) as caught:
                    main(["--output", str(target)])
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("PREVIOUS", target.read_text())
            dependencies["bs4"].BeautifulSoup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
