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

from bs4 import BeautifulSoup, CData, NavigableString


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


def song_document(title, *, missing=None, body="synthetic first line\nsecond line", resource_label=None):
    lyrics = Mock()
    lyrics.find_all.return_value = [SimpleNamespace(text=body, find=lambda *_: None)] if body is not None else []
    resources = Mock()
    resources.find_all.return_value = (
        [SimpleNamespace(text=resource_label, attrs={"href": "https://example.org/resource"})]
        if resource_label is not None else []
    )
    buy = Mock()
    buy.find_all.return_value = []
    soup = Mock()
    soup.find.side_effect = [
        None if missing == "title" else SimpleNamespace(text=title),
        None if missing == "lyrics" else lyrics,
        None if missing == "resources" else resources,
        None if missing == "buy" else buy, None
    ]
    return soup


def response(status, content):
    return SimpleNamespace(status_code=status, content=content)


class SGMScraperFetchTests(unittest.TestCase):
    def run_with_fixtures(self, responses, documents, *, error=None, prior_pair=None):
        old_song = b"1 PREVIOUS\n\nlocal test content\n\n"
        old_media = b"1\nExample resource|https://example.org\n\n"
        if prior_pair is not None:
            old_song, old_media = prior_pair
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
                return BeautifulSoup(content, parser) if documents is None else documents[content]

            dependencies = {
                "requests": SimpleNamespace(get=get),
                "bs4": SimpleNamespace(BeautifulSoup=parse, CData=CData, NavigableString=NavigableString),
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
                self.assertEqual(list(song_path.parent.iterdir()), [song_path])
                self.assertEqual(list(media_path.parent.iterdir()), [media_path])
            return song_path.read_text(), media_path.read_text()

    def run_with_html(self, markup, *, error=None):
        listing_html = f'<h3><a href="{BASE}a/">Synthetic item</a></h3>'
        song_html = (
            '<h1>Synthetic item</h1>'
            '<div class="elementor-widget-theme-post-content">' + markup + '</div>'
            '<div class="song_resources"><a href="https://example.org/resource">'
            'Resource</a></div><div class="song_listen-buy"></div>'
        )
        return self.run_with_fixtures(
            {
                BASE: response(200, listing_html.encode("utf-8")),
                BASE + "a/": response(200, song_html.encode("utf-8")),
            },
            None,
            error=error,
        )

    def test_explicit_html_breaks_survive_script_entrypoint(self):
        catalog, media = self.run_with_html(
            '<p>First synthetic line<br>Second synthetic line</p>'
            '<p>Third synthetic line<br />Fourth synthetic line</p>'
        )
        self.assertEqual(
            catalog,
            "1 SYNTHETIC ITEM\n\nFirst synthetic line\nSecond synthetic line"
            "\n\nThird synthetic line\nFourth synthetic line\n\n",
        )
        self.assertEqual(media, "1\nResource|https://example.org/resource\n\n")

    def test_break_indentation_inline_text_and_explicit_empty_line(self):
        catalog, _ = self.run_with_html(
            '<p>\n <b>First</b> synthetic line\n<br />\n'
            ' <em>Second</em> line<!-- ignored -->'
            '<script>ignored</script><style>ignored</style><br/><br>\n'
            '<span>Next line</span><br/>\n</p>'
        )
        self.assertEqual(
            catalog,
            "1 SYNTHETIC ITEM\n\nFirst synthetic line\nSecond line"
            "\n\nNext line\n\n",
        )

    def test_non_break_paragraph_retains_existing_representation(self):
        catalog, _ = self.run_with_html(
            '<p>One <b>inline</b> phrase\nPlain text newline</p>'
            '<p>Second paragraph</p>'
        )
        self.assertEqual(
            catalog,
            "1 SYNTHETIC ITEM\n\nOne inline phrase\nPlain text newline"
            "\n\nSecond paragraph\n\n",
        )

    def test_empty_break_markup_preserves_existing_output_pair(self):
        self.run_with_html(
            '<p>\n <br><br />\n </p>',
            error=(RuntimeError, "No nonblank lyric paragraphs"),
        )

    def test_explicit_blank_line_before_header_like_text_preserves_pair(self):
        self.run_with_html(
            '<p>First synthetic line<br><br>99 ambiguous header</p>',
            error=(RuntimeError, "Unexpected SGM record numbers"),
        )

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

    def test_malformed_http_200_detail_preserves_both_outputs(self):
        for missing in ("title", "resources", "buy"):
            with self.subTest(missing=missing):
                self.run_with_fixtures(
                    {
                        BASE: response(200, b"listing"),
                        BASE + "a/": response(200, b"song1"),
                        BASE + "b/": response(200, b"song2"),
                    },
                    {
                        b"listing": listing([BASE + "a/", BASE + "b/"]),
                        b"song1": song_document("First example"),
                        b"song2": song_document("Second example", missing=missing),
                    },
                    error=(RuntimeError, "Missing"),
                )

    def test_all_no_lyrics_skips_preserve_existing_pair(self):
        self.run_with_fixtures(
            {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
            {b"listing": listing([BASE + "a/"]), b"song": song_document("Skipped", missing="lyrics")},
            error=(RuntimeError, "No SGM records"),
        )

    def test_empty_and_unexpected_numbered_body_preserve_pair(self):
        for body, message in (
            (" ", "No nonblank lyric paragraphs"),
            (None, "No nonblank lyric paragraphs"),
            ("synthetic line\n\n99 unexpected catalog-like header", "Unexpected SGM record numbers"),
        ):
            with self.subTest(body=body):
                self.run_with_fixtures(
                    {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
                    {b"listing": listing([BASE + "a/"]), b"song": song_document("Sample", body=body)},
                    error=(RuntimeError, message),
                )

    def test_multiline_title_preserves_existing_pair(self):
        for title in ("\nExample title", "Example title\nExtra"):
            with self.subTest(title=title):
                self.run_with_fixtures(
                    {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
                    {
                        b"listing": listing([BASE + "a/"]),
                        b"song": song_document(title, body="synthetic first line\nsecond line"),
                    },
                    error=(RuntimeError, "Invalid title"),
                )

    def test_benign_trailing_title_whitespace_keeps_existing_rendering(self):
        catalog, media = self.run_with_fixtures(
            {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
            {
                b"listing": listing([BASE + "a/"]),
                b"song": song_document("Example title\n"),
            },
        )
        self.assertEqual(catalog, "1 EXAMPLE TITLE\n\n\nsynthetic first line\nsecond line\n\n")
        self.assertEqual(media, "1\n\n")

    def test_malformed_link_row_preserves_existing_pair(self):
        self.run_with_fixtures(
            {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
            {
                b"listing": listing([BASE + "a/"]),
                b"song": song_document("Sample", resource_label="broken\n999\nlabel"),
            },
            error=(RuntimeError, "Malformed SGM link row"),
        )

    def test_shrinking_candidate_rejected_but_skip_policy_retained(self):
        responses = {
            BASE: response(200, b"listing"),
            BASE + "a/": response(200, b"song1"),
            BASE + "b/": response(200, b"song2"),
        }
        def documents():
            return {
                b"listing": listing([BASE + "a/", BASE + "b/"]),
                b"song1": song_document("Skipped", missing="lyrics"),
                b"song2": song_document("One valid record"),
            }
        prior = (
            b"1 OLD ONE\n\nlocal test body\n\n2 OLD TWO\n\nlocal test body\n\n",
            b"1\n\n2\n\n"
        )
        self.run_with_fixtures(
            responses, documents(), error=(RuntimeError, "would shrink"), prior_pair=prior
        )
        catalog, media = self.run_with_fixtures(responses, documents())
        self.assertTrue(catalog.startswith("1 ONE VALID RECORD"))
        self.assertEqual(media, "1\n\n")

    def test_second_stage_failure_preserves_both_outputs(self):
        real_temp = tempfile.NamedTemporaryFile
        def stage(*args, **kwargs):
            if kwargs["prefix"].startswith(".sgm_links"):
                raise OSError("synthetic staging failure")
            return real_temp(*args, **kwargs)
        with patch("tempfile.NamedTemporaryFile", side_effect=stage):
            self.run_with_fixtures(
                {BASE: response(200, b"listing"), BASE + "a/": response(200, b"song")},
                {b"listing": listing([BASE + "a/"]), b"song": song_document("Sample")},
                error=(OSError, "synthetic staging failure"),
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
