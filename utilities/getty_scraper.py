"""Refresh a local Getty catalog, preserving the previous file on failure."""

import argparse
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urljoin, urlsplit


BASE_URL = "https://gettymusic.store"
START_URL = BASE_URL + "/collections/all-songs?page=1&sort_by=created-ascending"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
}
TIMEOUT = (10, 30)


def fetch_document(url, request_get, parse_html):
    response = request_get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"HTTP {response.status_code} at {url}")
    return parse_html(response.content, "html.parser")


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
        soup = fetch_page(url)
        links = []
        for index, title in enumerate(soup.find_all("div", {"class": "songs-product-box"}), start=1):
            link = title.find("a", href=True)
            href = link.attrs.get("href") if link else None
            if not href or not href.strip():
                raise RuntimeError(f"Missing song link in product card {index} at {url}")
            links.append(own_url(url, href))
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


def build_records(fetch_page, transliterate):
    song_links = collect_song_links(fetch_page)
    seen_bodies = set()
    records = []
    for url in song_links:
        soup = fetch_page(url)
        title_box = soup.find("h1", {"class": "product-title"})
        if title_box is None:
            raise RuntimeError(f"Missing title at {url}")
        title = transliterate(title_box.text).upper().strip()
        title = (
            title.split(" - FEAT")[0]
            .split(" (FEAT")[0]
            .split(" FEAT.")[0]
            .split(", FEAT")[0]
            .split(" FEATURING")[0]
        )
        if not title.strip():
            raise RuntimeError(f"Empty title at {url}")
        print(title)
        outer = soup.find("div", {"class": "song-lyrics"})
        lyrics_box = (
            outer.find("div", {"class": "content-container"})
            if outer is not None
            else None
        )
        if lyrics_box is None:
            raise RuntimeError(f"Missing content container at {url}")

        # Keep the original extraction and spacing rules intact. Changing
        # source markup interpretation is a separate, data-sensitive task.
        for p in lyrics_box.find_all(["p"]):
            p.append("\n\n")
        for br in lyrics_box.select("br"):
            br.replace_with("\n")
        lyrics = transliterate(lyrics_box.text).strip()
        if "\n" not in lyrics:
            print(f"===== Skipping empty lyrics for {title} =====")
            continue
        if lyrics in seen_bodies:
            print(f"===== Skipping duplicate for {title} =====")
            continue
        seen_bodies.add(lyrics)
        records.append(f"{len(records) + 1} {title}\n\n{lyrics}\n\n")
    return records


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


def refresh_catalog(destination, fetch_page, transliterate):
    records = build_records(fetch_page, transliterate)
    publish_catalog(destination, records)
    return len(records)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("./books/G.txt"),
        help="Write to a different local path for review (default: ./books/G.txt)",
    )
    args = parser.parse_args(argv)
    # These are existing scraper dependencies. Import only when running
    # the actual command, so offline guards can be tested without them.
    import requests
    from bs4 import BeautifulSoup
    from unidecode import unidecode

    try:
        count = refresh_catalog(
            args.output,
            lambda url: fetch_document(url, requests.get, BeautifulSoup),
            unidecode,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"ERROR: {exc}. Existing output was not replaced.\n")
    print(f"Wrote {count} records to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
