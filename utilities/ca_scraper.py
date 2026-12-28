"""Refresh CityAlight's paired local catalogs without replacing them on failure."""

import re
import sys
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from scraper_common import TITLE_BREAK_TAGS, publish_outputs, stanza_text


BASE_URL = "https://cityalight.com"
START_URL = BASE_URL + "/resources/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
}
TIMEOUT = (10, 30)
MAX_REDIRECTS = 5
REDIRECT_CODES = {301, 302, 303, 307, 308}
LYRIC_HEADINGS = {"lyrics", "traditional lyrics", "simplified lyrics"}
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")


def catalog_route(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != urlsplit(BASE_URL).netloc:
        return None
    path = unquote(parsed.path)
    if path in {"/resources", "/resources/"}:
        return "resources"
    if (
        path.startswith("/song/") and path.removeprefix("/song/").strip("/")
        and not {".", ".."}.intersection(path.split("/"))
    ):
        return "song"
    return None


def fetch_document(url, request_get, parse_html):
    # Follow ordinary canonical redirects, never automatic cross-origin
    # redirects or retries on failures.
    route = catalog_route(url)
    if route is None:
        raise RuntimeError(f"Unexpected URL outside CA catalog routes: {url}")
    url = urldefrag(url).url
    visited = set()
    for hop in range(MAX_REDIRECTS + 1):
        if url in visited:
            raise RuntimeError(f"Redirect loop at {url}")
        visited.add(url)
        response = request_get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False)
        if 200 <= response.status_code < 300:
            return parse_html(response.content, "html.parser")
        if response.status_code not in REDIRECT_CODES:
            raise RuntimeError(f"HTTP {response.status_code} at {url}")
        location = (getattr(response, "headers", {}).get("Location") or "").strip()
        if not location:
            raise RuntimeError(f"HTTP {response.status_code} at {url}: missing redirect Location")
        if hop == MAX_REDIRECTS:
            raise RuntimeError(f"Too many redirects at {url}")
        target = urldefrag(urljoin(url, location)).url
        if catalog_route(target) != route:
            raise RuntimeError(f"Unexpected redirect outside CA catalog route at {url}: {target}")
        url = target


def collect_song_links(soup):
    # Preserve the site's existing album traversal/order and deduplication.
    songs = []
    seen = set()
    for album in reversed(soup.select("div.album")):
        for link in album.find_all("a", href=True):
            href = link["href"]
            url = urljoin(BASE_URL, href)
            parsed = urlsplit(url)
            if not parsed.path.startswith("/song/"):
                continue
            if parsed.scheme != "https" or parsed.netloc != urlsplit(BASE_URL).netloc:
                raise RuntimeError(f"Unexpected song link outside catalog site: {url}")
            if url not in seen:
                seen.add(url)
                songs.append(url)
    if not songs:
        raise RuntimeError(f"No song links found at {START_URL}")
    return songs


def heading_label(module):
    return " ".join(module.get_text().split()).rstrip(":").casefold()


def render_mixed_body(inner):
    """Render the older mixed text/block layout without discarding text."""
    # Use the parser's normal visible text nodes, not arbitrary tag.text
    # calls (which duplicate nested blocks and split inline phrases).
    visible = {id(node) for node in inner.strings}
    buffer = []
    parts = []
    pending = 0

    def boundary(lines=0, explicit=False):
        nonlocal pending
        text = "".join(buffer).strip(" \t\r\n")
        buffer.clear()
        if text:
            if parts:
                parts.append("\n" * pending)
            parts.append(text)
            pending = lines
        elif explicit:
            pending += lines
        else:
            # Adjacent start/end boundaries from nested blocks are one
            # separator, not successive empty stanzas.
            pending = max(pending, lines)

    def visit(node):
        if id(node) in visible:
            buffer.append(str(node))
        elif node.name == "br":
            boundary(1, explicit=True)
        elif node.name is not None:
            block = node.name in TITLE_BREAK_TAGS
            if block:
                boundary(2)
            for child in node.children:
                visit(child)
            if block:
                boundary(2)

    for child in inner.children:
        visit(child)
    boundary()
    return "".join(parts)


