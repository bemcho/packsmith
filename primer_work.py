"""The five Primer topics, the classic works that may explain them, and the evidence each work gives.

An imported helper: it prints nothing. A work's facts are read from its Wikidata item by script, never
by a model. Its evidence is either public-domain text that somebody verified and recorded, or else
only what Wikidata states.
"""

from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import json
import logging
import re
from urllib.parse import urlsplit

from harvest import ServerBusy
from retraction import is_date
from sources import NotFound, SourceBundle, SourceUnavailable
from wikidata import WIKIDATA, item_page, items, listed_notices


LOG = logging.getLogger(__name__)

PRIMER_FIELD = "PLA"
PUBLIC_DOMAIN, FACTS_ONLY = "public-domain", "facts-only"
FACTS_LICENCE = "CC0"
WORK_LICENCE = "PD-old"  # V3 pipeline 9.1: a work in the public domain by age


@dataclass(frozen=True)
class Topic:
    """One place of the full set: a classic on a question related to a Founding card."""
    primer_of: str
    founding_name: str  # never to be mentioned in the Primer
    question: str
    tag: str
    searches: tuple[str, ...]


# The full set (M15 Task 14). No Primer is signed until each of these topics has a passing one.
# A search must match every word, and an item's author is often only a statement that no search reads,
# so each topic is also searched by a work's title alone.
TOPICS = (
    Topic("PLA-1a", "The Count", "Kelvin's tide-predicting machine", "deep-survey",
          ("tide predicter Thomson", "tide-predicting machine Kelvin", "tide gauge tidal harmonic analyser")),
    Topic("PLA-1b", "Salvage Raising", "Halley's diving bell", "recovery",
          ("art of living under water diving Halley", "diving bell Halley", "art of living under water")),
    Topic("PLA-1c", "Storm Sealing", "Aitken on dust in the air", "climate",
          ("dust fogs clouds Aitken", "dust particles in the atmosphere Aitken", "on dust fogs and clouds")),
    Topic("PLA-2a", "Tide Harvest", "Dalton on mixed gases", "climate",
          ("mixed gases Dalton", "constitution of mixed gases")),
    Topic("PLA-2b", "Storm Hold", "Franklin's lightning rod", "weather",
          ("experiments observations electricity Franklin", "lightning rod electric fluid Franklin",
           "experiments and observations on electricity")),
)

# Wikidata properties.
TITLE, AUTHOR, AUTHOR_NAME, PUBLISHED, PUBLISHED_IN, PUBLISHER, DOI_PROPERTY, DIED = (
    "P1476", "P50", "P2093", "P577", "P1433", "P123", "P356", "P570")
VENUES = (PUBLISHED_IN, PUBLISHER)  # a book is published in nothing, so its publisher is its venue
EXPLAINING = {"P921": "main subject", "P1269": "facet of", "P2283": "uses", "P366": "has use",
              "P828": "has cause", "P1542": "has effect"}

# A card's text has at least four sentences (bands.ron `text`: known 1, found 2, matters 1), and each
# must rest on the evidence, so fewer explaining facts cannot carry a truthful explanation.
MIN_EXPLAINING_FACTS = 4
# Old enough for `PD-old` wherever the game ships: both terms must have run out.
YEARS_AFTER_PUBLICATION = 95
YEARS_AFTER_DEATH = 70


class UnusableWork(ValueError):
    """The item cannot be a Primer's work; the message is the reason."""


class InsufficientEvidence(ValueError):
    """The permitted evidence cannot support a truthful explanation yet, so nothing may be drafted."""


class RecordedSourcesInvalid(ValueError):
    """The table of recorded sources is unusable; the message names the entry."""


class VerifiedTextUnreadable(SourceUnavailable):
    """The server did not give the verified text, which says nothing about the work."""


class MaterialUnavailable(Exception):
    """There is no verified public-domain text to use; the message is the recorded reason."""


# --- The recorded public-domain sources.

@dataclass(frozen=True)
class RecordedSource:
    """A scan that somebody found; its text may be read only once `verified_on` is set."""
    work: str
    page_url: str
    text_url: str
    licence: str | None
    basis: str | None
    verified_on: str | None
    text_sha256: str | None

    @property
    def is_complete(self):
        return (all(isinstance(text, str) and text.strip() for text in (self.work, self.basis))
                and self.licence == WORK_LICENCE and is_date(self.verified_on)
                and re.fullmatch(r"[0-9a-f]{64}", self.text_sha256 or "") is not None)


def is_https(url):
    return isinstance(url, str) and urlsplit(url).scheme == "https" and bool(urlsplit(url).hostname)


