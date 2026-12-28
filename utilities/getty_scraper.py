"""Refresh Getty lyrics and Official Song Pages with guarded publication."""

import argparse
from datetime import timezone
from email.utils import parsedate_to_datetime
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from urllib.parse import urljoin, urlsplit

from scraper_common import official_page_record, publish_outputs


BASE_URL = "https://gettymusic.store"
START_URL = BASE_URL + "/collections/all-songs?page=1&sort_by=created-ascending"
TIMEOUT = (10, 30)
REQUEST_DELAY_SECONDS = 5
MAX_429_RETRIES = 2
MAX_RETRY_AFTER = 60
BACKOFF_BASE_SECONDS = 30
DIAGNOSTIC_HEADERS = ("server", "cf-mitigated", "retry-after")


def http_error_message(response, url):
    message = f"HTTP {response.status_code} at {url}"
    if response.status_code in (403, 429):
        headers = getattr(response, "headers", None) or {}
        details = [
            f"{key.lower()}={value}"
            for key, value in headers.items()
            if key.lower() in DIAGNOSTIC_HEADERS and value
        ]
        if details:
            message += f" ({', '.join(details)})"
    return message


def retry_after_delay(response, attempt, now):
    headers = getattr(response, "headers", None) or {}
    raw = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
            # Never shorten the server's requested wait, including very large values.
            try:
                return float(text)
            except ValueError:
                return MAX_RETRY_AFTER + 1
        try:
            date = parsedate_to_datetime(text)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, date.timestamp() - now())
        except (TypeError, ValueError, OverflowError, AttributeError, OSError):
            pass
    return BACKOFF_BASE_SECONDS * (2 ** attempt)


class PacedFetcher:
    """One ordinary HTTP session; respect site throttling and stop on blocks."""

    def __init__(self, request_get, parse_html, *, sleep=None, now=None):
        self.request_get = request_get
        self.parse_html = parse_html
        self.sleep = time.sleep if sleep is None else sleep
        self.now = time.time if now is None else now
        self._has_fetched = False

    def __call__(self, url):
        if self._has_fetched:
            self.sleep(REQUEST_DELAY_SECONDS)
        self._has_fetched = True

        for attempt in range(MAX_429_RETRIES + 1):
            response = self.request_get(url, timeout=TIMEOUT, allow_redirects=False)
            if 200 <= response.status_code < 300:
                return self.parse_html(response.content, "html.parser")
            if response.status_code != 429 or attempt == MAX_429_RETRIES:
                raise RuntimeError(http_error_message(response, url))
            delay = max(REQUEST_DELAY_SECONDS, retry_after_delay(response, attempt, self.now))
            if delay > MAX_RETRY_AFTER:
                raise RuntimeError(
                    f"{http_error_message(response, url)}; Retry-After exceeds "
                    f"{MAX_RETRY_AFTER}s refresh patience, stopping"
                )
            print(
                f"HTTP 429 at {url}; retrying in {delay:.1f}s ({attempt + 1}/{MAX_429_RETRIES})",
                file=sys.stderr, flush=True,
            )
            self.sleep(delay)


def own_url(page, link):
    url = urljoin(page, link)
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc != urlsplit(BASE_URL).netloc:
        raise RuntimeError(f"Unexpected link outside catalog site: {url}")
    return url


def collect_song_links(fetch_page):
    url = START_URL
    visited = set()
    song_links = []
    while url:
        if url in visited:
            raise RuntimeError(f"Repeated listing page: {url}")
        visited.add(url)
        print(f"Listing: {url}", flush=True)
        soup = fetch_page(url)
        links = []
        for index, title in enumerate(soup.find_all("div", {"class": "songs-product-box"}), start=1):
            link = title.find("a", href=True)
            href = link.attrs.get("href") if link else None
            if not href or not href.strip():
                raise RuntimeError(f"Missing song link in product card {index} at {url}")
            song_url = own_url(url, href)
            links.append(song_url)
        if not links:
            raise RuntimeError(f"No song links found at {url}")
        song_links.extend(links)
        next_page = soup.find("a", class_="next page-numbers", href=True)
        if next_page:
            link = next_page.attrs.get("href")
            if not link:
                raise RuntimeError(f"Missing next-page link at {url}")
            url = own_url(url, link)
        else:
            url = None
    return song_links


