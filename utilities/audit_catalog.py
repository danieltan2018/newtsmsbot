"""Audit local numbered song catalogs without contacting source websites.

The report contains identifiers and counts, not song text. Heuristics are
warnings, not proof of incorrect lyrics; compare source snapshots manually
before changing data. This tool never writes to a catalog.

Intended for sequentially numbered scraper outputs (CA, SGM, G). Usage:
    python utilities/audit_catalog.py books/G.txt --previous previous/G.txt
Exit 0 for warnings alone by default; use --strict to require manual review
of any warning or material change. Other hymnbooks can use non-contiguous IDs.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import unicodedata


HEADER = re.compile(r"^(\d+) (.*)$")


@dataclass(frozen=True)
class Song:
    number: int
    title: str
    body: str


def parse_catalog(text: str) -> tuple[list[Song], list[str]]:
    songs = []
    errors = []
    current = None
    body = []
    previous_blank = True
    for line_number, line in enumerate(text.splitlines(), start=1):
        match = HEADER.fullmatch(line)
        if previous_blank and match:
            if current is not None:
                songs.append(Song(*current, "\n".join(body)))
            spelling = match[1]
            try:
                number = int(spelling)
            except ValueError:
                number = 0
                errors.append(f"Invalid record number at line {line_number}")
            if spelling != str(number):
                errors.append(f"Noncanonical record number at line {line_number}")
            current = number, match[2]
            body = []
        elif current is None:
            if line.strip():
                errors.append(f"Text before first header at line {line_number}")
        else:
            body.append(line)
        previous_blank = not line.strip()
    if current is not None:
        songs.append(Song(*current, "\n".join(body)))
    if not songs:
        errors.append("No numbered records")
    for expected, song in enumerate(songs, start=1):
        if song.number != expected:
            errors.append(f"Non-sequential number {song.number}; expected {expected}")
        if not song.title.strip():
            errors.append(f"Empty title for record {song.number}")
        if not song.body.strip():
            errors.append(f"Empty body for record {song.number}")
    return songs, errors


def normalized(text: str) -> str:
    # Ignore formatting and punctuation only for diagnostics, not identity.
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def groups(songs, key):
    result = defaultdict(list)
    for song in songs:
        result[key(song)].append(song)
    return result


def duplicate_groups(songs, key):
    return [
        [song.number for song in group]
        for value, group in groups(songs, key).items()
        if value and len(group) > 1
    ]


def one_line_stanzas(body):
    paragraphs = re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", body.strip())
    lines = [part.splitlines() for part in paragraphs if part.strip()]
    return (
        len(lines) >= 5
        and sum(len(stanza) == 1 for stanza in lines) / len(lines) >= 0.8
    )


def audit(text: str) -> tuple[list[Song], dict]:
    songs, errors = parse_catalog(text)
    warnings = {
        "very_short_body": [
            song.number
            for song in songs
            if 0 < len(normalized(song.body).split()) < 10
            and len("".join(song.body.split())) < 80
        ],
        "excess_blank_lines": [
            song.number
            for song in songs
            if re.search(r"\n(?:[ \t]*\n){3,}", song.body.strip())
        ],
        "mostly_one_line_stanzas": [
            song.number for song in songs if one_line_stanzas(song.body)
        ],
        "irregular_title_spacing": [
            song.number for song in songs
            if song.title != song.title.strip()
            or re.search(r" {2,}|[ \t]+[)]|[(][ \t]+", song.title)
        ],
        "duplicate_title_groups": duplicate_groups(
            songs, lambda song: normalized(song.title)
        ),
        "duplicate_body_groups": duplicate_groups(
            songs, lambda song: normalized(song.body)
        ),
    }
    return songs, {
        "records": len(songs),
        "errors": errors,
        "warnings": {key: values for key, values in warnings.items() if values},
    }


def compare(previous: list[Song], current: list[Song]) -> dict:
    """Compare by normalized title, matching repeated titles one-to-one.

    Exact content matches take precedence over normalized or fuzzy matches.
    A content similarity score is a cue for review, not a correction.
    Renamed titles appear as a missing/added record pair.
    """
    old_groups = groups(previous, lambda song: normalized(song.title))
    new_groups = groups(current, lambda song: normalized(song.title))
    matched = []
    missing = []
    added = []
    for key in dict.fromkeys([*old_groups, *new_groups]):
        old = old_groups[key]
        new = new_groups[key]
        candidates = []
        for i, former in enumerate(old):
            old_body = normalized(former.body)
            for j, latest in enumerate(new):
                new_body = normalized(latest.body)
                raw_equal = former.body == latest.body
                equal = old_body == new_body
                similarity = (
                    1.0
                    if equal
                    else SequenceMatcher(
                        None, old_body.split(), new_body.split(), autojunk=False
                    ).ratio()
                )
                candidates.append((raw_equal, equal, similarity, i, j))
        used_old = set()
        used_new = set()
        for raw_equal, equal, similarity, i, j in sorted(
            candidates, key=lambda item: (-item[0], -item[1], -item[2], item[3], item[4])
        ):
            if i in used_old or j in used_new:
                continue
            used_old.add(i)
            used_new.add(j)
            matched.append((old[i], new[j], raw_equal, equal, similarity))
        missing.extend(song.number for i, song in enumerate(old) if i not in used_old)
        added.extend(song.number for j, song in enumerate(new) if j not in used_new)
    changed = []
    formatting_changes = []
    title_changes = []
    for former, latest, raw_equal, equal, similarity in matched:
        if former.title != latest.title:
            title_changes.append({"previous": former.number, "current": latest.number})
        if equal and not raw_equal:
            formatting_changes.append({
                "previous": former.number,
                "current": latest.number,
                "previous_lines": len(former.body.strip().splitlines()),
                "current_lines": len(latest.body.strip().splitlines()),
                "previous_stanzas": len(re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", former.body.strip())),
                "current_stanzas": len(re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", latest.body.strip())),
            })
        if not equal:
            changed.append({
                "previous": former.number,
                "current": latest.number,
                "previous_words": len(normalized(former.body).split()),
                "current_words": len(normalized(latest.body).split()),
                "similarity": round(similarity, 3),
            })
    return {
        "matched_by_title": len(matched),
        "exact_body_matches": sum(raw for _, _, raw, _, _ in matched),
        "formatting_or_punctuation_only": sum(
            equal and not raw for _, _, raw, equal, _ in matched
        ),
        "formatting_changes": sorted(formatting_changes, key=lambda item: item["current"]),
        "title_changes": sorted(title_changes, key=lambda item: item["current"]),
        "word_changes": sorted(changed, key=lambda item: item["current"]),
        "renumbered": [
            [former.number, latest.number]
            for former, latest, *_ in matched
            if former.number != latest.number
        ],
        "missing_previous_numbers": sorted(missing),
        "added_current_numbers": sorted(added),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path, help="Current local catalog file")
    parser.add_argument("--previous", type=Path, help="Previous local snapshot")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit nonzero also on warnings, missing records or changes to matched records",
    )
    args = parser.parse_args(argv)
    try:
        current, report = audit(args.catalog.read_text(encoding="utf-8-sig"))
        strict_issues = bool(report["warnings"])
        errors = bool(report["errors"])
        if args.previous:
            previous, prior_report = audit(args.previous.read_text(encoding="utf-8-sig"))
            report["previous_records"] = prior_report["records"]
            report["previous_errors"] = prior_report["errors"]
            errors |= bool(prior_report["errors"])
            report["comparison"] = detail = compare(previous, current)
            strict_issues |= bool(
                detail["word_changes"] or detail["missing_previous_numbers"] or detail["renumbered"]
                or detail["formatting_changes"] or detail["title_changes"]
            )
    except (OSError, UnicodeError) as exc:
        parser.exit(2, f"Could not read input catalog: {exc}\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if errors or (args.strict and strict_issues) else 0


if __name__ == "__main__":
    raise SystemExit(main())
