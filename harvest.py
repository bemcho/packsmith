"""Harvest arXiv metadata via OAI-PMH into the workshop candidate TSV."""

import argparse
from contextlib import contextmanager
import csv
import os
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from http.client import HTTPException
from math import ceil
from pathlib import Path
import re
import sys
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
NS = {"oai": "http://www.openarchives.org/OAI/2.0/", "ar": "http://arxiv.org/OAI/arXiv/"}
COLUMNS = (
    "id", "source", "source_id", "title", "authors", "author_count", "byline", "year",
    "created", "datestamp", "primary", "categories", "journal_ref", "doi", "licence",
    "licensed_version", "withdrawn", "fields", "tags", "keywords", "abstract",
    "shortlist", "guessed_tier",
)
# arXiv's names, which its OAI format and its metadata file share.
TEXT_KEYS = ("id", "title", "abstract", "categories", "comments", "journal-ref", "doi", "license")
MIN_DELAY = 3  # V3 L1652: minimum seconds between requests.
READ_TIMEOUT_S = 300  # arXiv builds the first page of a years-long range for more than 30 s.
RETRIES = 2  # M15 Task 8: two retries for ordinary transport errors.
MAX_RETRY_AFTER_S = 600  # The wait when a busy server names none; a longer Retry-After stops the run.
MAX_BUSY_RETRIES = 5  # Consecutive 429/503 answers before the run stops.
MAX_PAGES = 1000  # Per set, over all its windows; ~1000 records per page stay far below this.
WINDOW_MONTHS = 12  # arXiv did not answer one request for twelve years (live, 2026-12-17).
WITHDRAWN = re.compile(
    r"\b(?:withdrawn\s+(?:by|due|because|at)|"
    r"(?:paper|article|submission|manuscript|preprint|version)\s+"
    r"(?:(?:has been|was|is)\s+)?withdrawn|withdrawn[.!]?$)", re.IGNORECASE,
)


class ServerBusy(ValueError):
    """A server is busy for longer than a run waits, so the run ends and asks it nothing more."""


def csv_list(value):
    items = [item.strip() for item in value.split(",")]
    if not all(items):
        raise argparse.ArgumentTypeError("expected a comma-separated list of non-empty values")
    return items


def iso_date(value):
    try:
        result = date.fromisoformat(value)
        if result.isoformat() == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected YYYY-MM-DD")


def positive_int(value):
    if value.isascii() and value.isdecimal() and int(value) > 0:
        return int(value)
    raise argparse.ArgumentTypeError("expected a positive whole number")


