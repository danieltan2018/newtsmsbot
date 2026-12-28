"""Synthetic structural regressions for CityAlight's manual scraper."""

from pathlib import Path
from contextlib import redirect_stderr
from io import StringIO
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from ca_scraper import BASE_URL, MAX_REDIRECTS, START_URL, TIMEOUT, fetch_document, refresh_catalog


def parse(markup):
    return BeautifulSoup(markup, "html.parser")


def album_listing(*paths):
    return parse('<div class="album">' + "".join(
        f'<a href="{path}">Synthetic item</a>' for path in paths
    ) + '</div>')


def column(label, body, heading_index=5):
    # The numeric class varies; the heading/sibling relationship is stable.
    return (
        '<div class="et_pb_column">'
        f'<div class="et_pb_module et_pb_text et_pb_text_{heading_index}">'
        '<div class="et_pb_text_inner"><p>' + label + '</p></div></div>'
        f'<div class="et_pb_module et_pb_text et_pb_text_{heading_index + 1}">'
        '<div class="et_pb_text_inner">' + body + '</div></div></div>'
    )


def song_page(title, columns):
    return parse(
        '<div class="album-title et_pb_text"><div class="et_pb_text_inner">'
        + title + '</div></div>' + columns
        + '<div class="album"><a href="https://example.org/resource">Resource</a></div>'
    )


def transliterate(text):
    # A conspicuous stand-in for transliteration isolates the preservation rule.
    return text.encode("ascii", "replace").decode("ascii")


