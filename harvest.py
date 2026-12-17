"""Harvest arXiv metadata via OAI-PMH into the workshop candidate TSV."""

import argparse
import csv
import os
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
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
MIN_DELAY = 3  # V3 L1652: minimum seconds between requests.
READ_TIMEOUT_S = 300  # arXiv builds the first page of a years-long range for more than 30 s.
RETRIES = 2  # M15 Task 8: two retries for ordinary transport errors.
MAX_RETRY_AFTER_S = 600  # The wait when a busy server names none; a longer Retry-After stops the run.
MAX_BUSY_RETRIES = 5  # Consecutive 429/503 answers before the run stops.
MAX_PAGES = 1000  # Per set; a harvest of ~1000 records per page is far below this.
WITHDRAWN = re.compile(
    r"\b(?:withdrawn\s+(?:by|due|because|at)|"
    r"(?:paper|article|submission|manuscript|preprint|version)\s+"
    r"(?:(?:has been|was|is)\s+)?withdrawn|withdrawn[.!]?$)", re.IGNORECASE,
)


class RetryAfterTooLong(ValueError):
    """A busy server allows the next request only after a longer wait than a run makes."""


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


def parse_args(argv, config=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--until", type=iso_date, required=True)
    parser.add_argument("--out", type=Path, required=True)
    for key in ("sets", "categories", "tags"):
        parser.add_argument(f"--{key}", type=csv_list)
    args = parser.parse_args(argv)
    if config is None:
        with args.config.open("rb") as stream:
            config = tomllib.load(stream)["harvest"]
    for key in ("sets", "categories", "tags"):
        if getattr(args, key) is None:
            setattr(args, key, list(config[key]))
    args.harvest = config
    return args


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
    def value(key):
        return " ".join(metadata.findtext(f"ar:{key}", "", NS).split())

    categories = value("categories").split()
    source_id = re.sub(r"v[0-9]+$", "", value("id"))
    created = value("created")
    try:
        iso_date(created)
    except argparse.ArgumentTypeError as exc:
        raise ValueError(f"invalid arXiv created date for {source_id}") from exc
    if not source_id or not categories:
        raise ValueError("arXiv record missing id or categories")
    authors = []
    for author in metadata.findall("ar:authors/ar:author", NS):
        name = " ".join(author.findtext(f"ar:{part}", "", NS)
                        for part in ("forenames", "keyname", "suffix"))
        authors.append(" ".join(name.split()))
    return {
        "source_id": source_id, "created": created, "datestamp": datestamp,
        "title": value("title"), "abstract": value("abstract"), "authors": authors,
        "primary": categories[0], "categories": categories, "journal_ref": value("journal-ref"),
        "doi": value("doi"), "licence": value("license"),
        "withdrawn": "yes" if WITHDRAWN.search(value("comments")) else "no",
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
    longest wait, and one that asks for more than that raises `RetryAfterTooLong`.
    """
    if not (isinstance(exc, HTTPError) and exc.code in (429, 503)):
        return None
    header = exc.headers.get("Retry-After") if exc.headers else None
    asked = retry_after(header)
    if asked is None or asked <= 0:
        return max(delay, MAX_RETRY_AFTER_S)
    if asked > MAX_RETRY_AFTER_S:
        raise RetryAfterTooLong(
            f"{urlsplit(exc.url).hostname} answered HTTP {exc.code} with Retry-After: {header} "
            f"({ceil(asked)} s from now), longer than the {MAX_RETRY_AFTER_S} s a run waits; "
            "run again after that time")
    return max(delay, asked)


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
                    raise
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


def position(set_name, token):
    return f"set {set_name}, resumption token {token or '(initial)'}"


def collect(config, args, fetch, sleep):
    if not config.get("contact", "").strip():
        raise ValueError("config.toml harvest contact must be a team address")
    if args.until < config["from"]:
        raise ValueError("--until precedes the configured harvest start")
    if args.out.exists():
        raise FileExistsError(f"output already exists: {args.out}")
    fields = dict(table_rows(ROOT / "tables/fields.tsv"))
    keywords = [(tag, word) for tag, word in table_rows(ROOT / "tables/keywords.tsv")
                if tag in args.tags]
    tmp = args.out.with_name(args.out.name + ".tmp")
    rows = {}
    seen = 0
    delay = max(MIN_DELAY, config["delay_s"])
    requested = False
    with tmp.open("x", encoding="utf-8", newline="") as stream:
        writer = tsv_writer(stream)
        writer.writeheader()
        for set_name in args.sets:
            token = None
            tokens = set()
            while True:
                params = {"verb": "ListRecords", "resumptionToken": token} if token else {
                    "verb": "ListRecords", "metadataPrefix": config["metadata_prefix"],
                    "set": set_name, "from": config["from"], "until": args.until,
                }
                if requested:
                    sleep(delay)
                requested = True
                url = config["endpoint"] + "?" + urlencode(params)
                try:
                    records, next_token = fetch_page(url, fetch, sleep, delay)
                    if next_token and next_token in tokens:
                        raise ValueError("repeated resumption token")
                except (ValueError, OSError, HTTPException) as exc:
                    raise ValueError(f"{position(set_name, token)}: {exc}") from exc
                seen += len(records)
                for record in records:
                    source_id = record["source_id"]
                    if (source_id not in rows and keep(record, args.categories)
                            and created_in_range(record, config["from"], args.until)):
                        row = to_row(record, fields, keywords)
                        rows[source_id] = row
                        writer.writerow(row)
                if not next_token:
                    break
                token = next_token
                tokens.add(token)
                if len(tokens) >= MAX_PAGES:  # One more page would pass the cap.
                    raise ValueError(f"{position(set_name, token)}: more than {MAX_PAGES} pages")
    # Publish atomically without replacing a destination created during the run.
    os.link(tmp, args.out)
    tmp.unlink()
    return list(rows.values()), seen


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
    tags = ", ".join(f"{tag} {sum(tag in row['tags'].split(', ') for row in rows)}"
                     for tag in args.tags)
    withdrawn = sum(row["withdrawn"] == "yes" for row in rows)
    print(f"harvest: {seen} records seen, {len(rows)} kept ({tags}), "
          f"{withdrawn} marked withdrawn -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
