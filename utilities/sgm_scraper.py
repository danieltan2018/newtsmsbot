import io
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from unidecode import unidecode
from scraper_common import TITLE_BREAK_TAGS, official_page_record, publish_outputs, stanza_text

base_url = "https://sovereigngracemusic.com/music/songs/"
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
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
    book.write(unidecode(lyrics))
    book.write("\n\n")
    media.write(official_page_record(counter, base_url + song))
    counter += 1

publish_outputs("./books/SGM.txt", "./media/sgm_links.txt",
                book.getvalue(), media.getvalue(), counter - 1, "SGM")
book.close()
media.close()
