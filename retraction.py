"""Look up from scripts alone whether a source was corrected, doubted, retracted or withdrawn.

An imported helper: `retraction(candidate, fetch, today)` returns a `RetractionResult` and prints
nothing; the calling script reports. `fetch(url)` returns the response body (bytes or text) or
raises; pass `SourceClient.get` to get the workshop's pacing and retries.
"""

from argparse import ArgumentTypeError
from dataclasses import dataclass
from http.client import HTTPException
import json
import re
from urllib.parse import quote, urlencode

from draft import contains_secret, secrets
from harvest import iso_date
from sources import ARXIV_ID, NotFound, SourceUnavailable


CROSSREF_WORKS = "https://api.crossref.org/works"
NOTICE_ROWS_PER_PAGE = 100
ARXIV_SOURCE = "arXiv"
DOI_PREFIXES = ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                "http://dx.doi.org/", "doi:")
DOI = re.compile(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f]+")
NOTICE_TYPE = re.compile(r"[a-z][a-z_]{0,39}")

# Safe, fixed reasons: remote text is never copied into an error.
NO_RECORD = "no source or venue record to look up"
INVALID_DOI = "the DOI is not usable"
INVALID_ARXIV_RECORD = "the arXiv id or withdrawn flag is not usable"
NOT_HELD = "Crossref does not hold this DOI"
FETCH_FAILED = "Crossref lookup failed"
MALFORMED = "Crossref reply is malformed"
OTHER_WORK = "Crossref reply names another work"
INCOMPLETE = "Crossref notice list is incomplete"
DISAGREEMENT = "Crossref lookups disagree"
UNSAFE = "lookup result is not safe to keep"
# Crossref is at fault, not the source: such a look-up says nothing about the card.
NO_ANSWER = frozenset({FETCH_FAILED, MALFORMED, OTHER_WORK, INCOMPLETE})


class LookupFailed(Exception):
    """One look-up could not be completed; the message is the safe reason."""


@dataclass(frozen=True)
class Lookup:
    evidence: tuple[str, ...] = ()
    notices: frozenset[str] = frozenset()
    error: str | None = None


@dataclass(frozen=True)
class RetractionResult:
    clean: bool
    date: str | None
    notices: tuple[str, ...]
    evidence: tuple[str, ...]
    error: str | None

    @property
    def unanswered(self):
        """True when Crossref gave no usable answer; a notice that was seen is an answer."""
        return not self.notices and self.error in NO_ANSWER

    def to_dict(self):
        return {"clean": self.clean, "date": self.date, "notices": list(self.notices),
                "evidence": list(self.evidence), "error": self.error}


WITHHELD = RetractionResult(False, None, (), (), UNSAFE)  # replaces a result holding secret-shaped text


def is_date(text):
    """True for a real calendar date written YYYY-MM-DD; the rule is harvest's `iso_date`."""
    if not isinstance(text, str):  # iso_date takes the text argparse gives it, always a str
        return False
    try:
        iso_date(text)
    except ArgumentTypeError:
        return False
    return True


def normalize_doi(value):
    """The DOI in lower case without a resolver prefix, or None when it is not a DOI."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    for prefix in DOI_PREFIXES:
        text = text.removeprefix(prefix)
    return text if DOI.fullmatch(text) else None


def works_url(doi):
    return f"{CROSSREF_WORKS}/{quote(doi, safe='/')}"


def updates_url(doi):
    query = urlencode({"filter": f"updates:{doi}", "rows": NOTICE_ROWS_PER_PAGE})
    return f"{CROSSREF_WORKS}?{query}"


def notice(kind, notice_doi):
    """`<type>:<DOI>` for one Crossref notice; the type is lower-cased with `_` for `-` and spaces."""
    if isinstance(kind, str):
        kind = kind.strip().lower().replace("-", "_").replace(" ", "_")
    notice_doi = normalize_doi(notice_doi)
    if not isinstance(kind, str) or not NOTICE_TYPE.fullmatch(kind) or notice_doi is None:
        raise LookupFailed(MALFORMED)
    return f"{kind}:{notice_doi}"


def fetch_message(fetch, url):
    """The `message` object of a successful Crossref reply."""
    try:
        raw = fetch(url)
    except (SourceUnavailable, OSError, HTTPException) as error:
        raise LookupFailed(FETCH_FAILED) from error
    try:
        reply = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise LookupFailed(MALFORMED) from error
    if (not isinstance(reply, dict) or reply.get("status") != "ok"
            or not isinstance(reply.get("message"), dict)):
        raise LookupFailed(MALFORMED)
    return reply["message"]


def entries(value):
    """A Crossref list of objects; an absent list is empty."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise LookupFailed(MALFORMED)
    return value


