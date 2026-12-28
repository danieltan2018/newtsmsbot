import io
import os
from pathlib import Path
import re
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, CData, NavigableString
from unidecode import unidecode

base_url = "https://sovereigngracemusic.com/music/songs/"
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
}


song_links = {}
REQUEST_TIMEOUT = (10, 30)


def fetch_soup(url):
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"HTTP {response.status_code} at {url}")
    return BeautifulSoup(response.content, "html.parser")


def get_song_links(url):
    print(url)
    soup = fetch_soup(url)
    titles = soup.find_all("h3")
    found = False
    for title in titles:
        link = title.find("a", href=True)
        if link:
            link = link.attrs.get("href")
            if link.startswith(base_url):
                found = True
                song_links[link.replace(base_url, "")] = {}
    if not found:
        raise RuntimeError(f"No song links found at {url}")
    next_page = soup.find("a", class_="page-numbers next")
    if next_page:
        next_url = next_page.attrs.get("href")
        if not next_url:
            raise RuntimeError(f"Missing next-page link at {url}")
        next_url = urljoin(url, next_url)
        target = urlsplit(next_url)
        if target.scheme != "https" or target.netloc != urlsplit(base_url).netloc:
            raise RuntimeError(f"Unexpected listing link outside catalog site: {next_url}")
        return next_url
    return None


url = base_url
visited_pages = set()
while url:
    if url in visited_pages:
        raise RuntimeError(f"Repeated listing page: {url}")
    visited_pages.add(url)
    url = get_song_links(url)


def populate_song_content(song):
    print(song)
    soup = fetch_soup(base_url + song)
    song_links[song] = soup


with ThreadPoolExecutor(max_workers=10) as executor:
    futures = [executor.submit(populate_song_content, song) for song in song_links]
    # Worker exceptions must surface before either existing output is opened.
    for future in futures:
        future.result()


def book_records(text):
    """Read headers at the same paragraph boundaries as cacheloader."""
    records = []
    number = None
    has_body = False
    previous_blank = True
    for line in text.splitlines():
        if previous_blank and re.match(r"^\d+ ", line):
            if number is not None:
                records.append((number, has_body))
            number = line.split()[0]
            has_body = False
        elif number is not None and line.strip():
            has_body = True
        previous_blank = not line.strip()
    if number is not None:
        records.append((number, has_body))
    return records


def link_records(text):
    """Validate numbered link groups before the runtime loader reads them."""
    ids = []
    current = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            current = False
        elif not current:
            if not line.isnumeric():
                raise RuntimeError("Malformed SGM link group header")
            ids.append(line)
            current = True
        else:
            parts = line.split("|")
            if len(parts) != 2 or not all(part.strip() for part in parts):
                raise RuntimeError("Malformed SGM link row")
    if current:
        raise RuntimeError("Missing final blank separator in SGM link groups")
    return ids


def sync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def stage_bytes(path, contents, mode):
    with path.open("xb") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())


def publish_outputs(book_text, media_text, count):
    expected = [str(i) for i in range(1, count + 1)]
    if not expected:
        raise RuntimeError("No SGM records were extracted")
    records = book_records(book_text)
    if [number for number, _ in records] != expected or not all(
        has_body for _, has_body in records
    ):
        raise RuntimeError("Unexpected SGM record numbers or empty record body")
    if link_records(media_text) != expected:
        raise RuntimeError("SGM link IDs do not match the catalog")

    outputs = [
        (Path("./books/SGM.txt"), book_text, lambda text: len(book_records(text))),
        (Path("./media/sgm_links.txt"), media_text,
         lambda text: sum(line.strip().isnumeric() for line in text.splitlines())),
    ]
    previous = {}
    for destination, _, count_previous in outputs:
        pending = [path for path in destination.parent.glob(f".{destination.name}.*")
                   if path.is_dir()]
        if pending:
            raise RuntimeError(
                "Unresolved SGM staging directory; inspect and repair the output pair "
                "before removing recovery directories and retrying: "
                + ", ".join(str(path) for path in pending)
            )
        if destination.is_symlink():
            raise RuntimeError(f"Output must not be a symlink: {destination}")
        if destination.exists():
            original = destination.read_bytes()
            old_count = count_previous(original.decode("utf-8-sig"))
            if count < old_count:
                raise RuntimeError(
                    f"SGM refresh would shrink {destination} from {old_count} to {count} records"
                )
            previous[destination] = (original, stat.S_IMODE(destination.stat().st_mode))

    # Stage both files and byte-for-byte backups in same-filesystem directories.
    # cacheloader ignores directories, so leftovers cannot masquerade as books.
    # Compensate for ordinary replace/sync failures. This is not a transaction
    # spanning two files: a crash or concurrent reader can still see a mixed pair.
    # Run only one refresh with catalog generation stopped.
    staged = []
    replaced = []
    preserve = set()
    try:
        for destination, contents, _ in outputs:
            directory = Path(tempfile.mkdtemp(dir=destination.parent, prefix=f".{destination.name}."))
            staged.append((directory, destination))
            original, mode = previous.get(destination, (None, 0o600))
            if original is not None:
                stage_bytes(directory / "previous", original, mode)
            stage_bytes(directory / "candidate", contents.encode("utf-8"), mode)
            sync_directory(directory)
            sync_directory(destination.parent)
        for directory, destination in staged:
            os.replace(directory / "candidate", destination)
            replaced.append((directory, destination))
            sync_directory(directory)
            sync_directory(destination.parent)
    except BaseException as error:
        # Keep any still-needed backups if compensation itself fails.
        preserve.update(directory for directory, _ in replaced)
        failures = []
        for directory, destination in reversed(replaced):
            try:
                if destination in previous:
                    # Keep the fsynced backup intact until rollback is durable.
                    original, mode = previous[destination]
                    stage_bytes(directory / "restore", original, mode)
                    os.replace(directory / "restore", destination)
                else:
                    destination.unlink(missing_ok=True)
                sync_directory(directory)
                sync_directory(destination.parent)
            except OSError as rollback_error:
                failures.append(f"{destination}: {rollback_error} (recovery directory: {directory})")
            else:
                preserve.remove(directory)
        if failures:
            raise RuntimeError("SGM publication rollback failed; repair both outputs before use: "
                               + "; ".join(failures)) from error
        raise
    finally:
        for directory, destination in staged:
            if directory not in preserve:
                (directory / "candidate").unlink(missing_ok=True)
                (directory / "previous").unlink(missing_ok=True)
                (directory / "restore").unlink(missing_ok=True)
                directory.rmdir()