class CityAlightScraperTests(unittest.TestCase):
    def run_refresh(self, pages, *, error=None, prior=None):
        old_book, old_media = prior or (
            b"1 PREVIOUS\n\nsynthetic prior body\n\n", b"1\n\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "CA.txt"
            media = Path(directory) / "ca_links.txt"
            book.write_bytes(old_book)
            media.write_bytes(old_media)
            if error:
                with self.assertRaisesRegex(*error):
                    refresh_catalog(pages.__getitem__, transliterate, book, media)
                self.assertEqual(book.read_bytes(), old_book)
                self.assertEqual(media.read_bytes(), old_media)
                self.assertEqual(sorted(p.name for p in Path(directory).iterdir()),
                                 ["CA.txt", "ca_links.txt"])
                return None
            count = refresh_catalog(pages.__getitem__, transliterate, book, media)
            return count, book.read_text(), media.read_text()

    def test_explicit_simplified_body_instead_of_module_seven_heading(self):
        listing = album_listing("/song/example-mandarin/")
        url = BASE_URL + "/song/example-mandarin/"
        columns = (
            column("Traditional Lyrics", "<p>繁體甲<br>繁體乙</p>", 5)
            + column("Simplified Lyrics", "<p><strong>Verse 1</strong><br>简体甲<br>简体乙</p>", 7)
        )
        count, book, media = self.run_refresh({
            START_URL: listing, url: song_page("Example (Mandarin )", columns),
        })
        self.assertEqual(count, 1)
        self.assertEqual(book, "1 EXAMPLE (MANDARIN)\n\nVerse 1\n简体甲\n简体乙\n\n")
        self.assertEqual(media, f"1\nOfficial song page|{url}\n\n")

    def test_actual_script_preserved_without_mandarin_title_marker(self):
        url = BASE_URL + "/song/example/"
        count, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("示例", column("Lyrics", "<p>示例甲<br>示例乙</p>", 19)),
        })
        self.assertEqual(count, 1)
        self.assertEqual(book, "1 示例\n\n示例甲\n示例乙\n\n")

    def test_single_traditional_body_and_pinyin_are_not_transliterated(self):
        url = BASE_URL + "/song/example/"
        _, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example", column("Traditional Lyrics",
                                            "<p>nǐ hǎo<br>shì lì</p>", 12)),
        })
        self.assertEqual(book, "1 EXAMPLE\n\nnǐ hǎo\nshì lì\n\n")

    def test_generic_heading_and_inline_text_preserve_stanzas_and_order(self):
        url = BASE_URL + "/song/example/"
        _, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example (Edition )",
                           column("Lyrics", "<p><strong>Verse 1</strong><br>One <em>phrase</em>"
                                            "<br>Second line</p><p>Third line<br>Fourth line</p>", 23)),
        })
        self.assertEqual(book, "1 EXAMPLE (EDITION)\n\nVerse 1\nOne phrase\nSecond line"
                               "\n\nThird line\nFourth line\n\n")

    def test_explicit_legacy_break_span_and_nested_inline_heading(self):
        url = BASE_URL + "/song/example/"
        _, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example", column(
                "Lyrics", '<p><span><strong>Verse</strong> 1</span><br>'
                'Previous line<span class="c-mrkdwn__br"></span><span>Chorus</span><br>'
                'Next line<span class="c-mrkdwn__br"> retained</span><br>'
                '<span>Inline</span> text</p>'
            )),
        })
        self.assertEqual(book, "1 EXAMPLE\n\nVerse 1\nPrevious line\nChorus"
                               "\nNext line retained\nInline text\n\n")

    def test_missing_ambiguous_or_misplaced_heading_does_not_publish(self):
        url = BASE_URL + "/song/example/"
        for columns, expected in (
            (column("Unrecognized", "<p>Line A<br>Line B</p>"), "semantic lyrics heading"),
            (column("Lyrics", "<p>Line A<br>Line B</p>") * 2, "Ambiguous lyrics heading"),
            ('<div class="et_pb_column"><div class="et_pb_text">Lyrics</div></div>'
             '<div class="et_pb_column"><div class="et_pb_text"><p>Line A<br>Line B</p></div></div>',
             "same column"),
            (column("Lyrics", "<p>Only a heading</p>"), "insufficient lyric lines"),
        ):
            with self.subTest(expected=expected):
                self.run_refresh({
                    START_URL: album_listing("/song/example/"),
                    url: song_page("Example", columns),
                }, error=(RuntimeError, expected))

    def test_mixed_text_before_between_and_after_paragraphs_is_preserved(self):
        url = BASE_URL + "/song/example/"
        markup = (
            'Leading <span>synthetic</span> text'
            '<p><strong>Verse 1</strong><br>First <em>inline</em> phrase<br>\nSecond line</p>'
            'Inter<span>stitial</span> text<br><br>More direct text'
            '<div>Wrapper <span>text</span><p>Nested block<br>Next line</p>After block</div>'
            'Trailing <span>text</span>'
        )
        diagnostics = StringIO()
        with redirect_stderr(diagnostics):
            _, book, media = self.run_refresh({
                START_URL: album_listing("/song/example/"),
                url: song_page("Example", column("Lyrics", markup)),
            })
        self.assertEqual(book, "1 EXAMPLE\n\nLeading synthetic text\n\n"
                               "Verse 1\nFirst inline phrase\nSecond line\n\n"
                               "Interstitial text\n\nMore direct text\n\n"
                               "Wrapper text\n\nNested block\nNext line\n\n"
                               "After block\n\nTrailing text\n\n")
        self.assertIn("Rendering mixed lyrics text and blocks", diagnostics.getvalue())
        self.assertEqual(media, f"1\nOfficial song page|{url}\n\n")

    def test_nested_paragraphs_preserve_text_once_in_document_order(self):
        url = BASE_URL + "/song/example/"
        _, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example", column(
                "Lyrics", "<p>Outer paragraph<p>Nested paragraph<br>Inner line</p>Outer tail</p>"
            )),
        })
        self.assertEqual(book, "1 EXAMPLE\n\nOuter paragraph\n\nNested paragraph\nInner line"
                               "\n\nOuter tail\n\n")

    def test_no_paragraph_body_preserves_explicit_breaks_and_inline_nodes(self):
        url = BASE_URL + "/song/example/"
        _, book, _ = self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example", column(
                "Lyrics", "Line <span>one</span><br>\n  Line two<br><br>Line three"
            )),
        })
        self.assertEqual(book, "1 EXAMPLE\n\nLine one\nLine two\n\nLine three\n\n")

    def test_empty_listing_and_invalid_title_do_not_replace_pair(self):
        self.run_refresh({START_URL: album_listing()}, error=(RuntimeError, "No song links"))
        url = BASE_URL + "/song/example/"
        self.run_refresh({
            START_URL: album_listing("/song/example/"),
            url: song_page("Example<br>Other title", column("Lyrics", "<p>Line A<br>Line B</p>")),
        }, error=(RuntimeError, "Invalid title"))

    def test_later_failure_preserves_pair_and_deduplication_order(self):
        listing = album_listing("/song/a/", BASE_URL + "/song/a/", "/song/b/")
        good = song_page("Example A", column("Lyrics", "<p>Line A<br>Line B</p>"))
        self.run_refresh({
            START_URL: listing, BASE_URL + "/song/a/": good,
            BASE_URL + "/song/b/": song_page("Example B", column("Unrecognized", "<p>Line A</p>")),
        }, error=(RuntimeError, "semantic lyrics heading"))
        count, _, media = self.run_refresh({
            START_URL: listing, BASE_URL + "/song/a/": good,
            BASE_URL + "/song/b/": song_page("Example B", column("Lyrics", "<p>Line C<br>Line D</p>")),
        })
        self.assertEqual(count, 2)
        self.assertEqual(media.count("Official song page|"), 2)

    def test_shrinking_output_and_second_replace_failure_preserve_both_files(self):
        import os
        url = BASE_URL + "/song/example/"
        pages = {START_URL: album_listing("/song/example/"),
                 url: song_page("Example", column("Lyrics", "<p>Line A<br>Line B</p>"))}
        self.run_refresh(pages, prior=(
            b"1 OLD A\n\nold test body\n\n2 OLD B\n\nold test body\n\n", b"1\n\n2\n\n"
        ), error=(RuntimeError, "would shrink"))

        real_replace = os.replace

        def replace(source, destination):
            if Path(destination).name == "ca_links.txt" and Path(source).name == "candidate":
                raise OSError("synthetic second replace error")
            return real_replace(source, destination)

        with patch("os.replace", side_effect=replace):
            self.run_refresh(pages, error=(OSError, "synthetic second replace error"))

    def test_http_and_redirect_guards_before_parse(self):
        for status in (302, 429, 503):
            with self.subTest(status=status):
                get = Mock(return_value=SimpleNamespace(status_code=status, content=b"unavailable"))
                parse_html = Mock()
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    fetch_document(START_URL, get, parse_html)
                parse_html.assert_not_called()
                self.assertEqual(get.call_args.kwargs["timeout"], TIMEOUT)
                self.assertFalse(get.call_args.kwargs["allow_redirects"])

    @staticmethod
    def response(status, location=None, content=b"synthetic"):
        return SimpleNamespace(
            status_code=status, content=content,
            headers={"Location": location} if location is not None else {},
        )

    def test_same_origin_canonical_song_redirect_preserves_request_guards(self):
        url = BASE_URL + "/song/example"
        for location in ("/song/example/", "example/", BASE_URL + "/song/example/"):
            with self.subTest(location=location):
                request = Mock(side_effect=[self.response(301, location), self.response(200)])
                parser = Mock(return_value="parsed")
                self.assertEqual(fetch_document(url, request, parser), "parsed")
                self.assertEqual([call.args[0] for call in request.call_args_list],
                                 [url, url + "/"])
                for call in request.call_args_list:
                    self.assertFalse(call.kwargs["allow_redirects"])
                    self.assertEqual(call.kwargs["timeout"], TIMEOUT)
                parser.assert_called_once_with(b"synthetic", "html.parser")

    def test_resources_redirect_and_multiple_same_site_hops(self):
        request = Mock(side_effect=[
            self.response(302, "/resources"),
            self.response(307, "/resources/?edition=1"),
            self.response(200),
        ])
        self.assertEqual(fetch_document(START_URL, request, Mock(return_value="parsed")), "parsed")
        self.assertEqual([call.args[0] for call in request.call_args_list], [
            START_URL, BASE_URL + "/resources", START_URL + "?edition=1",
        ])

    def test_redirect_rejects_missing_location_external_downgrade_and_non_catalog_path(self):
        url = BASE_URL + "/song/example"
        for location, message in (
            (None, "missing redirect Location"),
            ("  ", "missing redirect Location"),
            ("https://example.org/song/example/", "outside CA catalog route"),
            ("//example.org/song/example/", "outside CA catalog route"),
            ("http://cityalight.com/song/example/", "outside CA catalog route"),
            ("https://cityalight.com:443/song/example/", "outside CA catalog route"),
            ("https://user@cityalight.com/song/example/", "outside CA catalog route"),
            ("/resources/", "outside CA catalog route"),
            ("/account/", "outside CA catalog route"),
            ("/song/%2e%2e/account/", "outside CA catalog route"),
        ):
            with self.subTest(location=location):
                request = Mock(return_value=self.response(301, location))
                parser = Mock()
                with self.assertRaisesRegex(RuntimeError, message):
                    fetch_document(url, request, parser)
                self.assertEqual(request.call_count, 1)
                parser.assert_not_called()

    def test_redirect_loop_and_hop_limit_abort_before_next_request(self):
        url = BASE_URL + "/song/example"
        loop = Mock(side_effect=[self.response(301, url + "/"), self.response(302, url)])
        with self.assertRaisesRegex(RuntimeError, "Redirect loop"):
            fetch_document(url, loop, Mock())
        self.assertEqual(loop.call_count, 2)
        endless = Mock(side_effect=[
            self.response(301, f"/song/example-{index}")
            for index in range(MAX_REDIRECTS + 1)
        ])
        parser = Mock()
        with self.assertRaisesRegex(RuntimeError, "Too many redirects"):
            fetch_document(url, endless, parser)
        self.assertEqual(endless.call_count, MAX_REDIRECTS + 1)
        parser.assert_not_called()

    def test_http_failure_after_redirect_preserves_both_outputs(self):
        url = BASE_URL + "/song/example"
        for status in (429, 500):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                book = Path(directory) / "CA.txt"
                media = Path(directory) / "ca_links.txt"
                old_book = b"1 PREVIOUS\n\nsynthetic prior body\n\n"
                old_media = b"1\n\n"
                book.write_bytes(old_book)
                media.write_bytes(old_media)
                listing_html = b'<div class="album"><a href="/song/example">Synthetic</a></div>'
                request = Mock(side_effect=[
                    self.response(200, content=listing_html),
                    self.response(301, url + "/"),
                    self.response(status),
                ])
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    refresh_catalog(lambda page: fetch_document(page, request, BeautifulSoup),
                                    transliterate, book, media)
                self.assertEqual(book.read_bytes(), old_book)
                self.assertEqual(media.read_bytes(), old_media)
                self.assertEqual(request.call_count, 3)

    def test_off_origin_song_link_rejected(self):
        self.run_refresh({START_URL: album_listing("https://example.org/song/a/")},
                         error=(RuntimeError, "outside catalog site"))


if __name__ == "__main__":
    unittest.main()