def read_recorded_sources(path):
    """The recorded sources by Wikidata id; a half-recorded verification is refused, never ignored."""
    sources = {}
    for item_id, record in json.loads(path.read_text(encoding="utf-8")).items():
        try:
            source = RecordedSource(**record)
        except TypeError as error:
            raise RecordedSourcesInvalid(f"{path.name}: {item_id} does not have exactly the agreed keys") from error
        if not is_https(source.page_url) or not is_https(source.text_url):
            raise RecordedSourcesInvalid(f"{path.name}: {item_id} needs https addresses")
        if source.verified_on is not None and not source.is_complete:
            raise RecordedSourcesInvalid(f"{path.name}: {item_id} has an incomplete verification")
        sources[item_id] = source
    return sources


# --- The works.

@dataclass(frozen=True)
class PrimerWork:
    """One classic work with everything a Primer may say about it, all of it read by script."""
    topic: Topic
    item_id: str
    title: str
    authors: tuple[str, ...]
    year: int
    venue: str
    doi: str
    facts: tuple[str, ...]
    age_basis: str
    looked_up_on: str
    source: RecordedSource | None

    @property
    def card_id(self):
        return f"primer:{self.item_id}"


def read_works(topic, item_ids, sources, fetch, today):
    """The usable works among these items, in their order; the others are logged and left out."""
    found = items(item_ids, fetch)
    related = items(related_ids(found.values()), fetch)
    works = []
    for item in found.values():
        try:
            works.append(read_work(topic, item, related, sources.get(item.item_id), today))
        except UnusableWork as reason:
            LOG.info("%s: %s left out (%s)", topic.primer_of, item.item_id, reason)
    return works


def related_ids(found):
    return [item_id for item in found for prop in (AUTHOR, *VENUES, *EXPLAINING) for item_id in item.values(prop)]


def read_work(topic, item, related, source, today):
    if listed_notices(item):
        raise UnusableWork("Wikidata lists a correction or retraction")
    year = min(item.values(PUBLISHED), default=None)
    title = next(iter(item.values(TITLE)), "")
    venue = next((related[venue].label for prop in VENUES for venue in item.values(prop)
                  if venue in related and related[venue].label), "")
    if not title or year is None or not venue:
        raise UnusableWork("title, year or venue is missing")
    authors = ordered_authors(item, related)
    return PrimerWork(
        topic, item.item_id, title, tuple(name for name, _ in authors), year, venue,
        next(iter(item.values(DOI_PROPERTY)), ""), explaining_facts(item, related),
        age_basis(year, authors, date.fromisoformat(today).year), today, source)


def ordered_authors(item, related):
    """(name, year of death or None) for every author, in the published order."""
    if AUTHOR_NAME in item.statements:
        raise UnusableWork("an author has no item, so no recorded death")
    statements = item.statements.get(AUTHOR, ())
    if all(statement.ordinal is not None for statement in statements):
        statements = sorted(statements, key=lambda statement: statement.ordinal)
    people = [related.get(statement.value) for statement in statements]
    # The candidate table joins the names with "; ".
    if not people or any(person is None or not person.label or ";" in person.label for person in people):
        raise UnusableWork("the authors are missing or unreadable")
    return [(person.label, min(person.values(DIED), default=None)) for person in people]


def age_basis(published, authors, this_year):
    """Why the work is in the public domain by age, or UnusableWork when its record does not show it."""
    if published + YEARS_AFTER_PUBLICATION >= this_year:
        raise UnusableWork("published too recently to be in the public domain by age")
    if any(died is None or died + YEARS_AFTER_DEATH >= this_year for _, died in authors):
        raise UnusableWork("an author's death is too recent or not recorded")
    deaths = ", ".join(f"{name} died in {died}" for name, died in authors)
    return (f"Published in {published}; {deaths} (Wikidata). More than {YEARS_AFTER_PUBLICATION} years since "
            f"publication and {YEARS_AFTER_DEATH} since each death.")


def explaining_facts(item, related):
    """What the item states about each of its subjects, as far as the subject is itself described."""
    relations = {}  # a subject that the item states twice is still one fact
    for prop, name in EXPLAINING.items():
        for subject in item.values(prop):
            relations.setdefault(subject, name)
    described = [(name, related[subject]) for subject, name in relations.items() if subject in related]
    return tuple(f"{name}: {subject.label} ({subject.description})" for name, subject in described
                 if subject.label and subject.description)


PRIMER_COLUMNS = ("id", "source", "source_id", "title", "authors", "author_count", "byline", "year", "venue",
                  "doi", "licence", "fields", "tags", "abstract", "primer_of")