def fetch_work(doi, fetch):
    """The DOI's own record; only here does "not found" say something about the DOI."""
    try:
        return fetch_message(fetch, works_url(doi))
    except LookupFailed as failed:
        if isinstance(failed.__cause__, NotFound):
            raise LookupFailed(NOT_HELD) from failed
        raise


def forward_notices(doi, fetch):
    """Notices the work itself lists in `updated-by`."""
    message = fetch_work(doi, fetch)
    if normalize_doi(message.get("DOI")) != doi:
        raise LookupFailed(OTHER_WORK)
    return frozenset(notice(entry.get("type"), entry.get("DOI"))
                     for entry in entries(message.get("updated-by")))


def updates_this_work(item, doi):
    return [update for update in entries(item.get("update-to"))
            if normalize_doi(update.get("DOI")) == doi]


def reverse_notices(doi, fetch):
    """Notices found by asking Crossref for every work that updates this one."""
    message = fetch_message(fetch, updates_url(doi))
    items, total = message.get("items"), message.get("total-results")
    if not isinstance(items, list) or type(total) is not int or total != len(items):
        raise LookupFailed(INCOMPLETE)
    found = set()
    for item in entries(items):
        updates = updates_this_work(item, doi)
        if not updates:
            raise LookupFailed(OTHER_WORK)
        found.update(notice(update.get("type"), item.get("DOI")) for update in updates)
    return frozenset(found)


def attempted(look_up, doi, fetch):
    """(notices, None) when the look-up completes, else (None, reason)."""
    try:
        return look_up(doi, fetch), None
    except LookupFailed as failed:
        return None, str(failed)


def crossref_lookup(doi, fetch):
    """Both Crossref views, always both attempted; they must agree on the notices.

    The reverse view's error comes first, so `NOT_HELD` is reported only while Crossref answers.
    """
    forward, forward_error = attempted(forward_notices, doi, fetch)
    reverse, reverse_error = attempted(reverse_notices, doi, fetch)
    seen = (forward or frozenset()) | (reverse or frozenset())
    if forward is None or reverse is None:
        return Lookup(notices=seen, error=reverse_error or forward_error)
    if forward != reverse:
        return Lookup(notices=seen, error=DISAGREEMENT)
    return Lookup(evidence=(f"crossref:works/{doi}", f"crossref:works?filter=updates:{doi}"),
                  notices=forward)


def arxiv_lookup(candidate):
    """The harvested arXiv withdrawn flag, the only arXiv signal without a Crossref DOI."""
    source_id, flag = candidate.get("source_id", ""), candidate.get("withdrawn")
    if (not isinstance(source_id, str) or not ARXIV_ID.fullmatch(source_id)
            or flag not in ("yes", "no")):
        return Lookup(error=INVALID_ARXIV_RECORD)
    evidence = (f"arxiv:{source_id}:withdrawn={flag}",)
    withdrawn = frozenset({f"withdrawal:arxiv:{source_id}"}) if flag == "yes" else frozenset()
    return Lookup(evidence, withdrawn)


def doi_lookup(candidate, fetch):
    doi = normalize_doi(candidate["doi"])
    if doi is None:
        return Lookup(error=INVALID_DOI)
    return crossref_lookup(doi, fetch)


def record_lookups(candidate, fetch):
    """Every look-up that applies to this record; an arXiv record or a DOI is needed."""
    lookups = []
    if candidate.get("source") == ARXIV_SOURCE:
        lookups.append(arxiv_lookup(candidate))
    if candidate.get("doi"):
        lookups.append(doi_lookup(candidate, fetch))
    return lookups or [Lookup(error=NO_RECORD)]


def combined(lookups, today):
    """Clean only with evidence, no notice and no error; the date is never set otherwise."""
    notices = sorted(set().union(*(lookup.notices for lookup in lookups)))
    evidence = tuple(item for lookup in lookups for item in lookup.evidence)
    errors = [lookup.error for lookup in lookups if lookup.error]
    clean = bool(evidence) and not notices and not errors
    return RetractionResult(clean, today if clean else None, tuple(notices), evidence,
                            errors[0] if errors else None)


def retraction(candidate, fetch, today):
    """Look the candidate up; `today` (YYYY-MM-DD) is recorded only for a clean look-up."""
    if not is_date(today):
        raise ValueError("today must be a calendar date written YYYY-MM-DD")
    result = combined(record_lookups(candidate, fetch), today)
    sensitive = secrets({})
    if any(contains_secret(text, sensitive) for text in (*result.notices, *result.evidence)):
        return WITHHELD
    return result
