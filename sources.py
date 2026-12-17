"""Build the licence-gated source shared by the drafter and checker, and prepare it offline.

`python3 sources.py --candidates candidates/pla.tsv` resolves the licensed arXiv version of
every shortlisted, not-yet-attempted record, caches the permitted full text and records the
version in the candidate TSV.
"""

import argparse
import csv
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPException
import io
import json
import logging
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET
import zlib

from attempts import first_attempt_recorded
from harvest import COLUMNS, MIN_DELAY, NS, RETRIES, ServerBusy, busy_wait, still_busy, tsv_writer


LOG = logging.getLogger(__name__)

ARXIV_ID = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})")
CC_BY = re.compile(r"https?://creativecommons\.org/licenses/by/(1\.0|2\.0|2\.5|3\.0|4\.0)/?")
CC_ZERO = re.compile(r"https?://creativecommons\.org/publicdomain/zero/1\.0/?")
METADATA_LICENCE = "CC0-1.0 (metadata)"
METADATA_LICENCE_URL = "https://creativecommons.org/publicdomain/zero/1.0/"
FACTS = ("title", "authors", "author_count", "byline", "year", "venue", "categories",
         "journal_ref", "doi", "abstract")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# Names in arXiv's OAI-PMH GetRecord replies, kept together. Confirmed against live arXivRaw and
# arXiv replies for oai:arXiv.org:2401.00001 on 2026-12-13.
OAI_IDENTIFIER_PREFIX = "oai:arXiv.org:"
OAI_ERROR = "oai:error"
GET_RECORD = "oai:GetRecord/oai:record"
HEADER_IDENTIFIER = "oai:header/oai:identifier"
HEADER_DATESTAMP = "oai:header/oai:datestamp"
RAW_METADATA = "oai:metadata/raw:arXivRaw"
RAW_VERSION = "raw:version"
RAW_VERSION_ATTRIBUTE = "version"
ARXIV_METADATA = "oai:metadata/ar:arXiv"
ARXIV_LICENCE = "ar:license"
RAW_FORMAT = "arXivRaw"
ARXIV_FORMAT = "arXiv"
NAMESPACES = {**NS, "raw": "http://arxiv.org/OAI/arXivRaw/"}
VERSION_LABEL = re.compile(r"v([1-9][0-9]{0,5})")

HTML_URL = "https://arxiv.org/html/{version}"
TEX_URL = "https://arxiv.org/e-print/{version}"
ABSENT_STATUSES = (404, 410)
REQUEST_TIMEOUT_S = 30
MAX_RESPONSE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_TEX_BYTES = 5 * 1024 * 1024
MAX_TEX_MEMBERS = 200
MAX_INPUT_DEPTH = 4
MAX_TEX_NESTING = 8
MATH_MARKER = " [math] "

MANIFEST_KEYS = frozenset({"licensed_version", "route", "source_url", "text_sha256", "verification"})
NO_VERIFIED_FULL_TEXT = "licence, input policy or verified version does not permit full text"


class SourceUnavailable(Exception):
    """A permitted source could not be obtained; the message is the recorded reason."""


class VersionUnresolved(SourceUnavailable):
    pass


class FullTextUnavailable(SourceUnavailable):
    pass


class NotFound(SourceUnavailable):
    pass


class RedirectRefused(SourceUnavailable):
    pass


class TransportFailed(SourceUnavailable):
    pass


class BundleError(ValueError):
    pass


