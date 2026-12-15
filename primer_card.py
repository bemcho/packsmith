"""The Primer card: the answer a model may give, the facts it may not invent, and the card's text.

An imported helper: it prints nothing. `PRIMER_CARD` plugs these rules into the attempts, the rewrite
and the checks that all cards share.
"""

from pathlib import Path
import re

from approval import passed_finding
from curation_files import read_text
from draft import (
    CardForm, authors_from, byline, decode_answer, read_attempt, ron_list, ron_str, terms_ron,
    validate_evidence_rows,
)
from primer_work import PRIMER_FIELD, PUBLIC_DOMAIN, TOPICS, WORK_LICENCE
from sources import load_bundle
from wikidata import ITEM_ID, WIKIDATA


ROOT = Path(__file__).resolve().parent
PROMPT_PATH = ROOT / "prompts/primer_v1.md"
FICTIONAL_NAMES_PATH = ROOT / "tables/fictional_names.txt"
PUBLIC_DOMAIN_MARK = "https://creativecommons.org/publicdomain/mark/1.0/"
TEXT_FIELDS = ("known", "found", "matters")
ANSWER_KEYS = {"part_a", "part_b", "part_d", "part_e"}
# "One" is left out: it is mostly a pronoun or an article.
NUMBER_WORDS = ("two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety "
                "dozen hundred thousand million billion").split()
NUMBER = re.compile(rf"[0-9]+(?:[.,][0-9]+)*|\b(?:{'|'.join(NUMBER_WORDS)})(?=s?\b)", re.I)
MIN_QUOTE_WORDS = 3  # a shorter quote stands in almost any evidence, so it proves nothing
FOUNDING_ID = re.compile(r"\b(?:ENG|MAT|PHY|COM|BIO|PLA)-[0-9][a-z]\b", re.I)
WORLD = re.compile(r"\b(?:Aetherfall|Hearthkeel|Ironcrown|Tidewardens?|Founding cards?)\b", re.I)


# --- The answer.

def parse_primer_answer(text, card_id):
    """The model's parts A, B, D and E; a tag, a use, a bridge or any other part is refused."""
    answer = decode_answer(text)
    if not isinstance(answer, dict) or set(answer) != ANSWER_KEYS:
        raise ValueError(f"{card_id}: expected exactly parts A, B, D and E")
    prose, rows, game, flags = (answer[key] for key in sorted(ANSWER_KEYS))
    if set(prose) != {*TEXT_FIELDS, "terms"} or not all(is_text(prose[field]) for field in TEXT_FIELDS):
        raise ValueError(f"{card_id}: part A needs known, found, matters and terms")
    terms_ron(prose["terms"])
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{card_id}: part B needs evidence rows")
    validate_evidence_rows(rows)
    if set(game) != {"name"} or not is_text(game["name"]):
        raise ValueError(f"{card_id}: part D needs the name alone")
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError(f"{card_id}: part E needs a list of texts")
    return answer


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


# --- The fact guard: what a script can prove wrong before the independent check is paid for.

def primer_findings(candidate, answer, bundle):
    return (*mention_findings(candidate, answer), *evidence_findings(answer, bundle))


def joined(text):
    return " ".join(text.split())


def shipped_texts(answer):
    prose = answer["part_a"]
    return [*(prose[field] for field in TEXT_FIELDS), *(text for term in prose["terms"] for text in term),
            answer["part_d"]["name"]]


def mention_of(name, text):
    """The words of the text that are this name, or None.

    Case matters: "the count" and "still air" are ordinary words, "The Count" is a name. Only a leading
    article may change its case, because inside a sentence it is "the Count".
    """
    pattern = re.escape(name)
    if name.startswith("The "):
        pattern = "[Tt]" + pattern[1:]
    found = re.search(rf"\b{pattern}\b", text)
    return found and found[0]


def mention_findings(candidate, answer):
    """A Primer is a classic on a related question: it never names its Founding card or the world's craft."""
    text = "\n".join(map(joined, shipped_texts(answer)))
    own_name = topic_of(candidate).founding_name
    # Every finding quotes the words, because the rewrite is told nothing else about them.
    own_mentions = filter(None, [mention_of(own_name, text)])
    findings = [f"the text names the Founding card it stands beside: {mention!r}"
                for mention in (*own_mentions, *dict.fromkeys(FOUNDING_ID.findall(text)))]
    other_names = (name for name in read_text(FICTIONAL_NAMES_PATH).splitlines() if name and name != own_name)
    findings += [f"the text uses the fictional name {mention!r}" for name in other_names
                 if (mention := mention_of(name, text))]
    if world := WORLD.search(text):
        findings.append(f"the text mentions the world of the game ({world[0]})")
    return findings


def record_text(bundle):
    """What the script read from the work's record, which is all that facts-only evidence holds."""
    facts = bundle.metadata
    return joined(" ".join((*facts["facts"], facts["title"], *facts["authors"], str(facts["year"]), facts["venue"])))


def numbers_in(text):
    """The numbers in digits or words, each once and in order; "Hundreds" counts as "hundred"."""
    return dict.fromkeys(number.lower() for number in NUMBER.findall(text))


def evidence_numbers(bundle):
    """The numbers a Primer may use; the script's own "Fact 3." labels are not among them."""
    work_text = bundle.text if bundle.mode == PUBLIC_DOMAIN else ""
    return numbers_in(f"{work_text} {record_text(bundle)}")