TITLE_BREAK_TAGS = (
    "br", "address", "article", "aside", "blockquote", "details", "dialog", "div",
    "dl", "dt", "dd", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li", "main",
    "menu", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody",
    "td", "th", "thead", "tfoot", "tr", "ul",
)


def stanza_text(paragraph):
    """Preserve explicit HTML line breaks without splitting inline markup."""
    if paragraph.find("br") is None:
        # Retain the existing representation for paragraphs without breaks.
        return paragraph.text

    lines = [[]]
    for node in paragraph.descendants:
        if node.name == "br":
            lines.append([])
        elif type(node) in (NavigableString, CData):
            # Match BeautifulSoup's default text-node types: comments,
            # scripts and styles are not visible paragraph text.
            lines[-1].append(str(node))

    # Ignore HTML source indentation immediately around an explicit break.
    # Repeated internal breaks still represent an explicit blank line.
    return "\n".join("".join(line).strip(" \t\r\n") for line in lines).strip("\n")


book = io.StringIO()
media = io.StringIO()

counter = 1

for song, soup in song_links.items():
    title_box = soup.find("h1")
    if title_box is None or not title_box.text.strip():
        raise RuntimeError(f"Missing or empty title for {song}")
    base_title = unidecode(title_box.text)
    title_lines = base_title.splitlines()
    if (
        title_box.find(TITLE_BREAK_TAGS) is not None
        or not title_lines or not title_lines[0].strip()
        or any(line.strip() for line in title_lines[1:])
    ):
        raise RuntimeError(f"Invalid title (expected one nonempty first line) for {song}")
    title = str(counter) + " " + base_title.upper()
    print(title)
    lyrics_box = soup.find("div", class_="elementor-widget-theme-post-content")
    if not lyrics_box:
        continue
    lyrics_stanzas = [stanza_text(stanza) for stanza in lyrics_box.find_all("p")]
    if not any(unidecode(stanza).strip() for stanza in lyrics_stanzas):
        raise RuntimeError(f"No nonblank lyric paragraphs for {song}")
    lyrics = title
    for stanza in lyrics_stanzas:
        lyrics += "\n\n" + stanza
    links = str(counter)
    resources_box = soup.find("div", class_="song_resources")
    if resources_box is None:
        raise RuntimeError(f"Missing resources box for {song}")
    resources = resources_box.find_all("a", href=True)
    for link in resources:
        if link.text and link.attrs.get("href"):
            links += "\n" + link.text + "|" + link.attrs.get("href")
    buy_box = soup.find("div", class_="song_listen-buy")
    if buy_box is None:
        raise RuntimeError(f"Missing listen/buy box for {song}")
    buys = buy_box.find_all("a", href=True)
    for link in buys:
        if link.text and link.attrs.get("href"):
            href = link.attrs.get("href")
            if "open.spotify.com" in href:
                links += "\n" + "Spotify|" + href
    video_box = soup.find("div", class_="glide__track")
    if video_box:
        videos = video_box.find_all("iframe")
        for link in videos:
            video_url = re.search(r"embed\/(.+)\?", link.attrs.get("src"))
            if not video_url:
                continue
            video_id = video_url.group(1)
            links += (
                "\n"
                + "YouTube: "
                + unidecode(link.attrs.get("title"))
                .replace("|", "")
                .lstrip(base_title)
                .strip("* []")
                + "|"
                + "https://www.youtube.com/watch?v="
                + video_id
            )
    book.write(unidecode(lyrics))
    book.write("\n\n")
    media.write(unidecode(links))
    media.write("\n\n")
    counter += 1

publish_outputs(book.getvalue(), media.getvalue(), counter - 1)
book.close()
media.close()