@dataclass(frozen=True)
class SourceBundle:
    kind: str
    mode: str
    source_id: str
    source_urls: tuple[str, ...]
    source_licence: str
    licence_evidence: dict
    metadata: dict
    metadata_licence: str
    text: str
    release: dict | None

    def canonical_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @property
    def digest(self):
        return "sha256:" + sha256(self.canonical_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class VersionEvidence:
    version: str
    record_identifier: str
    datestamp: str
    licence: str
    looked_up_on: str


@dataclass(frozen=True)
class FullText:
    text: str
    url: str
    route: str


@dataclass(frozen=True)
class CacheEntry:
    text: str
    evidence: dict


@dataclass(frozen=True)
class OaiRecord:
    identifier: str
    datestamp: str
    metadata: ET.Element


def open_licence(url):
    if match := CC_BY.fullmatch(url):
        return ("cc_by", f"CC BY {match[1]}")
    if CC_ZERO.fullmatch(url):
        return ("cc0", "CC0 1.0")
    return None


def licence_permits_full_text(candidate, config):
    licence = open_licence(candidate.get("licence", ""))
    return bool(licence
                and config.get("input", {}).get(licence[0], "full-text") == "full-text"
                and ARXIV_ID.fullmatch(candidate.get("source_id", "")))


def input_mode(candidate, config):
    source_id = candidate.get("source_id", "")
    version = candidate.get("licensed_version", "")
    if (licence_permits_full_text(candidate, config)
            and re.fullmatch(re.escape(source_id) + r"v[1-9][0-9]*", version)):
        return "full-text"
    return "abstract-bound"


def release_input(candidate, config):
    """Use a release supplied by an independent verifier with account approval."""
    release = candidate.get("release")
    if config.get("account_data_use_confirmed") is not True or not isinstance(release, dict):
        return None
    fields = ("url", "licence_url", "credit", "text", "verified_on")
    if not all(isinstance(release.get(key), str) and release[key].strip() for key in fields):
        return None
    try:
        url = urlsplit(release["url"])
    except ValueError:
        return None
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or not open_licence(release["licence_url"])):
        return None
    return {key: release[key] for key in fields}


def require_source_facts(candidate):
    source_id = candidate.get("source_id", "")
    abstract = candidate.get("abstract", "")
    if not ARXIV_ID.fullmatch(source_id) or not abstract.strip():
        raise ValueError("missing or invalid source id or abstract")
    return source_id, abstract


def manifest_evidence(papers_dir, version, text):
    """The verification record kept beside the cached text; entries placed by hand have none."""
    path = papers_dir / f"{version}.manifest.json"
    if not path.exists():
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise FullTextUnavailable(f"manifest for {version} is unreadable") from error
    if (not isinstance(manifest, dict) or not MANIFEST_KEYS.issubset(manifest)
            or manifest["licensed_version"] != version
            or manifest["text_sha256"] != sha256(text.encode("utf-8")).hexdigest()):
        raise FullTextUnavailable(f"manifest for {version} does not match the cached text")
    return {"verification": manifest["verification"], "route": manifest["route"],
            "text_source_url": manifest["source_url"]}


def read_cache_entry(papers_dir, version):
    text_path = papers_dir / f"{version}.txt"
    try:
        # Refuse aliases, including a symlink to another cached version.
        if text_path.resolve() != papers_dir.resolve() / text_path.name or not text_path.is_file():
            raise FullTextUnavailable(f"no usable cached full text for {version}")
        text = text_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, RuntimeError) as error:
        raise FullTextUnavailable(f"cached full text for {version} is unreadable") from error
    if not text.strip():
        raise FullTextUnavailable(f"cached full text for {version} is empty")
    return CacheEntry(text, manifest_evidence(papers_dir, version, text))


def source_bundle(candidate, config, papers_dir):
    source_id, abstract = require_source_facts(candidate)
    version = candidate.get("licensed_version", "")
    evidence = {"datestamp": candidate.get("datestamp", ""), "licensed_version": version}
    urls = (f"https://arxiv.org/abs/{source_id}",)
    mode, text = "abstract-bound", abstract
    if input_mode(candidate, config) == "full-text":
        source_id = version
        urls += (f"https://arxiv.org/abs/{version}",)
        try:
            cached = read_cache_entry(papers_dir, version)
        except FullTextUnavailable as unavailable:
            evidence["fallback"] = str(unavailable)
        else:
            mode, text = "full-text", cached.text
            evidence.update(cached.evidence)
    else:
        evidence["fallback"] = NO_VERIFIED_FULL_TEXT
    metadata = {key: candidate.get(key, "") for key in FACTS}
    metadata["venue"] = metadata["venue"] or metadata["journal_ref"] or "arXiv"
    return SourceBundle("arxiv", mode, source_id, urls, candidate.get("licence", ""), evidence,
                        metadata, METADATA_LICENCE, text, release_input(candidate, config))


