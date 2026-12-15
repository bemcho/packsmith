"""Draft one Primer for each of the five Planetary topics, check them, and sign all five together.

`python3 primers.py` finds classic works for each topic in Wikidata and has the model choose among
them; every fact of a card comes from the work's Wikidata item. A work is offered only with verified
public-domain text or enough Wikidata facts. The chosen one is drafted, then goes through the
retraction look-up, the mechanical check and the independent check, with one rewrite at most. Passing
Primers wait unsigned in `cards-src/PLA/pending/` until all five topics have one; only then are they
signed, all together.
"""

import argparse
from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path
import sys

from attempts import card_stem, first_attempt_recorded
from check import read_card
from curation_files import DISCARD, write_table
from curation_run import CurationRun, Services, only_run
from draft import data_use_confirmed, decode_answer, read_attempt, run_attempt
import measures
from one_rewrite import CurationError, DraftUnavailable
from primer_card import PRIMER_CARD, primer_script_findings
from primer_work import (
    FACTS_ONLY, PRIMER_COLUMNS, PRIMER_FIELD, PUBLIC_DOMAIN, TOPICS, Topic, read_recorded_sources, read_works,
    supported_works, work_row,
)
from retraction import item_retraction
from shortlist import CodexModel, ModelUnavailable
from sources import SourceUnavailable, lookup_date
from wikidata import search
from workshop_services import RUN_STOPPED, add_workshop_options, card_services, live_settings, read_config


ROOT = Path(__file__).resolve().parent
CHOICE_PROMPT_PATH = ROOT / "prompts/primer_choice_v1.md"
# What the choosing model is told of a work's evidence; its prompt explains both.
EVIDENCE_LABELS = {PUBLIC_DOMAIN: "verified public-domain text", FACTS_ONLY: "Wikidata facts only"}


class ChoiceUnavailable(CurationError):
    """The model gave no usable choice of works, which says nothing about the works."""


class DataUseUnconfirmed(CurationError):
    """Text outside the accepted risk of H42 waits for the owner's data-use confirmation."""


# --- Choosing works, never facts.

def choice_prompt(topic, supported):
    offered = [{"id": entry.work.item_id, "title": entry.work.title, "authors": list(entry.work.authors),
                "year": entry.work.year, "evidence": EVIDENCE_LABELS[entry.bundle.mode],
                "facts": list(entry.work.facts)} for entry in supported]
    return (CHOICE_PROMPT_PATH.read_text(encoding="utf-8") + f"\n### Topic\n\n{topic.question}\n\n### Works\n\n"
            + json.dumps(offered, ensure_ascii=False, indent=1) + "\n")


def parse_choice(text, offered_ids):
    """The chosen ids, best first; an answer that holds anything else is refused."""
    try:
        answer = decode_answer(text)
        if set(answer) != {"works"} or not isinstance(answer["works"], list):
            raise ValueError
        chosen = tuple(answer["works"])
        if not set(chosen) <= set(offered_ids) or len(set(chosen)) != len(chosen):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as error:
        raise ChoiceUnavailable("the model's choice is not a list of the offered works") from error
    return chosen


# --- The run over the five topics.

@dataclass(frozen=True)
class PrimerServices(Services):
    """The services of every curation, and the two that find a work."""
    fetch: Callable  # (url) -> the reply's bytes
    ask: Callable    # (prompt) -> the choosing model's answer


@dataclass(frozen=True)
class PrimerTally:
    approved: int  # signed Primers only
    pending: int
    short: tuple[Topic, ...]

    def __str__(self):
        return f"primers: {self.approved} approved, {len(self.short)} short"