SECTION_LABEL = re.compile(
    r"(?:verse|chorus|pre[- ]?chorus|bridge|tag|refrain|intro|outro|ending)"
    r"(?:\s+\d+)?[:.]?", re.IGNORECASE,
)


def normalized_text(text):
    return " ".join(text.split()).casefold()


def leading_bold_heading(lyrics_box, paragraphs):
    if not paragraphs:
        return None
    first = paragraphs[0]
    strong = first.find("strong", recursive=False)
    first_text = next((node for node in lyrics_box.strings if node.strip()), None)
    if (
        strong is not None
        and len(first.find_all(recursive=False)) == 1
        and first.find("br") is None
        and first_text is not None
        and any(parent is first for parent in first_text.parents)
        and normalized_text(strong.get_text()) == normalized_text(first.get_text())
        and any(
            SECTION_LABEL.fullmatch(line.strip())
            for paragraph in paragraphs[1:]
            for line in paragraph.get_text(separator="\n").splitlines()
        )
    ):
        return first
    return None


def render_lyrics(lyrics_box, original_title, transliterate):
    paragraphs = lyrics_box.find_all("p")
    first = leading_bold_heading(lyrics_box, paragraphs)
    if first is not None and normalized_text(first.get_text()) == normalized_text(original_title):
        first.decompose()
        paragraphs = lyrics_box.find_all("p")

    # Some rich-text pages encode one line per paragraph and explicit empty
    # paragraphs between labelled sections. Only apply line mode to that
    # observed layout; ordinary paragraphs remain stanza boundaries.
    lines = [paragraph.get_text().strip() for paragraph in paragraphs]
    line_mode = (
        paragraphs
        and all(paragraph.parent is paragraphs[0].parent for paragraph in paragraphs)
        and not lyrics_box.select("br")
        and all(len(line.splitlines()) <= 1 for line in lines)
        and "" in "\n".join(lines).strip().split("\n")
        and any(SECTION_LABEL.fullmatch(line) for line in lines)
    )
    if line_mode:
        # Preserve any content outside the paragraph list instead of silently
        # dropping it. The observed line-per-paragraph layout has none.
        paragraph_nodes = set(id(node) for paragraph in paragraphs for node in paragraph.descendants)
        if any(node.strip() and id(node) not in paragraph_nodes
               for node in lyrics_box.strings):
            line_mode = False

    if line_mode:
        lyrics = "\n".join(lines)
    else:
        # Original paragraph and explicit line-break semantics.
        for paragraph in paragraphs:
            paragraph.append("\n\n")
        for br in lyrics_box.select("br"):
            br.replace_with("\n")
        lyrics = lyrics_box.text

    lyrics = transliterate(lyrics).strip()
    # Limit excess blank lines without removing the stanza separator.
    return re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", lyrics)


# Only unambiguous, anchored attribution lines at the record boundary
# are excluded from the displayed catalog body. Interior or unlabelled
# text is left intact.
CREDIT_LINE = re.compile(
    r"(?:words\s+(?:and|&)\s+music(?:\s+by\s+|\s*:\s*)\S.*"
    r"|arranged\s+by\s+\S.*"
    r"|(?:pd\s+)?words\s+by\s*:\s*\S.*?,\s*(?:pd\s+)?music\s+by\s*:\s*\S.*"
    r"|(?:\(c\)|©)\s*\d{4}\b.*"
    r"|(?:words|music)\s*:\s+.*(?:\(c\)|©)\s*\d{4}\b.*)",
    re.IGNORECASE,
)


def strip_boundary_credits(lyrics):
    lines = lyrics.split("\n")
    start, end = 0, len(lines)
    while start < end and (
        not lines[start].strip() or CREDIT_LINE.fullmatch(lines[start].strip())
    ):
        start += 1
    while end > start and (
        not lines[end - 1].strip() or CREDIT_LINE.fullmatch(lines[end - 1].strip())
    ):
        end -= 1
    return "\n".join(lines[start:end])