def select_lyrics(soup, url):
    headings = {}
    for module in soup.select(".et_pb_text"):
        label = heading_label(module)
        if label not in LYRIC_HEADINGS:
            continue
        if label in headings:
            raise RuntimeError(f"Ambiguous {label} heading at {url}")
        headings[label] = module
    if not headings or ("lyrics" in headings and len(headings) > 1):
        raise RuntimeError(f"Missing or ambiguous semantic lyrics heading at {url}")

    # A dual-language page offers alternate scripts, not additional stanzas.
    label = next(label for label in ("simplified lyrics", "traditional lyrics", "lyrics")
                 if label in headings)
    heading = headings[label]
    body = heading.find_next_sibling()
    if (
        "et_pb_column" not in heading.parent.get("class", [])
        or body is None
        or "et_pb_text" not in body.get("class", [])
        or heading_label(body) in LYRIC_HEADINGS
    ):
        raise RuntimeError(f"Missing adjacent {label} body in the same column at {url}")
    inner = body.select_one(".et_pb_text_inner")
    if inner is None:
        raise RuntimeError(f"Missing {label} text container at {url}")
    paragraphs = inner.find_all("p")
    paragraph_nodes = {id(node) for paragraph in paragraphs for node in paragraph.descendants}
    mixed = (
        not paragraphs
        or any(paragraph.find("p") is not None for paragraph in paragraphs)
        or any(node.strip() and id(node) not in paragraph_nodes for node in inner.strings)
    )
    if mixed:
        print(f"WARNING: Rendering mixed {label} text and blocks at {url}", file=sys.stderr)
        lyrics = render_mixed_body(inner)
    else:
        stanzas = [stanza_text(paragraph).strip() for paragraph in paragraphs]
        lyrics = "\n\n".join(stanza for stanza in stanzas if stanza)
    if sum(bool(line.strip()) for line in lyrics.splitlines()) < 2:
        raise RuntimeError(f"Missing or insufficient lyric lines in {label} body at {url}")
    return lyrics, label


def extract_title(soup, url):
    box = soup.select_one("div.album-title")
    if box is None:
        raise RuntimeError(f"Missing title at {url}")
    inner = box.select_one(".et_pb_text_inner") or box
    title = inner.get_text().strip()
    if (
        not title or inner.find(TITLE_BREAK_TAGS) is not None
        or len([line for line in title.splitlines() if line.strip()]) != 1
    ):
        raise RuntimeError(f"Invalid title at {url}")
    return re.sub(r"\s+\)", ")", title)


def build_catalog(fetch_page, transliterate):
    songs = collect_song_links(fetch_page(START_URL))
    books = []
    links = []
    for url in songs:
        soup = fetch_page(url)
        raw_title = extract_title(soup, url)
        lyrics, label = select_lyrics(soup, url)
        # The site title may omit a language marker. Real CJK text and
        # explicit source labels are stronger signals than a title substring.
        preserve_unicode = bool(
            CJK.search(raw_title) or CJK.search(lyrics)
            or label in {"simplified lyrics", "traditional lyrics"}
            or re.search(r"\bmandarin\b", raw_title, re.IGNORECASE)
            or re.search(r"\bmandarin\b", urlsplit(url).path, re.IGNORECASE)
        )
        title = raw_title if preserve_unicode else transliterate(raw_title)
        title = re.sub(r"\s+\)", ")", title).strip().upper()
        lyrics = lyrics.replace("Æ", "'").replace("æ", "'")
        if not preserve_unicode:
            lyrics = transliterate(lyrics)
        if not title or not lyrics.strip():
            raise RuntimeError(f"Empty title or lyrics after rendering at {url}")

        number = str(len(books) + 1)
        print(title)
        books.append(f"{number} {title}\n\n{lyrics}\n\n")

        album = soup.find("div", class_="album")
        if album is None:
            raise RuntimeError(f"Missing resources box at {url}")
        rows = [number]
        for link in album.find_all("a", href=True):
            if link.text and link["href"] != "#":
                rows.append(transliterate(link.text) + "|" + link["href"])
        links.append("\n".join(rows) + "\n\n")
    return "".join(books), "".join(links), len(books)


def refresh_catalog(fetch_page, transliterate, book_path="./books/CA.txt",
                    media_path="./media/ca_links.txt"):
    book, media, count = build_catalog(fetch_page, transliterate)
    publish_outputs(book_path, media_path, book, media, count, "CA")
    return count


def main():
    import requests
    from bs4 import BeautifulSoup
    from unidecode import unidecode

    try:
        count = refresh_catalog(
            lambda url: fetch_document(url, requests.get, BeautifulSoup),
            unidecode,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        # A rollback failure requires the recovery instructions in the error.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {count} CA records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
