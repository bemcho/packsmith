"""Read arXiv's published metadata file into the workshop candidate TSV, without a request."""

import argparse
from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import sys
import zipfile
import zlib

from harvest import (
    TEXT_KEYS, closing_line, created_in_range, iso_date, keep, new_table, parse_with_config,
    require_usable_range_and_output, row_maker, table_parser, to_record, write_new_rows,
)

MEMBER = "arxiv-metadata-oai-snapshot.json"
REQUIRED_KEYS = ("id", "categories", "versions", "update_date")
UNREADABLE_ZIP = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError)


def parse_args(argv, config=None):
    parser = table_parser(__doc__)
    parser.add_argument("--archive", type=Path, required=True,
                        help=f"the zip of the Kaggle dataset Cornell-University/arxiv, with {MEMBER}")
    args = parse_with_config(parser, ("categories", "tags"), argv, config)
    args.start = args.harvest["from"]
    return args


@contextmanager
def open_list(path):
    """The day the zip gives for its one member, and the member as a stream of lines."""
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.namelist() != [MEMBER]:
                raise ValueError(f"{path} must hold exactly one member, {MEMBER}")
            year, month, day = archive.getinfo(MEMBER).date_time[:3]
            with archive.open(MEMBER) as lines:
                yield f"{year}-{month:02}-{day:02}", lines
    except UNREADABLE_ZIP as exc:
        raise ValueError(f"{path} is not a zip file or is damaged: {exc}") from exc


def read_paper(line):
    """The paper on one line. No error here or below repeats any of the line's content."""
    try:
        paper = json.loads(line)
    except ValueError as exc:
        raise ValueError("not JSON") from exc
    if not isinstance(paper, dict):
        raise ValueError("not a JSON object")
    missing = [key for key in REQUIRED_KEYS if not paper.get(key)]
    if missing:
        raise ValueError(f"no {', '.join(missing)}")
    return paper


def text_of(value, name):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError(f"{name} is not text")


def items_of(value, name):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    raise ValueError(f"{name} is not a list")


def first_version_day(versions):
    """The day of v1 in UTC, as arXiv's OAI format gives it in `created`."""
    for version in items_of(versions, "versions"):
        if isinstance(version, dict) and version.get("version") == "v1":
            return utc_day(text_of(version.get("created"), "the date of v1"))
    raise ValueError("versions has no v1")


def utc_day(http_date):
    try:
        moment = parsedate_to_datetime(http_date)
    except ValueError as exc:
        raise ValueError("the date of v1 is not a date") from exc
    if moment.tzinfo is None:
        raise ValueError("the date of v1 has no time zone")
    return moment.astimezone(timezone.utc).date().isoformat()


def update_day(value):
    try:
        return iso_date(text_of(value, "update_date"))
    except argparse.ArgumentTypeError as exc:
        raise ValueError("update_date is not YYYY-MM-DD") from exc


def author_parts(author):
    """First name, last name and suffix; the file lists the last name first."""
    parts = [text_of(part, "a part of an author's name") for part in items_of(author, "an author")]
    if len(parts) < 3:
        raise ValueError("an author is not [last, first, suffix]")
    last, first, suffix, *_affiliations = parts
    return first, last, suffix


def paper_record(paper):
    """The record `harvest.parse_record` makes of the same paper."""
    texts = {key: text_of(paper.get(key), key) for key in TEXT_KEYS}
    authors = [author_parts(author) for author in items_of(paper.get("authors_parsed"), "authors_parsed")]
    return to_record(texts, authors, first_version_day(paper["versions"]), update_day(paper["update_date"]))


def wanted_records(line, args):
    """The record of one line, or nothing if its categories or its date are not asked for."""
    paper = read_paper(line)
    categories = text_of(paper["categories"], "categories").split()
    if not categories:
        raise ValueError("no categories")
    if not keep({"categories": categories}, args.categories):
        return []
    record = paper_record(paper)
    return [record] if created_in_range(record, args.start, args.until) else []


def write_rows(lines, args, writer):
    """Write the wanted papers line by line; return the rows by id and the number of lines."""
    make_row = row_maker(args.tags)
    rows = {}
    seen = 0
    for line in lines:
        seen += 1
        try:
            write_new_rows(wanted_records(line, args), rows, writer, make_row)
        except ValueError as exc:
            raise ValueError(f"line {seen}: {exc}") from exc
    return rows, seen


def collect(args):
    require_usable_range_and_output(args.start, args)
    with open_list(args.archive) as (listed_on, lines), new_table(args.out) as writer:
        rows, seen = write_rows(lines, args, writer)
    return list(rows.values()), seen, listed_on


def main(argv=None, config=None):
    try:
        args = parse_args(argv, config)
    except (OSError, KeyError, ValueError, TypeError):
        print("snapshot: invalid or unavailable configuration", file=sys.stderr)
        return 2
    try:
        rows, seen, listed_on = collect(args)
    except (OSError, ValueError) as exc:
        print(f"snapshot: {exc}", file=sys.stderr)
        return 2
    print(f"snapshot: {closing_line(rows, seen, args)} (list of {listed_on})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
