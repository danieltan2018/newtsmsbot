"""Shared deterministic rendering and paired catalog publication guards."""

import os
from pathlib import Path
import re
import stat
import tempfile


OFFICIAL_PAGE_LABEL = "Official song page"


def official_page_record(number, url):
    return f"{number}\n{OFFICIAL_PAGE_LABEL}|{url}\n\n"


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


def link_records(text, label):
    """Validate numbered link groups before the runtime loader reads them."""
    ids = []
    current = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            current = False
        elif not current:
            if not line.isnumeric():
                raise RuntimeError(f"Malformed {label} link group header")
            ids.append(line)
            current = True
        else:
            parts = line.split("|")
            if len(parts) != 2 or not all(part.strip() for part in parts):
                raise RuntimeError(f"Malformed {label} link row")
    if current:
        raise RuntimeError(f"Missing final blank separator in {label} link groups")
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


def publish_outputs(book_path, media_path, book_text, media_text, count, label):
    expected = [str(i) for i in range(1, count + 1)]
    if not expected:
        raise RuntimeError(f"No {label} records were extracted")
    records = book_records(book_text)
    if [number for number, _ in records] != expected or not all(
        has_body for _, has_body in records
    ):
        raise RuntimeError(f"Unexpected {label} record numbers or empty record body")
    if link_records(media_text, label) != expected:
        raise RuntimeError(f"{label} link IDs do not match the catalog")

    outputs = [
        (Path(book_path), book_text, lambda text: len(book_records(text))),
        (Path(media_path), media_text,
         lambda text: sum(line.strip().isnumeric() for line in text.splitlines())),
    ]
    previous = {}
    for destination, _, count_previous in outputs:
        pending = [path for path in destination.parent.glob(f".{destination.name}.*")
                   if path.is_dir()]
        if pending:
            raise RuntimeError(
                f"Unresolved {label} staging directory; inspect and repair the output pair "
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
                    f"{label} refresh would shrink {destination} from {old_count} to {count} records"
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
            raise RuntimeError(f"{label} publication rollback failed; repair both outputs before use: "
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

    from bs4 import CData, NavigableString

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