class PrimerRun(CurationRun):
    """One run: fill each open topic with a passing work, then sign if the whole set is there."""
    form = PRIMER_CARD

    def __init__(self, args, config, open_services, today):
        super().__init__(args, PRIMER_FIELD, config, open_services, today)
        self.recorded_sources = read_recorded_sources(args.sources)

    def execute(self):
        signed_topics = self.signed_topics()
        filled = {topic: self.fill(topic) for topic in TOPICS if topic.primer_of not in signed_topics}
        short = tuple(topic for topic, passed in filled.items() if passed is None)
        passed = [passed for passed in filled.values() if passed is not None]
        if short:
            return PrimerTally(len(signed_topics), len(passed), short)
        self.sign_together(passed, lambda desk: primer_script_findings(desk.bundle))
        return PrimerTally(len(signed_topics) + len(passed), 0, short)

    def signed_topics(self):
        """The topics that need no work; a signed Primer without its row stops the run before it pays for another."""
        topics = {row["id"]: row["primer_of"] for row in self.rows()}
        signed_ids = [read_card(card_path.read_bytes()).card_id for card_path in self.signed_cards(self.field)]
        primer_ids = [card_id for card_id in signed_ids if card_id.startswith("primer:")]
        if lost := [card_id for card_id in primer_ids if card_id not in topics]:
            raise CurationError(f"{', '.join(lost)}: signed, but not in {self.candidates.name}; restore the row")
        return {topics[card_id] for card_id in primer_ids}

    def fill(self, topic):
        """(desk, outcome) of the topic's passing Primer, or None. A run takes up one new work at most."""
        self.archive_discarded(topic)
        card_id = self.open_card(topic)
        if card_id is not None:
            self.resume_draft(topic, card_id)
        elif chosen := self.chosen_works(topic):
            card_id = chosen[0].work.card_id
            self.draft(chosen[0])
        else:
            return None
        return self.settle(self.row(card_id))

    def archive_discarded(self, topic):
        """Finish the moves that an interrupted run left."""
        for row in self.topic_rows(topic):
            if self.is_discarded(row["id"]):
                self.archive(row["id"])

    def open_card(self, topic):
        """The card of the topic's recorded work that is not discarded, or None."""
        return next((row["id"] for row in self.topic_rows(topic) if not self.is_discarded(row["id"])), None)

    def is_discarded(self, card_id):
        final = self.log.final_row(card_id)
        return final is not None and final["outcome"] == DISCARD

    def chosen_works(self, topic):
        """The model's choice, best first, among the supported works that no earlier run has taken up."""
        found = [item_id for words in topic.searches for item_id in search(words, self.services.fetch)]
        untried = [item_id for item_id in found if not self.is_taken_up(item_id)]
        offered = {entry.work.item_id: entry for entry in self.supported_works(topic, untried)}
        if not offered:
            return []
        try:
            answer = self.services.ask(choice_prompt(topic, offered.values()))
            return [offered[item_id] for item_id in parse_choice(answer, offered)]
        except (ModelUnavailable, ChoiceUnavailable) as error:
            raise ChoiceUnavailable(f"{topic.primer_of}: {error}; no work was judged") from error

    def is_taken_up(self, item_id):
        """A work set aside by hand has no row any more, but keeps its draft attempt."""
        card_id = f"primer:{item_id}"
        return any(row["id"] == card_id for row in self.rows()) or first_attempt_recorded(self.drafts, card_id)

    def supported_works(self, topic, item_ids):
        works = read_works(topic, item_ids, self.recorded_sources, self.services.fetch, self.today())
        return supported_works(works, self.services.fetch)

    # --- The first attempt.

    def resume_draft(self, topic, card_id):
        """Draft a recorded choice whose run was stopped before its attempt began."""
        if first_attempt_recorded(self.drafts, card_id):
            self.require_model_run(card_id)
            return
        supported = self.supported_works(topic, [self.row(card_id)["source_id"]])
        if not supported:
            raise CurationError(f"{card_id}: the item is no longer usable or its evidence no longer suffices; "
                                f"remove its row from {self.candidates.name} to choose another work")
        self.draft(supported[0])

    def draft(self, supported):
        """Record the choice and its attempt 1."""
        work, bundle = supported.work, supported.bundle
        if bundle.mode == PUBLIC_DOMAIN and not data_use_confirmed(self.draft_config):
            raise DataUseUnconfirmed(f"{work.card_id}: its public-domain text may be sent to the drafting service "
                                     "only once the owner's consent is recorded as [draft].openai_data_use")
        self.record_row(work_row(work))
        run_attempt(work.card_id, self.candidates, self.root, self.drafts, self.draft_config, self.today(),
                    form=replace(PRIMER_CARD, source=lambda candidate, config, root: bundle))
        self.require_model_run(work.card_id)

    def require_model_run(self, card_id):
        """A draft that had its evidence but no model run is the workshop's fault, not the work's."""
        first = read_attempt(self.drafts, card_id, 1)
        if first.bundle_digest is not None and first.draft_runs == 0:
            raise DraftUnavailable(f"{card_id}: the first attempt recorded no model run ({first.error}); "
                                   f"{self.repair_steps(first)}")
        self.require_draft_service(first)

    def require_draft_service(self, attempt):
        """A work whose drafting service failed keeps its attempt."""
        if attempt.service_failed:
            raise DraftUnavailable(f"{attempt.card_id}: the drafting service failed during attempt {attempt.attempt} "
                                   f"({attempt.error}); {self.repair_steps(attempt)}")

    @staticmethod
    def repair_steps(attempt):
        return (f"fix the cause, remove drafts/{card_stem(attempt.card_id)}.{attempt.attempt}.* and run "
                "primers.py again")

    # --- `candidates/primers.tsv`: the works taken up so far.

    def rows(self):
        return list(measures.rows(self.candidates, *PRIMER_COLUMNS)) if self.candidates.exists() else []

    def topic_rows(self, topic):
        return [row for row in self.rows() if row["primer_of"] == topic.primer_of]

    def row(self, card_id):
        return next(row for row in self.rows() if row["id"] == card_id)

    def record_row(self, row):
        others = [other for other in self.rows() if other["id"] != row["id"]]
        write_table(self.candidates, PRIMER_COLUMNS, [*others, row])