def build_records(fetch_page, transliterate):
    song_links = collect_song_links(fetch_page)
    seen_bodies = set()
    records = []
    links = []
    for url in song_links:
        soup = fetch_page(url)
        title_box = soup.find("h1", {"class": "product-title"})
        if title_box is None:
            raise RuntimeError(f"Missing title at {url}")
        original_title = title_box.text
        title = transliterate(original_title).upper().strip()
        title = (
            title.split(" - FEAT")[0]
            .split(" (FEAT")[0]
            .split(" FEAT.")[0]
            .split(", FEAT")[0]
            .split(" FEATURING")[0]
        )
        if not title.strip():
            raise RuntimeError(f"Empty title at {url}")
        print(title, flush=True)
        outer = soup.find("div", {"class": "song-lyrics"})
        lyrics_box = (
            outer.find("div", {"class": "content-container"})
            if outer is not None
            else None
        )
        if lyrics_box is None:
            raise RuntimeError(f"Missing content container at {url}")

        # A Piano Sketches product can repeat its base title as a standalone
        # heading. Recognize only this explicit suffix and preserve the old
        # deduplication key before removing it from displayed lyrics.
        leading = leading_bold_heading(lyrics_box, lyrics_box.find_all("p"))
        variant_heading = (
            transliterate(leading.get_text()).strip()
            if leading is not None and normalized_text(original_title)
            == normalized_text(leading.get_text()) + " piano sketches"
            else None
        )
        lyrics = render_lyrics(lyrics_box, original_title, transliterate)
        if "\n" not in lyrics:
            print(f"===== Skipping empty lyrics for {title} =====")
            continue
        if lyrics in seen_bodies:
            print(f"===== Skipping duplicate for {title} =====")
            continue
        seen_bodies.add(lyrics)
        # Keep the original deduplication key so display-only cleanup cannot
        # collapse distinct records that differed only in attribution.
        if variant_heading and normalized_text(lyrics.partition("\n")[0]) == normalized_text(variant_heading):
            lyrics = lyrics.partition("\n")[2]
        lyrics = strip_boundary_credits(lyrics)
        if not lyrics.strip():
            raise RuntimeError(f"No lyrics remain after removing boundary credits at {url}")
        number = len(records) + 1
        records.append(f"{number} {title}\n\n{lyrics}\n\n")
        links.append(official_page_record(number, url))
    return records, links


def existing_record_count(text):
    # Use the same paragraph-boundary rule as the deployed catalog loader.
    previous_blank = True
    count = 0
    for line in text.splitlines():
        if previous_blank and re.match(r"^\d+ ", line):
            count += 1
        previous_blank = not line.strip()
    return count


def publish_catalog(destination, records):
    if not records:
        raise RuntimeError("No records were extracted")
    if destination.is_symlink():
        raise RuntimeError("Output must be a regular file, not a symlink")
    existing_mode = None
    if destination.exists():
        previous = destination.read_text(encoding="utf-8-sig")
        previous_count = existing_record_count(previous)
        if len(records) < previous_count:
            raise RuntimeError(
                f"Catalog would shrink from {previous_count} to {len(records)} records; "
                "use --output with a different path to inspect before replacing"
            )
        existing_mode = stat.S_IMODE(destination.stat().st_mode)

    # Create in the same directory so os.replace is an atomic rename on
    # this filesystem. A failed write or rename leaves the prior file intact.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n",
            dir=destination.parent, prefix=f".{destination.name}.",
            suffix=".tmp", delete=False
        ) as handle:
            temporary = Path(handle.name)
            if existing_mode is not None:
                os.chmod(temporary, existing_mode)
            handle.writelines(records)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refresh_catalog(destination, fetch_page, transliterate, media_path=None):
    records, links = build_records(fetch_page, transliterate)
    if media_path is None:
        publish_catalog(destination, records)
    else:
        publish_outputs(destination, media_path, "".join(records), "".join(links), len(records), "G")
    return len(records)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("./books/G.txt"),
        help="Write a book-only preview to a different local path (default refresh also writes media/g_links.txt)",
    )
    args = parser.parse_args(argv)
    # These are existing scraper dependencies. Import only when running
    # the actual command, so offline guards can be tested without them.
    import requests
    from bs4 import BeautifulSoup
    from unidecode import unidecode

    try:
        with requests.Session() as session:
            fetcher = PacedFetcher(session.get, BeautifulSoup)
            count = refresh_catalog(
                args.output,
                fetcher,
                unidecode,
                media_path=Path("./media/g_links.txt") if args.output.resolve() == Path("./books/G.txt").resolve() else None,
            )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")
    print(f"Wrote {count} records to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
