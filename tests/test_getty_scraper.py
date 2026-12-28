"""Synthetic offline tests for the scraper's fail-safe publication path."""
from contextlib import redirect_stderr
from datetime import datetime, timezone
from email.utils import format_datetime
import io
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from getty_scraper import (
    BASE_URL, CACHE_TTL_SECONDS, HEADERS, IMPERSONATE, MAX_429_RETRIES,
    MAX_RETRY_AFTER, PacedFetcher, REQUEST_DELAY_SECONDS, START_URL,
    SongPageCache, TIMEOUT, collect_song_links, http_error_message, main,
    parse_retry_after, publish_catalog, refresh_catalog, retry_after_delay,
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
            PacedFetcher(get, parse, sleep=lambda _: None)(START_URL)
        parse.assert_not_called()
        self.assertEqual(get.call_args.kwargs["timeout"], TIMEOUT)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_redirect_is_not_followed_or_parsed(self):
        get = Mock(return_value=SimpleNamespace(status_code=302, content=b"redirect"))
        parse = Mock()
        with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
            PacedFetcher(get, parse, sleep=lambda _: None)(START_URL)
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

    def refresh_html(self, title, markup):
        detail = BeautifulSoup(
            '<h1 class="product-title">' + title + '</h1>'
            '<div class="song-lyrics"><div class="content-container">'
            '<div class="metafield-rich_text_field">' + markup + '</div></div></div>',
            "html.parser",
        )
        pages = {START_URL: listing(["/synthetic"]), BASE_URL + "/synthetic": detail}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "catalog.txt"
            self.assertEqual(refresh_catalog(target, fixture_fetch(pages), identity), 1)
            return target.read_text()

    def test_line_paragraph_layout_uses_explicit_blank_lines_and_keeps_metadata(self):
        output = self.refresh_html("Sample Title", (
            '<p><strong>Sample Title</strong></p><p>Unclassified prefix</p><p></p>'
            '<p>Verse 1</p><p>First <em>synthetic</em> line</p><p>Second line</p><p>&nbsp;</p>'
            '<p>Chorus</p><p>Third line</p><p>Fourth line</p><p></p><p>Unclassified suffix</p>'
        ))
        self.assertEqual(output, "1 SAMPLE TITLE\n\nUnclassified prefix\n\n"
                                 "Verse 1\nFirst synthetic line\nSecond line\n\n"
                                 "Chorus\nThird line\nFourth line\n\nUnclassified suffix\n\n")

    def test_br_stanzas_keep_paragraph_boundaries_and_cap_blank_runs(self):
        output = self.refresh_html("Example", (
            '<p><strong>Example</strong></p>'
            '<p>Verse 1<br>First <em>synthetic</em> line<br>Second line</p>'
            '<p>Chorus<br>Third line<br>Fourth line<br><br><br><br><br>Unclassified suffix</p>'
        ))
        self.assertEqual(output, "1 EXAMPLE\n\nVerse 1\nFirst synthetic line\nSecond line\n\n"
                                 "Chorus\nThird line\nFourth line\n\nUnclassified suffix\n\n")

    def test_ordinary_paragraphs_keep_stanza_boundaries_without_blank_line_pattern(self):
        output = self.refresh_html("Example", (
            '<p>First synthetic paragraph</p><p>Second synthetic paragraph</p>'
        ))
        self.assertEqual(output, "1 EXAMPLE\n\nFirst synthetic paragraph\n\nSecond synthetic paragraph\n\n")

    def test_title_like_prefix_bold_verses_and_uncertain_metadata_remain(self):
        for title, lead in (
            ("Example (Variant)", "<p><strong>Example</strong></p>"),
            ("Example", "<p><strong>Verse 1</strong></p>"),
            ("Example", "<p><strong>Example</strong> continuation</p>"),
        ):
            with self.subTest(title=title, lead=lead):
                output = self.refresh_html(title, lead + '<p>Verse 2<br>First line<br>Second line</p>')
                self.assertIn(BeautifulSoup(lead, "html.parser").get_text(), output)
        output = self.refresh_html("Example", (
            '<p><strong>Example</strong></p><p>Unlabelled continuation</p>'
        ))
        self.assertIn("\n\nExample\n\nUnlabelled continuation", output)

    def test_text_outside_paragraphs_is_not_silently_discarded(self):
        output = self.refresh_html("Example", (
            '<div>Outside metadata</div><p>Verse 1</p><p>First line</p><p></p>'
            '<p>Verse 2</p><p>Second line</p>'
        ))
        self.assertIn("Outside metadata", output)
        self.assertIn("Verse 1\n\nFirst line", output)

    def test_paragraphs_in_different_containers_do_not_enter_line_mode(self):
        output = self.refresh_html("Example", (
            '<div><p>Verse 1</p><p>First line</p><p></p></div>'
            '<div><p>Verse 2</p><p>Second line</p></div>'
        ))
        self.assertIn("Verse 1\n\nFirst line", output)

    def test_explicit_boundary_credits_removed_from_both_layouts(self):
        for markup in (
            '<p>Words and Music by Synthetic Author<br>Arranged by Synthetic Arranger<br><br>'
            'Verse 1<br>First line<br>Second line<br><br>(c) 2026 Example Publisher</p>',
            '<p>Words &amp; Music: Synthetic Author</p><p></p><p>Verse 1</p>'
            '<p>First line</p><p>Second line</p><p></p><p>Music: Synthetic Author (c) 2026</p>',
        ):
            with self.subTest(markup=markup):
                self.assertEqual(self.refresh_html("Example", markup),
                                 "1 EXAMPLE\n\nVerse 1\nFirst line\nSecond line\n\n")

    def test_observed_piano_sketches_heading_and_pd_credit_forms(self):
        output = self.refresh_html("Example Piano Sketches", (
            '<p><strong>Example</strong></p><p>Words &amp; Music: Synthetic Author<br><br>'
            'Verse 1<br>First line<br>Second line<br><br>© 2026 Publisher</p>'
        ))
        self.assertEqual(output, "1 EXAMPLE PIANO SKETCHES\n\nVerse 1\nFirst line\nSecond line\n\n")
        output = self.refresh_html("Example", (
            '<p><strong>Example</strong></p><p>PD words by: Synthetic Author, PD music by: Synthetic Composer.</p>'
            '<p>Arranged by Synthetic Arranger</p><p></p><p>Verse 1</p><p>First line</p>'
            '<p>Second line</p><p></p><p>Unknown terminal text</p>'
        ))
        self.assertEqual(output, "1 EXAMPLE\n\nVerse 1\nFirst line\nSecond line\n\nUnknown terminal text\n\n")

    def test_credit_like_interior_and_unlabelled_boundary_text_preserved(self):
        output = self.refresh_html("Example", (
            '<p>Words and music fill the room<br>Verse 1<br>First line<br>'
            'Arranged by synthetic author<br>Second line<br>'
            'Unknown footer arranged by synthetic author<br>Last line</p>'
        ))
        for fragment in ("Words and music fill the room", "Arranged by synthetic author",
                         "Unknown footer arranged by synthetic author"):
            self.assertIn(fragment, output)
        output = self.refresh_html("Example", (
            '<p>Verse 1<br>First line<br>Second line<br>'
            '(c) 2026 Example Publisher<br>Unknown trailing text</p>'
        ))
        self.assertIn("(c) 2026 Example Publisher", output)
        self.assertIn("Unknown trailing text", output)

    def test_display_only_credit_cleanup_keeps_distinct_record_ids(self):
        pages = {
            START_URL: listing(["/one", "/two"]),
            BASE_URL + "/one": document("Example A", "Synthetic first\nSynthetic second\n(c) 2026 A"),
            BASE_URL + "/two": document("Example B", "Synthetic first\nSynthetic second\n(c) 2026 B"),
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "catalog.txt"
            self.assertEqual(refresh_catalog(target, fixture_fetch(pages), identity), 2)
            self.assertEqual(target.read_text(), "1 EXAMPLE A\n\nSynthetic first\nSynthetic second\n\n"
                                                "2 EXAMPLE B\n\nSynthetic first\nSynthetic second\n\n")

    def test_official_links_follow_deduplicated_ids_and_pair_rollback(self):
        def pages():
            return {
                START_URL: listing(["/a", "/b", "/c"]),
                BASE_URL + "/a": document("Example A", "Synthetic first\nSynthetic second"),
                BASE_URL + "/b": document("Example B", "Synthetic first\nSynthetic second"),
                BASE_URL + "/c": document("Example C", "Synthetic third\nSynthetic fourth"),
            }
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "G.txt"
            media = Path(directory) / "g_links.txt"
            old_book = b"1 OLD\n\nPrevious body\n\n"
            old_media = b"1\nOfficial Song Page|https://example.org/old\n\n"
            book.write_bytes(old_book)
            media.write_bytes(old_media)
            import os
            replace = os.replace
            def fail_second(source, destination):
                if Path(destination) == media and Path(source).name == "candidate":
                    raise OSError("second replace failed")
                return replace(source, destination)
            with patch("scraper_common.os.replace", side_effect=fail_second):
                with self.assertRaisesRegex(OSError, "second replace"):
                    refresh_catalog(book, fixture_fetch(pages()), identity, media)
            self.assertEqual(book.read_bytes(), old_book)
            self.assertEqual(media.read_bytes(), old_media)
            count = refresh_catalog(book, fixture_fetch(pages()), identity, media)
            self.assertEqual(count, 2)
            self.assertEqual(media.read_text(), (
                f"1\nOfficial Song Page|{BASE_URL}/a\n\n"
                f"2\nOfficial Song Page|{BASE_URL}/c\n\n"
            ))
            self.assertIn("2 EXAMPLE C", book.read_text())

    def test_only_metadata_remains_fails_before_publication(self):
        pages = {
            START_URL: listing(["/one"]),
            BASE_URL + "/one": document("Example", "Words and Music by Example Author\n(c) 2026 Publisher"),
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "catalog.txt"
            old = b"1 PREVIOUS\n\nold test body\n\n"
            target.write_bytes(old)
            with self.assertRaisesRegex(RuntimeError, "No lyrics remain"):
                refresh_catalog(target, fixture_fetch(pages), identity)
            self.assertEqual(target.read_bytes(), old)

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

    def test_one_fetcher_paces_sequential_requests_without_custom_headers(self):
        responses = [SimpleNamespace(status_code=200, content=b"first"),
                     SimpleNamespace(status_code=200, content=b"second")]
        get = Mock(side_effect=responses)
        parse = Mock(side_effect=["first", "second"])
        sleeps = []
        fetcher = PacedFetcher(get, parse, sleep=sleeps.append)
        self.assertEqual(fetcher(START_URL), "first")
        self.assertEqual(fetcher(BASE_URL + "/products/example"), "second")
        self.assertEqual(sleeps, [REQUEST_DELAY_SECONDS])
        for call in get.call_args_list:
            self.assertEqual(call.kwargs, {"timeout": TIMEOUT, "allow_redirects": False})

    def test_retry_after_numeric_date_and_conservative_fallback(self):
        fixed_now = 1_700_000_000
        def response(header):
            return SimpleNamespace(headers={"Retry-After": header})
        self.assertEqual(retry_after_delay(response("15"), 0, lambda: fixed_now), 15)
        self.assertEqual(retry_after_delay(response("125.5"), 0, lambda: fixed_now), 125.5)
        future = format_datetime(datetime.fromtimestamp(fixed_now + 35, tz=timezone.utc), usegmt=True)
        past = format_datetime(datetime.fromtimestamp(fixed_now - 35, tz=timezone.utc), usegmt=True)
        self.assertEqual(retry_after_delay(response(future), 0, lambda: fixed_now), 35)
        self.assertEqual(retry_after_delay(response(past), 0, lambda: fixed_now), 0)
        for header in ("", "invalid", "-2"):
            self.assertEqual(retry_after_delay(response(header), 0, lambda: fixed_now), 30)
            self.assertEqual(retry_after_delay(response(header), 1, lambda: fixed_now), 60)

    def test_429_retries_honor_entire_retry_after_and_minimum_pacing(self):
        get = Mock(side_effect=[
            SimpleNamespace(status_code=429, headers={"Retry-After": "35"}, content=b"throttled"),
            SimpleNamespace(status_code=429, headers={"Retry-After": "0"}, content=b"throttled"),
            SimpleNamespace(status_code=200, content=b"success"),
        ])
        parse = Mock(return_value="parsed")
        sleeps = []
        fetcher = PacedFetcher(get, parse, sleep=sleeps.append)
        self.assertEqual(fetcher(START_URL), "parsed")
        self.assertEqual(sleeps, [35, REQUEST_DELAY_SECONDS])
        parse.assert_called_once_with(b"success", "html.parser")

    def test_retry_after_beyond_patience_aborts_without_shortening(self):
        fixed_now = 1_700_000_000
        future = format_datetime(datetime.fromtimestamp(fixed_now + MAX_RETRY_AFTER + 1, tz=timezone.utc), usegmt=True)
        for header in (str(MAX_RETRY_AFTER + 1), "99999", future):
            with self.subTest(header=header):
                get = Mock(return_value=SimpleNamespace(status_code=429, headers={"Retry-After": header}, content=b"throttled"))
                parse = Mock()
                sleeps = []
                with self.assertRaisesRegex(RuntimeError, "Retry-After exceeds"):
                    PacedFetcher(get, parse, sleep=sleeps.append, now=lambda: fixed_now)(START_URL)
                get.assert_called_once()
                parse.assert_not_called()
                self.assertEqual(sleeps, [])

    def test_429_exhaustion_stops_after_bounded_conservative_backoff(self):
        get = Mock(return_value=SimpleNamespace(status_code=429, headers={}, content=b"throttled"))
        parse = Mock()
        sleeps = []
        with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
            PacedFetcher(get, parse, sleep=sleeps.append)(START_URL)
        self.assertEqual(get.call_count, MAX_429_RETRIES + 1)
        self.assertEqual(sleeps, [30, 60])
        parse.assert_not_called()

    def test_other_http_errors_never_retry_or_parse(self):
        for status in (400, 403, 404, 500, 503):
            with self.subTest(status=status):
                get = Mock(return_value=SimpleNamespace(status_code=status, content=b"unavailable"))
                parse = Mock()
                sleeps = []
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    PacedFetcher(get, parse, sleep=sleeps.append)(START_URL)
                get.assert_called_once()
                parse.assert_not_called()
                self.assertEqual(sleeps, [])

    def test_rate_limit_or_block_on_detail_preserves_both_existing_outputs(self):
        for status, headers in ((429, {"Retry-After": "120"}), (403, {"CF-Mitigated": "challenge"})):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                book = Path(temp) / "G.txt"
                media = Path(temp) / "g_links.txt"
                old_book = b"1 OLD\n\nSynthetic existing body\n\n"
                old_media = b"1\nOfficial Song Page|https://gettymusic.store/products/old\n\n"
                book.write_bytes(old_book)
                media.write_bytes(old_media)
                get = Mock(side_effect=[
                    SimpleNamespace(status_code=200, content=b"listing"),
                    SimpleNamespace(status_code=status, headers=headers, content=b"unavailable"),
                ])
                parse = Mock(return_value=listing(["/products/example"]))
                sleeps = []
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    refresh_catalog(book, PacedFetcher(get, parse, sleep=sleeps.append), identity, media)
                self.assertEqual(get.call_count, 2)
                self.assertEqual(sleeps, [REQUEST_DELAY_SECONDS])
                self.assertEqual(parse.call_count, 1)
                self.assertEqual(book.read_bytes(), old_book)
                self.assertEqual(media.read_bytes(), old_media)

    def test_403_error_includes_diagnostic_headers_without_retrying(self):
        response = SimpleNamespace(
            status_code=403,
            headers={"Server": "cloudflare", "CF-Mitigated": "challenge", "X-Other": "ignored"},
            content=b"forbidden",
        )
        get = Mock(return_value=response)
        parse = Mock()
        fetcher = PacedFetcher(get, parse, sleep=lambda _: None)
        with self.assertRaisesRegex(RuntimeError, r"HTTP 403.*server=cloudflare.*cf-mitigated=challenge") as caught:
            fetcher(START_URL)
        self.assertNotIn("X-Other", str(caught.exception))
        self.assertEqual(get.call_count, 1)
        parse.assert_not_called()
        self.assertIn("server=cloudflare", http_error_message(response, START_URL))

    def test_fallback_backoff_never_claims_retry_after_exceeded(self):
        self.assertIsNone(parse_retry_after(SimpleNamespace(headers={}), lambda: 0))
        get = Mock(return_value=SimpleNamespace(status_code=429, headers={}, content=b"throttled"))
        parse = Mock()
        sleeps = []
        with patch("getty_scraper.BACKOFF_BASE_SECONDS", MAX_RETRY_AFTER + 10):
            with self.assertRaises(RuntimeError) as caught:
                PacedFetcher(get, parse, sleep=sleeps.append)(START_URL)
        self.assertIn("HTTP 429", str(caught.exception))
        self.assertNotIn("Retry-After exceeds", str(caught.exception))
        self.assertEqual(sleeps, [MAX_RETRY_AFTER, MAX_RETRY_AFTER])
        parse.assert_not_called()

    def test_song_cache_caches_only_validated_song_pages_and_skips_sleep_on_hit(self):
        song_url = BASE_URL + "/products/a"
        listing_html = b'<div class="songs-product-box"><a href="/products/a">A</a></div>'
        song_html = (
            b'<h1 class="product-title">Example A</h1>'
            b'<div class="song-lyrics"><div class="content-container">'
            b'<p>First line<br>Second line</p></div></div>'
        )
        soft_error_pages = (
            (b"<html><body>Maintenance page</body></html>", "Missing title"),
            (b'<h1 class="product-title">Maintenance</h1>', "Missing content container"),
        )
        fetched = []

        def make_get(body_for_song):
            def fake_get(url, timeout, allow_redirects):
                fetched.append(url)
                body = listing_html if url == START_URL else body_for_song
                return SimpleNamespace(status_code=200, headers={}, content=body)
            return fake_get

        with tempfile.TemporaryDirectory() as temp:
            cache_dir = Path(temp) / "cache"
            target = Path(temp) / "catalog.txt"
            cache = SongPageCache(cache_dir)

            # Soft-error HTTP 200 song pages must fail validation and never be cached.
            for bad_html, pattern in soft_error_pages:
                with self.subTest(pattern=pattern):
                    with self.assertRaisesRegex(RuntimeError, pattern):
                        refresh_catalog(
                            target,
                            PacedFetcher(make_get(bad_html), BeautifulSoup, sleep=lambda _: None),
                            identity,
                            song_cache=cache,
                        )
                    self.assertFalse(cache_dir.exists())

            fetched.clear()
            sleeps_first = []
            self.assertEqual(
                refresh_catalog(
                    target,
                    PacedFetcher(make_get(song_html), BeautifulSoup, sleep=sleeps_first.append),
                    identity,
                    song_cache=cache,
                ),
                1,
            )
            self.assertEqual(fetched, [START_URL, song_url])
            self.assertEqual(sleeps_first, [REQUEST_DELAY_SECONDS])
            self.assertEqual(len(list(cache_dir.glob("*.html"))), 1)
            self.assertEqual(list(cache_dir.glob("*.tmp")), [])

            # Second run refreshes listing pages but serves the validated song from cache with no sleep.
            sleeps_second = []
            self.assertEqual(
                refresh_catalog(
                    target,
                    PacedFetcher(make_get(song_html), BeautifulSoup, sleep=sleeps_second.append),
                    identity,
                    song_cache=cache,
                ),
                1,
            )
            self.assertEqual(fetched, [START_URL, song_url, START_URL])
            self.assertEqual(sleeps_second, [])

    def test_song_cache_expires_entries_older_than_ttl_and_clears_only_tracked_files(self):
        url = BASE_URL + "/products/a"
        with tempfile.TemporaryDirectory() as temp:
            cache_dir = Path(temp) / "cache"
            cache = SongPageCache(cache_dir, now=lambda: 1000.0)
            cache.write(url, b"cached")
            cached_file = next(cache_dir.glob("*.html"))
            os.utime(cached_file, (1000.0, 1000.0))

            fresh = SongPageCache(cache_dir, now=lambda: 1000.0 + CACHE_TTL_SECONDS - 1)
            self.assertEqual(fresh.read(url), b"cached")
            self.assertEqual(fresh.hits, 1)

            stale = SongPageCache(cache_dir, now=lambda: 1000.0 + CACHE_TTL_SECONDS + 1)
            self.assertIsNone(stale.read(url))
            self.assertEqual(stale.hits, 0)

            unrelated = cache_dir / "other.txt"
            unrelated.write_text("keep")
            fresh.clear_touched()
            self.assertFalse(cached_file.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(cache_dir.exists())

            unrelated.unlink()
            fresh.write(url, b"again")
            fresh.clear_touched()
            self.assertFalse(cache_dir.exists())

    def test_main_clears_song_cache_on_default_publish_but_keeps_on_preview(self):
        session = Mock()
        session_cm = MagicMock()
        session_cm.__enter__.return_value = session
        session_cm.__exit__.return_value = False
        curl_requests = SimpleNamespace(Session=Mock(return_value=session_cm))
        dependencies = {
            "curl_cffi": SimpleNamespace(__version__="0.17.1", requests=curl_requests),
            "curl_cffi.requests": curl_requests,
            "bs4": SimpleNamespace(BeautifulSoup=Mock()),
            "unidecode": SimpleNamespace(unidecode=identity),
        }

        def fake_refresh(output, fetcher, transliterate, media_path=None, *, song_cache=None):
            song_cache.write(BASE_URL + "/products/a", b"ok")
            return 1

        with tempfile.TemporaryDirectory() as temp:
            cache_dir = Path(temp) / "cache"
            with patch.dict(sys.modules, dependencies), \
                 patch("getty_scraper.refresh_catalog", side_effect=fake_refresh), \
                 redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--output", "./preview.txt", "--cache-dir", str(cache_dir)]), 0)
                self.assertEqual(len(list(cache_dir.glob("*.html"))), 1)
                self.assertEqual(main(["--cache-dir", str(cache_dir)]), 0)
                self.assertFalse(cache_dir.exists())

    def test_song_cache_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            real_dir = Path(temp) / "real"
            real_dir.mkdir()
            link_dir = Path(temp) / "link"
            link_dir.symlink_to(real_dir)
            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                SongPageCache(link_dir).read(BASE_URL + "/products/a")

            cache = SongPageCache(real_dir)
            cache.write(BASE_URL + "/products/a", b"ok")
            cached_file = next(real_dir.glob("*.html"))
            cached_file.unlink()
            target_file = Path(temp) / "outside.html"
            target_file.write_bytes(b"outside")
            cached_file.symlink_to(target_file)
            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                cache.read(BASE_URL + "/products/a")

    def test_main_prefers_curl_cffi_session_and_logs_backend(self):
        session = Mock()
        session_cm = MagicMock()
        session_cm.__enter__.return_value = session
        session_cm.__exit__.return_value = False
        mock_session_cls = Mock(return_value=session_cm)
        curl_requests = SimpleNamespace(Session=mock_session_cls)
        dependencies = {
            "curl_cffi": SimpleNamespace(__version__="0.17.1", requests=curl_requests),
            "curl_cffi.requests": curl_requests,
            "bs4": SimpleNamespace(BeautifulSoup=Mock()),
            "unidecode": SimpleNamespace(unidecode=identity),
        }
        stderr = io.StringIO()
        with patch.dict(sys.modules, dependencies), \
             patch("getty_scraper.refresh_catalog", return_value=1) as refresh, \
             redirect_stderr(stderr):
            self.assertEqual(main(["--output", "./preview.txt", "--cache-dir", "/tmp/getty-test-cache"]), 0)
        mock_session_cls.assert_called_once_with(impersonate=IMPERSONATE)
        self.assertIn("Using curl_cffi 0.17.1", stderr.getvalue())
        fetcher = refresh.call_args.args[1]
        self.assertIsInstance(fetcher, PacedFetcher)
        self.assertIs(fetcher.request_get, session.get)
        song_cache = refresh.call_args.kwargs["song_cache"]
        self.assertIsInstance(song_cache, SongPageCache)
        self.assertEqual(song_cache.cache_dir, Path("/tmp/getty-test-cache"))
        session_cm.__enter__.assert_called_once()
        session_cm.__exit__.assert_called_once()

    def test_default_and_explicit_default_path_publish_pair_but_alternate_is_book_only(self):
        session = Mock()
        session_cm = MagicMock()
        session_cm.headers = {}
        session_cm.__enter__.return_value = session
        session_cm.__exit__.return_value = False
        dependencies = {
            "curl_cffi": None,
            "curl_cffi.requests": None,
            "requests": SimpleNamespace(Session=Mock(return_value=session_cm)),
            "bs4": SimpleNamespace(BeautifulSoup=Mock()),
            "unidecode": SimpleNamespace(unidecode=identity),
        }
        stderr = io.StringIO()
        with patch.dict(sys.modules, dependencies), \
             patch("getty_scraper.refresh_catalog", return_value=1) as refresh, \
             redirect_stderr(stderr):
            for args in ([], ["--output", str(Path("./books/G.txt").resolve())]):
                self.assertEqual(main(args), 0)
                self.assertEqual(refresh.call_args.kwargs["media_path"], Path("./media/g_links.txt"))
                fetcher = refresh.call_args.args[1]
                self.assertIsInstance(fetcher, PacedFetcher)
                self.assertIs(fetcher.request_get, session.get)
                self.assertIsNone(refresh.call_args.kwargs["song_cache"])
            self.assertEqual(main(["--output", "./preview.txt"]), 0)
            self.assertIsNone(refresh.call_args.kwargs["media_path"])
        self.assertEqual(session_cm.headers["User-Agent"], HEADERS["User-Agent"])
        self.assertIn("falling back to requests", stderr.getvalue())
        self.assertEqual(session_cm.__enter__.call_count, 3)
        self.assertEqual(session_cm.__exit__.call_count, 3)

    def test_command_entrypoint_preserves_file_on_http_429(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            target.write_text("1 PREVIOUS\n\nold test body\n\n")
            response = SimpleNamespace(status_code=429, headers={}, content=b"unavailable")
            session = Mock()
            session.get.return_value = response
            session_cm = MagicMock()
            session_cm.headers = {}
            session_cm.__enter__.return_value = session
            session_cm.__exit__.return_value = False
            dependencies = {
                "curl_cffi": None,
                "curl_cffi.requests": None,
                "requests": SimpleNamespace(Session=Mock(return_value=session_cm)),
                "bs4": SimpleNamespace(BeautifulSoup=Mock()),
                "unidecode": SimpleNamespace(unidecode=identity),
            }
            with patch.dict(sys.modules, dependencies), patch("getty_scraper.time.sleep") as mock_sleep:
                with self.assertRaises(SystemExit) as caught:
                    main(["--output", str(target)])
            self.assertEqual(caught.exception.code, 1)
            self.assertEqual(session.get.call_count, MAX_429_RETRIES + 1)
            self.assertEqual(mock_sleep.call_count, MAX_429_RETRIES)
            self.assertIn("PREVIOUS", target.read_text())
            dependencies["bs4"].BeautifulSoup.assert_not_called()
            session_cm.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
