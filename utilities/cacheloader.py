import json
import os
import re
from urllib.parse import urlsplit

from unidecode import unidecode
from title_lookup import build_title_lookup
from scraper_common import OFFICIAL_PAGE_LABEL

global songs
songs = {}
global titles
titles = {}
number = re.compile(r"^\d+ ")
for filename in sorted(x.name for x in os.scandir("./books") if x.is_file()):
    filepath = "./books/" + filename
    with open(filepath, "r", encoding="UTF8") as book:
        filename = filename.split(".")
        bookname = filename[0]
        print("Loading", bookname)
        song_number = None
        song_lyrics = ""
        previous_blank = True  # file start counts as a blank line
        for line in book:
            is_blank = not line.strip()
            # A header is "N TITLE" at the start of a paragraph. Requiring the
            # preceding line to be blank stops lyric lines that happen to start
            # with a number (e.g. "9 and 10 it's time to end" in CM 1) from
            # being parsed as a new song.
            if previous_blank and number.search(line):
                if song_number != None:
                    song_lyrics = song_lyrics.strip()
                    songs[song_number] = song_lyrics
                    song_lyrics = ""
                song_lyrics += bookname + " " + line
                line = line.split()
                song_number = bookname + " " + str(line.pop(0))
                if song_number in songs:
                    raise SystemExit(f"Duplicate song number {song_number} in {filepath}")
                song_title = " ".join(line)
                titles[song_number] = song_title
            else:
                song_lyrics += line
            previous_blank = is_blank
        song_lyrics = song_lyrics.strip()
        songs[song_number] = song_lyrics

# Validate the complete source-to-book mapping before writing any cache.
song_pages = {}
for book, filename, host in (
    ("CA", "ca_links.txt", "cityalight.com"),
    ("SGM", "sgm_links.txt", "sovereigngracemusic.com"),
    ("G", "g_links.txt", "gettymusic.store"),
):
    path = "./media/" + filename
    expected = {song for song in songs if song.startswith(book + " ")}
    if not os.path.exists(path):
        if expected:
            raise SystemExit(f"Missing official song pages in {path}")
        continue
    with open(path, "r", encoding="UTF8") as source:
        contents = source.read().strip()
    found = {}
    for group in re.split(r"\n[ \t]*\n", contents) if contents else []:
        rows = group.splitlines()
        if len(rows) != 2 or not rows[0].isnumeric() or rows[1].count("|") != 1:
            raise SystemExit(f"Malformed official song page group in {path}")
        song_number = book + " " + rows[0]
        label, url = rows[1].split("|")
        parts = urlsplit(url)
        if (label != OFFICIAL_PAGE_LABEL or song_number in found
                or song_number not in expected or parts.scheme != "https" or parts.netloc != host):
            raise SystemExit(f"Invalid official song page for {song_number} in {path}")
        found[song_number] = url
    if found.keys() != expected:
        raise SystemExit(f"Official song page IDs do not match the {book} catalog in {path}")
    song_pages.update(found)

f = open("./lambda/cache.py", "w", encoding="UTF-8")
f.write("TITLES = " + json.dumps(titles, ensure_ascii=False) + "\n")
f.write("SONGS = " + json.dumps(songs, ensure_ascii=False) + "\n")

global chords
chords = {}
number = re.compile(r"^\d+(\s|$)")
with open("./media/tsms_chords.txt", "r", encoding="UTF8") as tsms_chords_file:
    print("Loading Chords")
    song_number = None
    song_lyrics = ""
    for line in tsms_chords_file:
        if number.search(line):
            if song_number != None:
                song_lyrics = song_lyrics.strip()
                chords[song_number] = song_lyrics
                song_lyrics = ""
            song_lyrics += "TSMS " + line
            line = line.split()
            song_number = "TSMS " + str(line.pop(0))
        else:
            song_lyrics += line
    song_lyrics = song_lyrics.strip()
    chords[song_number] = song_lyrics

with open("./media/cm_chords.txt", "r", encoding="UTF8") as cm_chords_file:
    print("Loading CM Chords")
    song_number = None
    song_lyrics = ""
    for line in cm_chords_file:
        if number.search(line):
            if song_number != None:
                song_lyrics = song_lyrics.strip()
                chords[song_number] = song_lyrics
                song_lyrics = ""
            song_lyrics += "CM " + line
            line = line.split()
            song_number = "CM " + str(line.pop(0))
        else:
            song_lyrics += line
    song_lyrics = song_lyrics.strip()
    chords[song_number] = song_lyrics

f.write("CHORDS = " + json.dumps(chords, ensure_ascii=False) + "\n")

global scores
scores = {}
with open("./media/scores.txt", "r", encoding="UTF8") as scores_file:
    print("Loading Scores")
    for line in scores_file:
        line = line.strip()
        line = line.split("@")
        reference = line[1]
        line = line[0]
        line = line.split("_")
        number = line[0]
        scores.setdefault(number, []).append(reference)

f.write("SCORES = " + json.dumps(scores, ensure_ascii=False) + "\n")

global mp3
mp3 = {}
with open("./media/mp3.txt", "r", encoding="UTF8") as mp3_file:
    print("Loading MP3")
    for line in mp3_file:
        line = line.strip()
        line = line.split("@")
        reference = line[1]
        line = line[0]
        line = line.split("_")
        number = line[0]
        mp3.setdefault(number, []).append(reference)

f.write("MP3 = " + json.dumps(mp3, ensure_ascii=False) + "\n")

global piano
piano = {}
with open("./media/wilds_piano.txt", "r", encoding="UTF8") as piano_file:
    print("Loading Piano")
    for line in piano_file:
        line = line.strip()
        line = line.split("@")
        reference = line[1]
        number = line[0]
        piano[number] = reference

f.write("PIANO = " + json.dumps(piano, ensure_ascii=False) + "\n")

global videos
videos = {}
with open('./media/videos.txt', 'r', encoding='UTF8') as videos_file:
    print("Loading Videos")
    for line in videos_file:
        line = line.strip()
        line = line.split('@')
        reference = line[1]
        number = line[0].upper().strip('0123456789-')
        videos.setdefault(number, []).append(reference)

f.write("VIDEOS = " + json.dumps(videos, ensure_ascii=False) + "\n")

f.write("SONG_PAGES = " + json.dumps(song_pages, ensure_ascii=False) + "\n")

d = open("./lambda/lookup.py", "w", encoding="UTF-8")
alpha = re.compile("[^a-zA-Z ]")
songs_decoded = {}
titles_decoded, community_song_keys = build_title_lookup(titles)
for song_number, song_lyrics in songs.items():
    lyrics = unidecode(song_lyrics).replace("\n", " ").strip().upper()
    lyrics = alpha.sub("", lyrics)
    songs_decoded[song_number] = lyrics

d.write("TITLES_LOOKUP = " + json.dumps(titles_decoded, ensure_ascii=False) + "\n")
d.write("COMMUNITY_SONG_KEYS = " + json.dumps(community_song_keys, ensure_ascii=False) + "\n")
d.write("SONGS_LOOKUP = " + json.dumps(songs_decoded, ensure_ascii=False) + "\n")

f.close()
d.close()