def work_row(work):
    """The work's row of `candidates/primers.tsv`, with which `packsmith check` compares the card (M15-D6)."""
    return {"id": work.card_id, "source": WIKIDATA, "source_id": work.item_id, "title": work.title,
            "authors": "; ".join(work.authors), "author_count": str(len(work.authors)), "byline": "",
            "year": str(work.year), "venue": work.venue, "doi": work.doi, "licence": "", "fields": PRIMER_FIELD,
            "tags": work.topic.tag, "abstract": "", "primer_of": work.topic.primer_of}


# --- The evidence.

@dataclass(frozen=True)
class SupportedWork:
    """A work that may be drafted, with the one bundle that its card will rest on."""
    work: PrimerWork
    bundle: SourceBundle

    @property
    def lost_its_verified_text(self):
        source = self.work.source
        return self.bundle.mode == FACTS_ONLY and source is not None and source.verified_on is not None


def supported_works(works, fetch):
    """The works whose evidence suffices. A thin one is left out and logged only, so better evidence can bring it back.

    One that lost its verified text but has enough facts is still offered, with a warning: its text may
    only need a new address.
    """
    supported = []
    for work in works:
        try:
            entry = SupportedWork(work, primer_bundle(work, fetch))
        except InsufficientEvidence as reason:
            LOG.info("%s: %s left out for now (%s)", work.topic.primer_of, work.item_id, reason)
            continue
        if entry.lost_its_verified_text:
            LOG.warning("%s: %s falls back to Wikidata facts alone (%s)", work.topic.primer_of, work.item_id,
                        entry.bundle.licence_evidence["fallback"])
        supported.append(entry)
    return supported


def primer_bundle(work, fetch):
    """The one bundle that both models see: verified public-domain text, else Wikidata's facts alone.

    Raises `InsufficientEvidence` when neither can carry an explanation. A server that does not give
    the verified text is neither: it raises `VerifiedTextUnreadable`.
    """
    try:
        text = verified_text(work, fetch)
    except MaterialUnavailable as unavailable:
        return facts_bundle(work, str(unavailable))
    evidence = {**asdict(work.source), "age_basis": work.age_basis, "looked_up_on": work.looked_up_on}
    return SourceBundle("primer", PUBLIC_DOMAIN, work.item_id,
                        (work.source.page_url, work.source.text_url, item_page(work.item_id)), WORK_LICENCE,
                        evidence, credited_facts(work), FACTS_LICENCE, text, None)


def verified_text(work, fetch):
    """The text at the recorded address, exactly as it was verified.

    Any other reply may be a maintenance page, so only the server's own "not here" counts as no material.
    """
    source = work.source
    if source is None:
        raise MaterialUnavailable("no public-domain source is recorded")
    if source.verified_on is None:
        raise MaterialUnavailable("the recorded scan is not verified")
    try:
        raw = fetch(source.text_url)
    except NotFound as gone:
        raise MaterialUnavailable("the verified text is no longer at its address") from gone
    except (SourceUnavailable, ServerBusy) as outage:
        raise unreadable_text(work, str(outage)) from outage
    if sha256(raw).hexdigest() != source.text_sha256:
        raise unreadable_text(work, f"{source.text_url} gave another text than the verified one")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RecordedSourcesInvalid(f"{work.item_id}: the text recorded for it is not UTF-8; verify and record "
                                     "a UTF-8 text") from error


def unreadable_text(work, reason):
    return VerifiedTextUnreadable(
        f"{work.card_id}: its verified text could not be read ({reason}); no work was judged. Run primers.py again "
        "later, or verify and record the text again if it has moved or changed for good")


def facts_bundle(work, fallback):
    if len(work.facts) < MIN_EXPLAINING_FACTS:
        raise InsufficientEvidence(f"insufficient evidence: {fallback}, and Wikidata gives {len(work.facts)} "
                                   f"explaining fact(s) of the {MIN_EXPLAINING_FACTS} needed")
    evidence = {"age_basis": work.age_basis, "looked_up_on": work.looked_up_on, "fallback": fallback}
    text = "\n".join(f"Fact {number}. {fact}" for number, fact in enumerate(work.facts, 1))
    return SourceBundle("primer", FACTS_ONLY, work.item_id, (item_page(work.item_id),), FACTS_LICENCE,
                        evidence, credited_facts(work), FACTS_LICENCE, text, None)


def credited_facts(work):
    return {"title": work.title, "authors": list(work.authors), "author_count": len(work.authors),
            "year": work.year, "venue": work.venue, "facts": list(work.facts),
            "notices": "Wikidata lists no correction or retraction of this work.",
            "credit": f"{WIKIDATA} item {work.item_id} (CC0 1.0)"}
