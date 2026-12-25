"""Synthetic script-entrypoint tests of SGM's pre-publication fetch guards."""

import contextlib
import io
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "utilities" / "sgm_scraper.py"
BASE = "https://sovereigngracemusic.com/music/songs/"


def listing(links, next_page=None):
    titles = []
    for href in links:
        title = Mock()
        title.find.return_value = SimpleNamespace(attrs={"href": href})
        titles.append(title)
    soup = Mock()
    soup.find_all.return_value = titles
    soup.find.return_value = (
        SimpleNamespace(attrs={"href": next_page}) if next_page is not None else None
    )
    return soup


def song_document(title):
    lyrics = Mock()
    lyrics.find_all.return_value = [SimpleNamespace(text="synthetic first line\nsecond line")]
    resources = Mock()
    resources.find_all.return_value = []
    buy = Mock()
    buy.find_all.return_value = []
    soup = Mock()
    soup.find.side_effect = [
        SimpleNamespace(text=title), lyrics, resources, buy, None
    ]
    return soup


def response(status, content):
    return SimpleNamespace(status_code=status, content=content)


class SGMScraperFetchTests(unittest.TestCase):
    def run_with_fixtures(self, responses, documents, *, error=None):
        old_song = b"1 PREVIOUS\n\nlocal test content\n\n"
        old_media = b"1\nExample resource|https://example.org\n\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "books").mkdir()
            (root / "media").mkdir()
            song_path = root / "books" / "SGM.txt"
            media_path = root / "media" / "sgm_links.txt"
            song_path.write_bytes(old_song)
            media_path.write_bytes(old_media)

            def get(url, **kwargs):
                self.assertEqual(kwargs["timeout"], (10, 30))
                self.assertFalse(kwargs["allow_redirects"])
                fixture = responses[url]
                if isinstance(fixture, Exception):
                    raise fixture
                return fixture

            def parse(content, parser):
                self.assertEqual(parser, "html.parser")
                return documents[content]

            dependencies = {
                "requests": SimpleNamespace(get=get),
                "bs4": SimpleNamespace(BeautifulSoup=parse),
                "unidecode": SimpleNamespace(unidecode=lambda text: text),
            }
            previous = Path.cwd()
            try:
                os.chdir(root)
                with patch.dict(sys.modules, dependencies), contextlib.redirect_stdout(io.StringIO()):
                    if error is not None:
                        with self.assertRaisesRegex(*error):
                            runpy.run_path(str(SCRIPT), run_name="__main__")
                    else:
                        runpy.run_path(str(SCRIPT), run_name="__main__")
            finally:
                os.chdir(previous)
            if error is not None:
                self.assertEqual(song_path.read_bytes(), old_song)
                self.assertEqual(media_path.read_bytes(), old_media)
            return song_path.read_text(), media_path.read_text()

    def test_listing_http_error_and_empty_page_preserve_both_outputs(self):
        self.run_with_fixtures(
            {BASE: response(429, b"unavailable")}, {},
            error=(RuntimeError, "HTTP 429"),
        )
        self.run_with_fixtures(
            {BASE: response(200, b"listing")}, {b"listing": listing([])},
            error=(RuntimeError, "No song links found"),
        )

    def test_redirect_and_off_origin_pagination_preserve_outputs(self):
        self.run_with_fixtures(
            {BASE: response(302, b"redirect")}, {},
            error=(RuntimeError, "HTTP 302"),
        )
        self.run_with_fixtures(
            {BASE: response(200, b"listing")},
            {b"listing": listing([BASE + "a/"], next_page="https://example.org/list")},
            error=(RuntimeError, "outside catalog site"),
        )

    def test_relative_next_page_preserves_order(self):
        catalog, media = self.run_with_fixtures(
            {
                BASE: response(200, b"listing"),
                BASE + "page/2/": response(200, b"listing2"),
                BASE + "a/": response(200, b"song1"),
                BASE + "b/": response(200, b"song2"),
            },
            {
                b"listing": listing([BASE + "a/"], next_page="page/2/"),
                b"listing2": listing([BASE + "b/"]),
                b"song1": song_document("First example"),
                b"song2": song_document("Second example"),
            },
        )
        self.assertTrue(catalog.startswith("1 FIRST EXAMPLE"))
        self.assertIn("2 SECOND EXAMPLE", catalog)
        self.assertEqual(media, "1\n\n2\n\n")

    def test_cyclic_listing_preserves_both_outputs(self):
        self.run_with_fixtures(
            {BASE: response(200, b"listing")},
            {b"listing": listing([BASE + "a/"], next_page=BASE)},
            error=(RuntimeError, "Repeated listing page"),
        )

    def test_missing_next_page_href_preserves_both_outputs(self):
        self.run_with_fixtures(
            {BASE: response(200, b"listing")},
            {b"listing": listing([BASE + "a/"], next_page="")},
            error=(RuntimeError, "Missing next-page link"),
        )

    def test_worker_http_error_preserves_both_outputs(self):
        self.run_with_fixtures(
            {
                BASE: response(200, b"listing"),
                BASE + "a/": response(200, b"song"),
                BASE + "b/": response(503, b"unavailable"),
            },
            {
                b"listing": listing([BASE + "a/", BASE + "b/"]),
                b"song": song_document("Example title"),
            },
            error=(RuntimeError, "HTTP 503"),
        )

    def test_worker_exception_is_not_swallowed(self):
        self.run_with_fixtures(
            {BASE: response(200, b"listing"), BASE + "a/": OSError("timeout")},
            {b"listing": listing([BASE + "a/"])},
            error=(OSError, "timeout"),
        )

    def test_success_preserves_original_rendering_and_link_alignment(self):
        catalog, media = self.run_with_fixtures(
            {
                BASE: response(200, b"listing"),
                BASE + "a/": response(200, b"song"),
            },
            {
                b"listing": listing([BASE + "a/"]),
                b"song": song_document("Example title"),
            },
        )
        self.assertEqual(
            catalog, "1 EXAMPLE TITLE\n\nsynthetic first line\nsecond line\n\n"
        )
        self.assertEqual(media, "1\n\n")


if __name__ == "__main__":
    unittest.main()
