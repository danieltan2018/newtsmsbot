"""Synthetic offline tests for the scraper's fail-safe publication path."""
from contextlib import redirect_stderr
from datetime import datetime, timezone
from email.utils import format_datetime
import io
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
    BASE_URL, BrowserFetcher, HEADERS, IMPERSONATE, MAX_429_RETRIES,
    MAX_RETRY_AFTER, RotatingSession, START_URL, TIMEOUT, collect_song_links,
    fetch_document, http_error_message, main, publish_catalog,
    refresh_catalog, request_headers, retry_after_delay,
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

    def test_browser_headers_and_referer_progression_across_pages_and_songs(self):
        page_two = BASE_URL + "/collections/all-songs?page=2"
        song_a = BASE_URL + "/products/a"
        song_b = BASE_URL + "/products/b"
        pages = {
            START_URL: listing(["/products/a"], "?page=2"),
            page_two: listing(["/products/b"]),
            song_a: document("Example A", "First line\nSecond line"),
            song_b: document("Example B", "Third line\nFourth line"),
        }
        seen = []

        def fake_get(url, headers, timeout, allow_redirects):
            seen.append((url, dict(headers)))
            self.assertEqual(timeout, TIMEOUT)
            self.assertFalse(allow_redirects)
            return SimpleNamespace(status_code=200, content=url.encode("utf-8"))

        sleeps = []
        fetcher = BrowserFetcher(
            fake_get,
            lambda content, parser: pages[content.decode("utf-8")],
            sleep=sleeps.append,
            uniform=lambda low, high: 1.25,
        )
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "catalog.txt"
            self.assertEqual(refresh_catalog(target, fetcher, identity), 2)

        self.assertEqual([url for url, _ in seen], [START_URL, page_two, song_a, song_b])
        self.assertNotIn("Accept-Encoding", HEADERS)
        self.assertNotIn("Upgrade-Insecure-Requests", HEADERS)
        for key in HEADERS:
            lowered = key.lower()
            self.assertFalse(lowered.startswith("sec-ch-ua"), key)
            self.assertFalse(lowered.startswith("sec-fetch-"), key)
        first_headers = seen[0][1]
        self.assertNotIn("Referer", first_headers)
        for key in ("User-Agent", "Accept", "Accept-Language"):
            self.assertEqual(first_headers[key], HEADERS[key])

        self.assertEqual(seen[1][1]["Referer"], START_URL)
        self.assertEqual(seen[2][1]["Referer"], START_URL)
        self.assertEqual(seen[3][1]["Referer"], page_two)
        # No sleep before the first request; one paced delay before each subsequent request.
        self.assertEqual(sleeps, [1.25, 1.25, 1.25])

    def test_cross_origin_referer_is_not_sent(self):
        for ref in ("https://example.org/other", "http://gettymusic.store/collections/all-songs"):
            with self.subTest(ref=ref):
                headers = request_headers(ref)
                self.assertNotIn("Referer", headers)

    def test_retry_after_delay_numeric_date_clamp_and_fallback(self):
        fixed_now = 1_700_000_000.0
        resp = lambda value: SimpleNamespace(headers={"retry-after": value})
        self.assertEqual(retry_after_delay(resp("5"), 0, lambda a, b: 0.5, now=lambda: fixed_now), 5.0)
        self.assertEqual(retry_after_delay(resp("999"), 0, lambda a, b: 0.5, now=lambda: fixed_now), MAX_RETRY_AFTER)
        future_date = format_datetime(datetime.fromtimestamp(fixed_now + 12, tz=timezone.utc), usegmt=True)
        self.assertAlmostEqual(
            retry_after_delay(resp(future_date), 0, lambda a, b: 0.5, now=lambda: fixed_now),
            12.0,
            places=2,
        )
        past_date = format_datetime(datetime.fromtimestamp(fixed_now - 30, tz=timezone.utc), usegmt=True)
        self.assertEqual(retry_after_delay(resp(past_date), 0, lambda a, b: 0.5, now=lambda: fixed_now), 0.0)
        for bad in ("-1", "nan", "inf", "not-a-date", ""):
            with self.subTest(bad=bad):
                self.assertEqual(retry_after_delay(resp(bad), 0, lambda a, b: 0.5, now=lambda: fixed_now), 2.5)
                self.assertEqual(retry_after_delay(resp(bad), 1, lambda a, b: 0.5, now=lambda: fixed_now), 4.5)

    def test_browser_fetcher_retries_429_with_retry_after_and_succeeds(self):
        responses = iter([
            SimpleNamespace(status_code=429, headers={"Retry-After": "5"}, content=b"slow down"),
            SimpleNamespace(status_code=200, headers={}, content=b"ok"),
        ])
        get = Mock(side_effect=lambda *args, **kwargs: next(responses))
        parse = Mock(return_value="parsed")
        sleeps = []
        fetcher = BrowserFetcher(get, parse, sleep=sleeps.append, uniform=lambda a, b: 0.5)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(fetcher(START_URL), "parsed")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(sleeps, [5.0])
        self.assertIn("HTTP 429", stderr.getvalue())
        self.assertIn("5.0s", stderr.getvalue())
        self.assertIn("1/3", stderr.getvalue())
        parse.assert_called_once_with(b"ok", "html.parser")

    def test_browser_fetcher_exhausts_429_retries_with_backoff_and_skips_parse(self):
        get = Mock(return_value=SimpleNamespace(status_code=429, headers={}, content=b"limit"))
        parse = Mock()
        sleeps = []
        fetcher = BrowserFetcher(get, parse, sleep=sleeps.append, uniform=lambda a, b: 0.5, max_retries=2)
        with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
            fetcher(START_URL)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleeps, [2.5, 4.5])
        parse.assert_not_called()

    def test_browser_fetcher_does_not_retry_non_429_errors(self):
        for status in (302, 403, 500):
            with self.subTest(status=status):
                get = Mock(return_value=SimpleNamespace(status_code=status, headers={}, content=b"err"))
                parse = Mock()
                sleeps = []
                fetcher = BrowserFetcher(get, parse, sleep=sleeps.append)
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    fetcher(START_URL)
                self.assertEqual(get.call_count, 1)
                self.assertEqual(sleeps, [])
                parse.assert_not_called()

    def test_impersonated_browser_fetcher_sends_only_same_origin_referer(self):
        seen = []

        def fake_get(url, headers, timeout, allow_redirects):
            seen.append((url, dict(headers)))
            return SimpleNamespace(status_code=200, headers={}, content=b"ok")

        fetcher = BrowserFetcher(
            fake_get,
            lambda content, parser: "parsed",
            sleep=lambda _: None,
            base_headers={},
        )
        self.assertEqual(fetcher(START_URL), "parsed")
        self.assertEqual(fetcher(BASE_URL + "/products/a", referer=START_URL), "parsed")
        self.assertEqual(seen, [
            (START_URL, {}),
            (BASE_URL + "/products/a", {"Referer": START_URL}),
        ])

    def test_rotating_session_rotates_and_closes_after_max_requests(self):
        events = []
        created = []

        def factory():
            idx = len(created) + 1
            session = Mock()
            session.get.side_effect = lambda url, **kwargs: (idx, url)
            cm = MagicMock()
            cm.__enter__.side_effect = lambda: (events.append(f"enter-{idx}"), session)[1]
            cm.__exit__.side_effect = lambda *args: (events.append(f"exit-{idx}"), False)[1]
            created.append((cm, session))
            return cm, {}

        sleeps = []
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with RotatingSession(
                factory,
                max_requests=2,
                rotation_delay_range=(5.0, 5.0),
                sleep=sleeps.append,
                uniform=lambda low, high: low,
            ) as rotating:
                results = [rotating.get(f"https://example.org/{i}") for i in range(5)]

        self.assertEqual(results, [
            (1, "https://example.org/0"),
            (1, "https://example.org/1"),
            (2, "https://example.org/2"),
            (2, "https://example.org/3"),
            (3, "https://example.org/4"),
        ])
        self.assertEqual(events, ["enter-1", "exit-1", "enter-2", "exit-2", "enter-3", "exit-3"])
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertEqual(stderr.getvalue().count("Rotating session after 2 requests (pausing 5.0s)"), 2)

    def test_browser_fetcher_caches_song_pages_only_and_skips_sleep_on_hit(self):
        song_url = BASE_URL + "/products/a"

        def make_page(url):
            if url == START_URL:
                return listing(["/products/a"])
            return document("Example A", "First line\nSecond line")

        fetched = []

        def fake_get(url, headers, timeout, allow_redirects):
            fetched.append(url)
            return SimpleNamespace(status_code=200, headers={}, content=url.encode("utf-8"))

        with tempfile.TemporaryDirectory() as temp:
            cache_dir = Path(temp) / "cache"
            target = Path(temp) / "catalog.txt"
            sleeps_first = []
            first = BrowserFetcher(
                fake_get,
                lambda content, parser: make_page(content.decode("utf-8")),
                sleep=sleeps_first.append,
                uniform=lambda a, b: 1.0,
                cache_dir=cache_dir,
            )
            self.assertEqual(refresh_catalog(target, first, identity), 1)
            self.assertEqual(fetched, [START_URL, song_url])
            self.assertEqual(sleeps_first, [1.0])

            sleeps_second = []
            second = BrowserFetcher(
                fake_get,
                lambda content, parser: make_page(content.decode("utf-8")),
                sleep=sleeps_second.append,
                uniform=lambda a, b: 1.0,
                cache_dir=cache_dir,
            )
            self.assertEqual(refresh_catalog(target, second, identity), 1)
            # Listing page is fetched fresh on run 2; song page is served from cache with no sleep.
            self.assertEqual(fetched, [START_URL, song_url, START_URL])
            self.assertEqual(sleeps_second, [])

    def test_403_error_includes_diagnostic_headers_without_retrying(self):
        response = SimpleNamespace(
            status_code=403,
            headers={"Server": "cloudflare", "CF-Mitigated": "challenge", "X-Other": "ignored"},
            content=b"forbidden",
        )
        get = Mock(return_value=response)
        parse = Mock()
        fetcher = BrowserFetcher(get, parse, sleep=lambda _: None)
        with self.assertRaisesRegex(RuntimeError, r"HTTP 403.*server=cloudflare.*cf-mitigated=challenge") as caught:
            fetcher(START_URL)
        self.assertNotIn("X-Other", str(caught.exception))
        self.assertEqual(get.call_count, 1)
        parse.assert_not_called()
        self.assertIn("server=cloudflare", http_error_message(response, START_URL))

    def test_main_prefers_curl_cffi_impersonated_session_without_overriding_headers(self):
        session = Mock()
        session_cm = MagicMock()
        session_cm.__enter__.return_value = session
        session_cm.__exit__.return_value = False
        mock_session_cls = Mock(return_value=session_cm)
        curl_requests = SimpleNamespace(Session=mock_session_cls)
        dependencies = {
            "curl_cffi": SimpleNamespace(requests=curl_requests),
            "curl_cffi.requests": curl_requests,
            "bs4": SimpleNamespace(BeautifulSoup=Mock()),
            "unidecode": SimpleNamespace(unidecode=identity),
        }
        with patch.dict(sys.modules, dependencies), patch("getty_scraper.refresh_catalog", return_value=1) as refresh:
            self.assertEqual(main(["--output", "./preview.txt"]), 0)
        mock_session_cls.assert_called_once_with(impersonate=IMPERSONATE)
        fetcher = refresh.call_args.args[1]
        self.assertIsInstance(fetcher, BrowserFetcher)
        self.assertIsInstance(fetcher.request_get.__self__, RotatingSession)
        self.assertIsNone(fetcher.request_get.__self__._session)
        self.assertEqual(fetcher.base_headers, {})
        self.assertIsNone(fetcher.cache_dir)
        session_cm.__enter__.assert_called_once()
        session_cm.__exit__.assert_called_once()

    def test_default_and_explicit_default_path_publish_pair_but_alternate_is_book_only(self):
        session = Mock()
        session_cm = MagicMock()
        session_cm.__enter__.return_value = session
        session_cm.__exit__.return_value = False
        dependencies = {
            "curl_cffi": None,
            "curl_cffi.requests": None,
            "requests": SimpleNamespace(Session=Mock(return_value=session_cm)),
            "bs4": SimpleNamespace(BeautifulSoup=Mock()),
            "unidecode": SimpleNamespace(unidecode=identity),
        }
        with patch.dict(sys.modules, dependencies), patch("getty_scraper.refresh_catalog", return_value=1) as refresh:
            for args in ([], ["--output", str(Path("./books/G.txt").resolve())]):
                self.assertEqual(main(args), 0)
                self.assertEqual(refresh.call_args.kwargs["media_path"], Path("./media/g_links.txt"))
                fetcher = refresh.call_args.args[1]
                self.assertIsInstance(fetcher, BrowserFetcher)
                self.assertIsInstance(fetcher.request_get.__self__, RotatingSession)
                self.assertEqual(fetcher.base_headers, HEADERS)
            self.assertEqual(main(["--output", "./preview.txt"]), 0)
            self.assertIsNone(refresh.call_args.kwargs["media_path"])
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