def table_parser(description):
    """The options of every script that writes the candidate table."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--until", type=iso_date, required=True)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def parse_with_config(parser, list_options, argv, config):
    """The arguments, with each list option defaulting to the [harvest] table, kept as `harvest`."""
    for key in list_options:
        parser.add_argument(f"--{key}", type=csv_list)
    args = parser.parse_args(argv)
    if config is None:
        with args.config.open("rb") as stream:
            config = tomllib.load(stream)["harvest"]
    for key in list_options:
        if getattr(args, key) is None:
            setattr(args, key, list(config[key]))
    args.harvest = config
    return args


def parse_args(argv, config=None):
    parser = table_parser(__doc__)
    parser.add_argument("--window-months", type=positive_int, default=WINDOW_MONTHS,
                        help="calendar months of datestamps per request (default: %(default)s)")
    return parse_with_config(parser, ("sets", "categories", "tags"), argv, config)


def matches(text, keyword):
    phrase = r"\s+".join(map(re.escape, keyword.split()))
    return bool(phrase and re.search(rf"\b{phrase}(?:es|s)?\b", text, re.IGNORECASE))


def tags_for(title, abstract, keywords):
    return sorted({(tag, word) for tag, word in keywords
                   if matches(title, word) or matches(abstract, word)})


def parse_page(xml_bytes):
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"malformed OAI XML: {exc}") from exc
    error = root.find("oai:error", NS)
    if error is not None:
        if error.get("code") == "noRecordsMatch":
            return [], None
        raise ValueError(f"OAI error: {error.get('code', 'unknown')}")
    page = root.find("oai:ListRecords", NS)
    if page is None:
        raise ValueError("OAI page missing ListRecords")
    records = []
    for item in page.findall("oai:record", NS):
        header = item.find("oai:header", NS)
        if header is not None and header.get("status") == "deleted":
            continue  # OAI tombstones provide no metadata, unlike withdrawals.
        metadata = item.find("oai:metadata/ar:arXiv", NS)
        datestamp = item.findtext("oai:header/oai:datestamp", namespaces=NS)
        if metadata is None or not datestamp:
            raise ValueError("OAI record missing arXiv metadata or datestamp")
        records.append(parse_record(metadata, datestamp))
    return records, page.findtext("oai:resumptionToken", namespaces=NS) or None


def parse_record(metadata, datestamp):
    texts = {key: metadata.findtext(f"ar:{key}", "", NS) for key in TEXT_KEYS}
    authors = [[author.findtext(f"ar:{part}", "", NS) for part in ("forenames", "keyname", "suffix")]
               for author in metadata.findall("ar:authors/ar:author", NS)]
    return to_record(texts, authors, metadata.findtext("ar:created", "", NS), datestamp)


def one_line(text):
    return " ".join(text.split())


def to_record(texts, authors, created, datestamp):
    """The workshop's record of a paper, from the text of each of `TEXT_KEYS` ("" if it has none).

    An author is the parts of one name, in the order in which they are printed.
    """
    texts = {key: one_line(texts[key]) for key in TEXT_KEYS}
    categories = texts["categories"].split()
    source_id = re.sub(r"v[0-9]+$", "", texts["id"])
    created = one_line(created)
    try:
        iso_date(created)
    except argparse.ArgumentTypeError as exc:
        raise ValueError(f"invalid arXiv created date for {source_id}") from exc
    if not source_id or not categories:
        raise ValueError("arXiv record missing id or categories")
    return {
        "source_id": source_id, "created": created, "datestamp": datestamp,
        "title": texts["title"], "abstract": texts["abstract"],
        "authors": [one_line(" ".join(parts)) for parts in authors],
        "primary": categories[0], "categories": categories, "journal_ref": texts["journal-ref"],
        "doi": texts["doi"], "licence": texts["license"],
        "withdrawn": "yes" if WITHDRAWN.search(texts["comments"]) else "no",
    }


def keep(record, categories):
    return not set(categories).isdisjoint(record["categories"])


def created_in_range(record, start, until):
    return start <= record["created"] <= until


def to_row(record, fields_table, keywords):
    hits = tags_for(record["title"], record["abstract"], keywords)
    row = {key: record[key] for key in (
        "source_id", "title", "created", "datestamp", "primary", "journal_ref",
        "licence", "withdrawn", "abstract",
    )}
    row.update(
        id="arxiv:" + record["source_id"], source="arXiv",
        authors="; ".join(record["authors"]), author_count=str(len(record["authors"])),
        byline="", year=str(date.fromisoformat(record["created"]).year),
        categories=" ".join(record["categories"]),
        doi="" if record["doi"].startswith("10.48550/") else record["doi"],
        licensed_version="", fields=fields_table.get(record["primary"], ""),
        tags=", ".join(sorted({tag for tag, _ in hits})),
        keywords="; ".join(sorted({word for _, word in hits})),
        shortlist="", guessed_tier="",
    )
    return row


def table_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(
            (line for line in stream if line.strip() and not line.startswith("#")), delimiter="\t"
        ))


def tsv_writer(stream):
    return csv.DictWriter(stream, COLUMNS, delimiter="\t", lineterminator="\n")


def write_tsv(rows, path):
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = tsv_writer(stream)
        writer.writeheader()
        writer.writerows(rows)


def retry_after(value):
    """Seconds a Retry-After header asks for (delta or HTTP date), else None."""
    if value is None:
        return None
    if value.isascii() and value.isdecimal():
        return int(value)
    try:
        retry_at = parsedate_to_datetime(value).astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None
    return (retry_at - datetime.now(timezone.utc)).total_seconds()


def busy_wait(exc, delay):
    """Seconds to wait after a busy answer (429 or 503), or None for any other error.

    The configured delay is the minimum. A server that names no time still to come gets the
    longest wait, and one that asks for more than that raises `ServerBusy`.
    """
    if not (isinstance(exc, HTTPError) and exc.code in (429, 503)):
        return None
    header = exc.headers.get("Retry-After") if exc.headers else None
    asked = retry_after(header)
    if asked is None or asked <= 0:
        return max(delay, MAX_RETRY_AFTER_S)
    if asked > MAX_RETRY_AFTER_S:
        raise ServerBusy(
            f"{urlsplit(exc.url).hostname} answered HTTP {exc.code} with Retry-After: {header} "
            f"({ceil(asked)} s from now), longer than the {MAX_RETRY_AFTER_S} s a run waits; "
            "run again after that time")
    return max(delay, asked)


def still_busy(exc):
    """The error that ends a run whose last try of a request got this busy answer."""
    return ServerBusy(f"{urlsplit(exc.url).hostname} is still busy (HTTP {exc.code}) after the last retry; "
                      "wait, then run again later")


def fetch_page(url, fetch, sleep, delay):
    failures = busy = 0
    while True:
        try:
            return parse_page(fetch(url))
        except (OSError, HTTPException) as exc:  # URLError and timeouts are OSErrors.
            if isinstance(exc, HTTPError):
                exc.close()
            wait = busy_wait(exc, delay)
            if wait is not None:
                if busy >= MAX_BUSY_RETRIES:
                    raise still_busy(exc) from exc
                busy += 1
            else:
                # Any other error is retried after the normal delay, at most RETRIES times.
                # It also ends the run of consecutive busy answers.
                busy = 0
                if failures >= RETRIES:
                    raise
                failures += 1
                wait = delay
            sleep(wait)


def date_windows(start, until, months):
    """Consecutive (from, until) dates, both inclusive, that cover `start` to `until` exactly.

    A window is `months` whole calendar months; only the range's own ends cut one short.
    """
    first, last = date.fromisoformat(start), date.fromisoformat(until)
    later_months = range(month_number(first) + months, month_number(last) + 1, months)
    starts = [first, *map(first_of_month, later_months)]
    ends = [*(later - timedelta(days=1) for later in starts[1:]), last]
    return [(begin.isoformat(), end.isoformat()) for begin, end in zip(starts, ends)]


def month_number(day):
    return day.year * 12 + day.month - 1


def first_of_month(number):
    year, month = divmod(number, 12)
    return date(year, month + 1, 1)


def position(set_name, window, token):
    first, last = window
    return f"set {set_name}, window {first} to {last}, resumption token {token or '(initial)'}"


def page_params(config, set_name, window, token):
    if token:
        return {"verb": "ListRecords", "resumptionToken": token}
    first, last = window
    return {"verb": "ListRecords", "metadataPrefix": config["metadata_prefix"],
            "set": set_name, "from": first, "until": last}


def paced_pages(config, fetch, sleep):
    """`get_page(params)` for a whole run: the delay stands between every two requests."""
    delay = max(MIN_DELAY, config["delay_s"])
    requested = False

    def get_page(params):
        nonlocal requested
        if requested:
            sleep(delay)
        requested = True
        return fetch_page(config["endpoint"] + "?" + urlencode(params), fetch, sleep, delay)

    return get_page


def window_pages(config, set_name, window, pages_left, get_page):
    """Yield the records of each page of one window; any stop names where it happened."""
    token = None
    tokens = set()
    while True:
        try:
            if len(tokens) >= pages_left:
                raise ValueError(f"more than {MAX_PAGES} pages")
            records, next_token = get_page(page_params(config, set_name, window, token))
            if next_token in tokens:
                raise ValueError("repeated resumption token")
        except (ValueError, OSError, HTTPException) as exc:
            raise ValueError(f"{position(set_name, window, token)}: {exc}") from exc
        yield records
        if not next_token:
            return
        token = next_token
        tokens.add(token)


def set_pages(config, set_name, windows, get_page):
    """Yield the records of each page of one set, window after window."""
    pages = 0
    for window in windows:
        for records in window_pages(config, set_name, window, MAX_PAGES - pages, get_page):
            pages += 1
            yield records


def write_new_rows(records, rows, writer, make_row):
    """Write the records whose id is not in `rows` yet, and add them to it."""
    for record in records:
        source_id = record["source_id"]
        if source_id not in rows:
            rows[source_id] = make_row(record)
            writer.writerow(rows[source_id])


@contextmanager
def new_table(path):
    """A writer for a new TSV, which appears at `path` only if the block ends without an error."""
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("x", encoding="utf-8", newline="") as stream:
        writer = tsv_writer(stream)
        writer.writeheader()
        yield writer
    # Publish atomically without replacing a destination created during the run.
    os.link(tmp, path)
    tmp.unlink()


def require_contact(config):
    if not config.get("contact", "").strip():
        raise ValueError("config.toml harvest contact must be a team address")


def require_usable_range_and_output(start, args):
    if args.until < start:
        raise ValueError("--until precedes the configured harvest start")
    if args.out.exists():
        raise FileExistsError(f"output already exists: {args.out}")


def row_maker(tags):
    fields = dict(table_rows(ROOT / "tables/fields.tsv"))
    keywords = [(tag, word) for tag, word in table_rows(ROOT / "tables/keywords.tsv") if tag in tags]
    return partial(to_row, fields_table=fields, keywords=keywords)


def collect(config, args, fetch, sleep):
    require_contact(config)
    require_usable_range_and_output(config["from"], args)
    make_row = row_maker(args.tags)
    windows = date_windows(config["from"], args.until, args.window_months)
    get_page = paced_pages(config, fetch, sleep)
    rows = {}
    seen = 0
    with new_table(args.out) as writer:
        for set_name in args.sets:
            for records in set_pages(config, set_name, windows, get_page):
                seen += len(records)
                wanted = [record for record in records if keep(record, args.categories)
                          and created_in_range(record, config["from"], args.until)]
                write_new_rows(wanted, rows, writer, make_row)
    return list(rows.values()), seen


def closing_line(rows, seen, args):
    tags = ", ".join(f"{tag} {sum(tag in row['tags'].split(', ') for row in rows)}"
                     for tag in args.tags)
    withdrawn = sum(row["withdrawn"] == "yes" for row in rows)
    return (f"{seen} records seen, {len(rows)} kept ({tags}), "
            f"{withdrawn} marked withdrawn -> {args.out}")


def harvest(config, args, fetch, sleep):
    rows, _ = collect(config, args, fetch, sleep)
    return rows


def main(argv=None, config=None):
    try:
        args = parse_args(argv, config)
        config = args.harvest
    except (OSError, KeyError, ValueError, TypeError):
        print("harvest: invalid or unavailable configuration", file=sys.stderr)
        return 2

    def fetch(url):
        request = Request(url, headers={"User-Agent": f"{config['client']} ({config['contact']})"})
        with urlopen(request, timeout=READ_TIMEOUT_S) as response:
            return response.read()

    try:
        rows, seen = collect(config, args, fetch, time.sleep)
    except (OSError, ValueError) as exc:
        print(f"harvest: {exc}", file=sys.stderr)
        return 2
    print(f"harvest: {closing_line(rows, seen, args)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