def is_quoted(quote, evidence):
    """True when these are enough whole words that stand together in the evidence."""
    words = joined(quote)
    return (len(words.split()) >= MIN_QUOTE_WORDS
            and re.search(rf"(?<!\w){re.escape(words)}(?!\w)", evidence) is not None)


def evidence_findings(answer, bundle):
    evidence = f"{joined(bundle.text)} {record_text(bundle)}"
    findings = [f"the quote for {row['sentence']!r} is not in the evidence as {MIN_QUOTE_WORDS} or more whole words"
                for row in answer["part_b"] if not is_quoted(row["quote"], evidence)]
    if unproved := unproved_text(answer):
        findings.append(f"no evidence row for this text: {unproved}")
    given = evidence_numbers(bundle)
    used = numbers_in("\n".join(shipped_texts(answer)))
    findings += [f"invented fact: the number {number} is not in the evidence" for number in used
                 if number not in given]
    return findings


def unproved_text(answer):
    """What is left of the explanation once every sentence that has an evidence row is taken out."""
    rest = "\n".join(joined(answer["part_a"][field]) for field in TEXT_FIELDS)
    sentences = {joined(row["sentence"]) for row in answer["part_b"]} - {""}
    for sentence in sorted(sentences, key=len, reverse=True):
        rest = rest.replace(sentence, "")
    return joined(rest)


# --- The card.

def topic_of(candidate):
    return next(topic for topic in TOPICS if topic.primer_of == candidate["primer_of"])


def validate_primer_row(candidate, card_id):
    known_topics = {topic.primer_of: topic.tag for topic in TOPICS}
    if (card_id != f"primer:{candidate['source_id']}" or not ITEM_ID.fullmatch(candidate["source_id"])
            or candidate["source"] != WIKIDATA or candidate["fields"] != PRIMER_FIELD
            or known_topics.get(candidate["primer_of"]) != candidate["tags"]):
        raise ValueError(f"{card_id}: invalid Primer row")


def primer_card(candidate, answer, model, today, *, bundle):
    """The card text: everything but the explanation and the name is the script's own."""
    authors, count = authors_from(candidate)
    prose = answer["part_a"]
    credit = f'{byline(authors, count)}, "{candidate["title"]}" ({candidate["year"]}). Facts from Wikidata (CC0 1.0).'
    return f"""#![enable(implicit_some)]
(
    id: {ron_str(candidate['id'])},
    rev: 1,
    kind: Real,
    fixed: false,
    retired: false,
    real: Some((
        title: {ron_str(candidate['title'])},
        authors: {ron_list(ron_str(author) for author in authors[:3])},
        author_count: {count},
        byline: None,
        year: {int(candidate['year'])},
        venue: {ron_str(candidate['venue'])},
        status: Established,
        source_url: {ron_str(bundle.source_urls[0])},
        doi: None,
        known: {ron_str(prose['known'])},
        found: {ron_str(prose['found'])},
        matters: {ron_str(prose['matters'])},
        terms: {terms_ron(prose['terms'])},
        abstract_text: None,
    )),
    game: Some((
        name: {ron_str(answer['part_d']['name'])},
        field: {candidate['fields']},
        tier: 1,
        tags: [{ron_str(candidate['tags'])}],
        needs: [],
        join: None,
        uses: [],
        pattern: None,
        primer_of: Some({ron_str(candidate['primer_of'])}),
    )),
    prov: (
        source: {ron_str(WIKIDATA)},
        source_id: {ron_str(candidate['source_id'])},
        facts_from: {ron_str(WIKIDATA)},
        licence: {ron_str(WORK_LICENCE)},
        licence_url: {ron_str(PUBLIC_DOMAIN_MARK)},
        paper_licence_url: None,
        licence_seen_on: {ron_str(today)},
        licence_seen_by: Tool,
        abstract_ok: true,
        attribution: {ron_str(credit)},
        drafted_by: {ron_str(model)},
        reviewed_by: "",
        reviewed_on: "",
        retraction_checked_on: "",
    ),
)
"""


def recorded_bundle(candidate, config, root):
    """The saved bundle of the first attempt: a rewrite never looks for other evidence."""
    first = read_attempt(root / "drafts", candidate["id"], 1)
    return load_bundle(root / "source-bundles", first.bundle_digest)


PRIMER_CARD = CardForm(PROMPT_PATH, validate_primer_row, recorded_bundle, parse_primer_answer, primer_card,
                       primer_findings)


# --- The findings that the script proves itself.

def primer_script_findings(bundle):
    """Findings 5, 6, 14-16 and 24 of a Primer, which has no abstract, DOI or uses."""
    return [
        passed_finding(5, "Year, venue and status are rendered by script from the Wikidata item; a Primer has no DOI."),
        passed_finding(6, f"The free link is {bundle.source_urls[0]}."),
        passed_finding(14, f"Wikidata facts are {bundle.metadata_licence}; the work is {WORK_LICENCE} by the basis "
                           f"recorded in bundle {bundle.digest}."),
        {"number": 15, "status": "not-applicable", "reason": "A Primer has no abstract."},
        passed_finding(16, "The credit line is rendered by script from the item's authors, title and year."),
        passed_finding(24, "A Primer has tier 1 and no uses, so it counts in none of the field's ratios."),
    ]