def atomic_write(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent,
                                     prefix=".", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def save_bundle(directory, bundle):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{bundle.digest}.json"
    atomic_write(path, bundle.canonical_json())
    return path


def load_bundle(directory, digest):
    """The saved bundle with this digest; a missing or altered file is refused."""
    if not DIGEST.fullmatch(digest):
        raise BundleError("not a bundle digest")
    try:
        text = (directory / f"{digest}.json").read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise BundleError(f"bundle {digest} is missing") from error
    except (OSError, UnicodeError) as error:
        raise BundleError(f"bundle {digest} is unreadable") from error
    if "sha256:" + sha256(text.encode("utf-8")).hexdigest() != digest:
        raise BundleError(f"bundle {digest} does not match its digest")
    try:
        data = json.loads(text)
        return SourceBundle(**{**data, "source_urls": tuple(data["source_urls"])})
    except (ValueError, TypeError, KeyError) as error:
        raise BundleError(f"bundle {digest} is not a source bundle") from error


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen_fetch(config):
    """The generic client: the harvest's client name and team contact, no redirects."""
    contact = config.get("contact", "").strip()
    if not contact:
        raise ValueError("config.toml harvest contact must be a team address")
    agent = f"{config['client']} ({contact})"
    opener = build_opener(NoRedirect())

    def fetch(url):
        with opener.open(Request(url, headers={"User-Agent": agent}), timeout=REQUEST_TIMEOUT_S) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise OSError(f"response is over {MAX_RESPONSE_BYTES} bytes")
        return body

    return fetch


def request_delay(config):
    return max(MIN_DELAY, config.get("delay_s", MIN_DELAY))


def raise_if_final(url, error):
    if error.code in ABSENT_STATUSES:
        raise NotFound(f"{url}: HTTP {error.code}") from error
    if 300 <= error.code < 400:
        raise RedirectRefused(f"{url}: redirect refused (HTTP {error.code})") from error


class SourceClient:
    """Sends requests at least `delay` seconds apart, retrying transport errors.

    `ServerBusy` is no `SourceUnavailable`: it ends the run, not the look-up of one source.
    """

    def __init__(self, fetch, sleep, delay):
        self._fetch = fetch
        self._sleep = sleep
        self._delay = delay
        self._wait = None

    def get(self, url):
        failures = 0
        while True:
            self._pause()
            try:
                return self._fetch(url)
            except HTTPError as error:
                error.close()
                raise_if_final(url, error)
                failure, wait = error, busy_wait(error, self._delay)
            except (OSError, HTTPException) as error:
                failure, wait = error, None
            if failures >= RETRIES:
                if wait is not None:
                    raise still_busy(failure) from failure
                raise TransportFailed(f"{url}: {type(failure).__name__}: {failure}") from failure
            failures += 1
            self._wait = max(wait or 0, self._delay)

    def _pause(self):
        if self._wait is not None:
            self._sleep(self._wait)
        self._wait = self._delay


def get_record_url(config, metadata_prefix, source_id):
    query = urlencode({"verb": "GetRecord", "identifier": OAI_IDENTIFIER_PREFIX + source_id,
                       "metadataPrefix": metadata_prefix})
    return config["endpoint"] + "?" + query


def get_record(client, config, metadata_prefix, source_id):
    try:
        return client.get(get_record_url(config, metadata_prefix, source_id))
    except SourceUnavailable as unavailable:
        raise VersionUnresolved(f"{metadata_prefix} lookup failed: {unavailable}") from unavailable


def parse_get_record(xml_bytes, metadata_path):
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as error:
        raise VersionUnresolved(f"malformed OAI XML: {error}") from error
    failure = root.find(OAI_ERROR, NAMESPACES)
    if failure is not None:
        raise VersionUnresolved(f"OAI error {failure.get('code', 'unknown')}")
    record = root.find(GET_RECORD, NAMESPACES)
    if record is None:
        raise VersionUnresolved("OAI reply has no record")
    metadata = record.find(metadata_path, NAMESPACES)
    identifier = " ".join(record.findtext(HEADER_IDENTIFIER, "", NAMESPACES).split())
    datestamp = " ".join(record.findtext(HEADER_DATESTAMP, "", NAMESPACES).split())
    if metadata is None or not identifier or not datestamp:
        raise VersionUnresolved("OAI record lacks its header or metadata")
    return OaiRecord(identifier, datestamp, metadata)


def require_same_record(record, expected_identifier, metadata_prefix):
    if record.identifier != expected_identifier:
        raise VersionUnresolved(f"{metadata_prefix} reply names another record")


def latest_version_number(raw_metadata):
    labels = [element.get(RAW_VERSION_ATTRIBUTE, "")
              for element in raw_metadata.findall(RAW_VERSION, NAMESPACES)]
    if not labels:
        raise VersionUnresolved("version history missing")
    numbers = []
    for label in labels:
        match = VERSION_LABEL.fullmatch(label)
        if match is None:
            raise VersionUnresolved(f"malformed version label {label[:20]!r}")
        numbers.append(int(match[1]))
    if len(set(numbers)) != len(numbers):
        raise VersionUnresolved("ambiguous version history: a version is listed twice")
    return max(numbers)


def lookup_date():
    return date.today().isoformat()


def verify_version(candidate, config, client, looked_up_on):
    """The latest arXiv version, once the record is shown unchanged since the harvest."""
    if not licence_permits_full_text(candidate, config):
        raise VersionUnresolved(NO_VERIFIED_FULL_TEXT)
    harvested = candidate.get("datestamp", "")
    if not harvested:
        raise VersionUnresolved("harvested datestamp missing")
    source_id = candidate["source_id"]
    identifier = OAI_IDENTIFIER_PREFIX + source_id
    raw = parse_get_record(get_record(client, config, RAW_FORMAT, source_id), RAW_METADATA)
    require_same_record(raw, identifier, RAW_FORMAT)
    latest = latest_version_number(raw.metadata)
    current = parse_get_record(get_record(client, config, ARXIV_FORMAT, source_id), ARXIV_METADATA)
    require_same_record(current, identifier, ARXIV_FORMAT)
    if current.datestamp != harvested:
        raise VersionUnresolved(f"arXiv datestamp is {current.datestamp}, harvested {harvested}")
    licence = " ".join(current.metadata.findtext(ARXIV_LICENCE, "", NAMESPACES).split())
    if licence != candidate["licence"]:
        raise VersionUnresolved("arXiv licence differs from the harvested licence")
    return VersionEvidence(f"{source_id}v{latest}", identifier, current.datestamp, licence, looked_up_on)


def verified_or_none(candidate, config, client):
    try:
        return verify_version(candidate, config, client, lookup_date())
    except VersionUnresolved as unresolved:
        LOG.warning("arXiv:%s: no licensed version (%s)", candidate.get("source_id", "?"), unresolved)
        return None


def resolve_licensed_version(candidate, config, fetch, sleep):
    """`<source_id>v<N>` for the latest verified version, or "" with the reason logged."""
    verified = verified_or_none(candidate, config, SourceClient(fetch, sleep, request_delay(config)))
    return verified.version if verified else ""


class ArticleTextParser(HTMLParser):
    """Collects the text of the page's <article>, leaving out navigation, scripts and formulas."""

    IGNORED = frozenset({"script", "style", "nav", "header", "footer", "aside", "noscript",
                         "button", "svg", "math", "annotation", "annotation-xml"})
    LINE_BREAKS = frozenset({"p", "div", "section", "h1", "h2", "h3", "h4", "h5", "h6", "li",
                             "ul", "ol", "tr", "br", "figcaption", "blockquote", "table"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.article_depth = 0
        self.ignored_depth = 0
        self.pieces = []

    @property
    def collecting(self):
        return self.article_depth > 0 and self.ignored_depth == 0

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.article_depth += 1
        elif tag in self.IGNORED:
            if tag == "math" and self.collecting:
                self.pieces.append(MATH_MARKER)
            self.ignored_depth += 1
        elif tag in self.LINE_BREAKS:
            self.pieces.append("\n")

    def handle_endtag(self, tag):
        if tag == "article":
            self.article_depth = max(0, self.article_depth - 1)
        elif tag in self.IGNORED:
            self.ignored_depth = max(0, self.ignored_depth - 1)
        elif tag in self.LINE_BREAKS:
            self.pieces.append("\n")

    def handle_data(self, data):
        if self.collecting:
            self.pieces.append(data)

    def text(self):
        lines = (" ".join(line.split()) for line in "".join(self.pieces).split("\n"))
        return "\n".join(line for line in lines if line)


def html_article_text(data):
    try:
        page = data.decode("utf-8")
    except UnicodeError as error:
        raise FullTextUnavailable("HTML is not UTF-8") from error
    parser = ArticleTextParser()
    parser.feed(page)
    parser.close()
    text = parser.text()
    if not text:
        raise FullTextUnavailable("HTML has no article text")
    return text


TEX_COMMENT = re.compile(r"(?<!\\)%.*")
TEX_BODY = re.compile(r"\\begin\{document\}(.*?)\\end\{document\}", re.S)
TEX_INPUT = re.compile(r"\\(?:input|include)\{([^{}]+)\}")
TEX_MATH_ENVIRONMENT = re.compile(
    r"\\begin\{(equation|align|gather|multline|eqnarray|displaymath)(\*?)\}.*?\\end\{\1\2\}", re.S)
TEX_OMITTED_ENVIRONMENT = re.compile(r"\\begin\{(tikzpicture|thebibliography)\}.*?\\end\{\1\}", re.S)
TEX_INLINE_MATH = re.compile(r"\$\$.*?\$\$|\\\[.*?\\\]|\\\(.*?\\\)|(?<!\\)\$[^$]*\$", re.S)
TEX_HEADING = re.compile(r"\\(?:part|chapter|(?:sub)*section|paragraph)\*?(?:\[[^\]]*\])?\{([^{}]*)\}")
TEX_ITEM = re.compile(r"\\item\b")
TEX_DROPPED = re.compile(
    r"\\(?:begin|end|cite[a-z]*|ref|eqref|autoref|label|includegraphics|bibliography"
    r"|bibliographystyle|vspace|hspace|url|footnotemark)\*?(?:\[[^\]]*\])*\{[^{}]*\}")
TEX_LINE_BREAK = re.compile(r"\\\\")
TEX_ESCAPED = re.compile(r"\\([%&$#_{}])")
TEX_SPACING = re.compile(r"\\[,;:! ]")
TEX_ARGUMENT = re.compile(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])*\{([^{}]*)\}")
TEX_COMMAND = re.compile(r"\\[a-zA-Z]+\*?")
TEX_SUBSTITUTIONS = (
    (TEX_MATH_ENVIRONMENT, MATH_MARKER), (TEX_OMITTED_ENVIRONMENT, ""),
    (TEX_INLINE_MATH, MATH_MARKER), (TEX_HEADING, r"\n\n\1\n\n"), (TEX_ITEM, "\n- "),
    (TEX_DROPPED, ""), (TEX_LINE_BREAK, "\n"), (TEX_ESCAPED, r"\1"), (TEX_SPACING, " "),
)


def tex_to_text(source):
    """Plain text of a TeX document body: headings and prose kept, formulas and markup dropped."""
    body = TEX_BODY.search(TEX_COMMENT.sub("", source))
    if body is None:
        raise FullTextUnavailable("TeX has no document body")
    text = body[1]
    for pattern, replacement in TEX_SUBSTITUTIONS:
        text = pattern.sub(replacement, text)
    for _ in range(MAX_TEX_NESTING):
        unwrapped = TEX_ARGUMENT.sub(r"\1", text)
        if unwrapped == text:
            break
        text = unwrapped
    text = TEX_COMMAND.sub("", text).replace("{", "").replace("}", "").replace("~", " ")
    paragraphs = (" ".join(paragraph.split()) for paragraph in re.split(r"\n\s*\n", text))
    result = "\n\n".join(paragraph for paragraph in paragraphs if paragraph)
    if not result:
        raise FullTextUnavailable("TeX has no text")
    return result


def tex_stem(name):
    return name.removeprefix("./").removesuffix(".tex")


def tex_sources(archive_bytes):
    """The archive's regular .tex members, read in memory (nothing is extracted), by stem."""
    sources = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as archive:
            for member in archive:
                total += member.size
                if total > MAX_ARCHIVE_BYTES:
                    raise FullTextUnavailable("TeX archive is too large")
                if not (member.isreg() and member.name.endswith(".tex")):
                    continue
                if len(sources) >= MAX_TEX_MEMBERS or member.size > MAX_TEX_BYTES:
                    raise FullTextUnavailable("TeX archive has too many or too large files")
                with archive.extractfile(member) as stream:
                    sources[tex_stem(member.name)] = stream.read().decode("utf-8", errors="replace")
    except (tarfile.TarError, EOFError, OSError, zlib.error) as error:
        raise FullTextUnavailable(f"TeX source is not a readable archive ({type(error).__name__})") from error
    return sources


def inline_inputs(text, sources, depth=0):
    text = TEX_COMMENT.sub("", text)
    if depth == MAX_INPUT_DEPTH:
        return TEX_INPUT.sub("", text)

    def include(match):
        return inline_inputs(sources.get(tex_stem(match[1].strip()), ""), sources, depth + 1)

    return TEX_INPUT.sub(include, text)


def tarball_text(archive_bytes):
    sources = tex_sources(archive_bytes)
    mains = [stem for stem, text in sources.items() if TEX_BODY.search(TEX_COMMENT.sub("", text))]
    if len(mains) != 1:
        raise FullTextUnavailable(f"TeX archive has {len(mains)} main files, expected one")
    return tex_to_text(inline_inputs(sources[mains[0]], sources))


TEXT_ROUTES = (("html", HTML_URL, html_article_text), ("tex", TEX_URL, tarball_text))


def fetch_full_text(version, client):
    """The version's text from arXiv HTML, else from its TeX source."""
    reasons = []
    for route, template, extract in TEXT_ROUTES:
        url = template.format(version=version)
        try:
            return FullText(extract(client.get(url)), url, route)
        except SourceUnavailable as unavailable:
            reasons.append(f"{route}: {unavailable}")
    raise FullTextUnavailable("no eligible full text (" + "; ".join(reasons) + ")")


def store_full_text(papers_dir, candidate, verified, full_text):
    """Cache the text as papers/<version>.txt beside its source and credit manifest."""
    papers_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source_id": candidate["source_id"], "licensed_version": verified.version,
        "route": full_text.route, "source_url": full_text.url, "licence_url": candidate["licence"],
        "credit": {"title": candidate.get("title", ""), "authors": candidate.get("authors", "")},
        "text_sha256": sha256(full_text.text.encode("utf-8")).hexdigest(),
        "verification": asdict(verified),
    }
    atomic_write(papers_dir / f"{verified.version}.manifest.json",
                 json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    atomic_write(papers_dir / f"{verified.version}.txt", full_text.text)


def gather_sources(candidate, config, papers_dir, client):
    require_source_facts(candidate)
    verified = verified_or_none(candidate, config, client)
    if verified is None:
        return source_bundle(dict(candidate, licensed_version=""), config, papers_dir)
    versioned = dict(candidate, licensed_version=verified.version)
    try:
        full_text = fetch_full_text(verified.version, client)
        store_full_text(papers_dir, versioned, verified, full_text)
    except FullTextUnavailable as unavailable:
        LOG.warning("arXiv:%s: abstract-bound (%s)", candidate["source_id"], unavailable)
    else:
        LOG.info("arXiv:%s: full text of %s from the %s route", candidate["source_id"],
                 verified.version, full_text.route)
    return source_bundle(versioned, config, papers_dir)


def fetch_sources(candidate, config, papers_dir, fetch, sleep):
    """Prepare one candidate's source: resolve the version, cache the text, return the bundle."""
    client = SourceClient(fetch, sleep, request_delay(config))
    return gather_sources(candidate, config, papers_dir, client)


def read_candidate_rows(path):
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream, delimiter="\t", strict=True)
        rows = list(reader)
        columns = reader.fieldnames
    if columns != list(COLUMNS) or any(None in row or None in row.values() for row in rows):
        raise ValueError(f"{path}: not a candidate table")
    return rows


def write_licensed_versions(path, rows, bundles):
    versions = {card_id: bundle.licence_evidence["licensed_version"]
                for card_id, bundle in bundles.items()}
    updated = [dict(row, licensed_version=versions.get(row["id"], row["licensed_version"]))
               for row in rows]
    buffer = io.StringIO()
    writer = tsv_writer(buffer)
    writer.writeheader()
    writer.writerows(updated)
    atomic_write(path, buffer.getvalue())


def selected_rows(rows, drafts):
    return [row for row in rows
            if row["shortlist"] and not first_attempt_recorded(drafts, row["id"])]


def prepare_sources(selected, config, papers_dir, client):
    """Yield (card id, bundle); a record with invalid required metadata is logged and left out."""
    for row in selected:
        try:
            bundle = gather_sources(row, config, papers_dir, client)
        except ServerBusy:
            raise
        except (ValueError, OSError) as failure:
            LOG.error("%s: pre-check failure (%s)", row["id"], failure)
        else:
            yield row["id"], bundle


def summary_line(bundles, failed):
    full = sum(bundle.mode == "full-text" for bundle in bundles.values())
    return f"sources: {full} full-text, {len(bundles) - full} abstract-bound, {failed} failed"


def source_config(tables):
    """The harvest table (endpoint, client, contact, delay) plus the draft table's input policy."""
    return {**tables["harvest"], "input": tables["draft"]["input"]}


def load_source_config(path):
    with path.open("rb") as stream:
        return source_config(tomllib.load(stream))


def sources_main(argv, config=None, fetch=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--candidates", type=Path, default=Path("candidates/pla.tsv"))
    parser.add_argument("--root", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    try:
        config = load_source_config(args.config) if config is None else config
        fetch = urlopen_fetch(config) if fetch is None else fetch
        rows = read_candidate_rows(args.candidates)
        selected = selected_rows(rows, args.root / "drafts")
        client = SourceClient(fetch, sleep, request_delay(config))
        bundles = {}
        try:
            for card_id, bundle in prepare_sources(selected, config, args.root / "papers", client):
                bundles[card_id] = bundle
        finally:  # A run that stops early keeps the versions it resolved.
            if bundles:
                write_licensed_versions(args.candidates, rows, bundles)
    except (OSError, ValueError, KeyError) as error:
        print(f"sources: {error}", file=sys.stderr)
        return 2
    failed = len(selected) - len(bundles)
    print(summary_line(bundles, failed))
    return int(bool(failed))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(sources_main(sys.argv[1:]))