# --- The command.

def live_services(args, config):
    settings = live_settings(args.game, config)
    cards = card_services(args, PRIMER_FIELD, PRIMER_CARD, settings)
    return PrimerServices(
        rewrite=cards.rewrite, packsmith_check=cards.packsmith_check, check_card=cards.check_card,
        look_up=lambda candidate: item_retraction(candidate, settings.client.get, lookup_date()),
        fetch=settings.client.get, ask=CodexModel(settings.draft).ask)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--candidates", type=Path, default=Path("candidates/primers.tsv"),
                        help="the works taken up so far; the run adds to it")
    parser.add_argument("--sources", type=Path, default=ROOT / "tables/primer_sources.json",
                        help="the recorded public-domain sources by Wikidata id")
    add_workshop_options(parser)
    return parser.parse_args(argv)


def report_short(tally):
    """Say on standard error which topics have no Primer and what happens to the others."""
    for topic in tally.short:
        print(f"{topic.primer_of} ({topic.question}): no passing Primer; the next run chooses among the "
              "works not yet tried, also one left out for thin evidence once its text is verified",
              file=sys.stderr)
    print(f"{tally.pending} passing Primers stay pending and unsigned", file=sys.stderr)


def primers_main(argv, config=None, open_services=None, today=lookup_date):
    args = parse_args(argv)
    try:
        config = read_config(args.config) if config is None else config
        run = PrimerRun(args, config, open_services or (lambda: live_services(args, config)), today)
        with only_run(args.root / "cards-src"):
            tally = run.execute()
    except (*RUN_STOPPED, SourceUnavailable) as error:
        print(f"primers: {error}", file=sys.stderr)
        return 2
    print(tally)
    if not tally.short:
        return 0
    report_short(tally)
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(primers_main(sys.argv[1:]))
