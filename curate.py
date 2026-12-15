"""Give each recorded first draft one rewrite at most, then sign the cards the selection keeps.

`python3 curate.py --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets
--keep-per-tag 2` takes every shortlisted card with a recorded first attempt through the retraction
look-up, the mechanical check and the independent check. A failure that the source allows gets one
rewrite. Passing cards wait unsigned in `cards-src/<FIELD>/pending/` until a combination inside the
field's pack ratios fills every place of its full pack; only then are its cards signed, all together.
A command for fewer tags or cards than the full pack checks the cards of its tags and signs nothing.
Every review is recorded beside its card, so a rerun repeats no call.
"""

import argparse
from dataclasses import dataclass, replace
from pathlib import Path
import sys

from approval import passed_finding, script_findings
from attempts import first_attempt_recorded
from curation_files import PASS, SURPLUS, Shelf, read_text
from curation_run import CurationRun, only_run
from draft import ARXIV_CARD, FIELDS
from harvest import csv_list
from one_rewrite import CurateOutcome
from selection import SELECTED_TIER, choose, count_for_tag, full_pack, ratios, read_profile
from shortlist import positive_int, rank_key, read_candidates
from sources import lookup_date
from workshop_services import RUN_STOPPED, add_workshop_options, card_services, live_settings, read_config


# --- The run over one field.

def selection_finding(selected, field):
    return passed_finding(24, f"{field} tier {SELECTED_TIER} with this selection: "
                              + "; ".join(map(str, ratios(selected, field))) + ".")


@dataclass(frozen=True)
class Tally:
    approved: int  # signed cards only: a passing card that waits in `pending/` is not approved
    short: dict[str, int]  # by tag of the full pack, the places no passing card can fill yet
    outcomes: tuple[CurateOutcome, ...]  # the passing cards this run selected from

    @property
    def pending(self):
        return sum(outcome.state == PASS and outcome.approval is None for outcome in self.outcomes)

    @property
    def is_short(self):
        return any(self.short.values())

    def __str__(self):
        return f"curate: {self.approved} approved, {sum(self.short.values())} short"


class FieldRun(CurationRun):
    """One curation run: judge the unfinished cards of the requested tags, then sign the full pack.

    The request only narrows which cards are judged. What is full is the field's own `FullPack`, and
    nothing is signed unless the request is for all of it.
    """
    form = ARXIV_CARD

    def __init__(self, args, config, open_services, today):
        self.pack = full_pack(args.field)  # an unsupported field must not cost anything
        super().__init__(args, args.field, config, open_services, today)
        self.tags = frozenset(args.tags)
        self.may_sign = self.pack.is_requested_by(args.tags, args.keep_per_tag)

    def execute(self):
        existing = self.approved_profiles()
        records = self.shortlisted_records()
        self.report_undrafted(records)
        settled = (self.settle(record) for record in records if self.is_due(record))
        pool = [passed for passed in settled if passed is not None]
        profiles = [read_profile(read_text(desk.card_path)) for desk, _ in pool]
        selection = choose(profiles, self.field, self.pack.tags, self.pack.cards_per_tag, existing)
        if not (selection.complete and self.may_sign):
            return self.tally(existing, selection, tuple(outcome for _, outcome in pool))
        approved = [*existing, *selection.chosen]
        return self.tally(approved, selection, self.close(pool, selection, approved))

    def tally(self, approved, selection, outcomes):
        return Tally(sum(count_for_tag(approved, self.field, tag) for tag in self.pack.tags), selection.short,
                     outcomes)

    def close(self, pool, selection, approved):
        """Sign the chosen cards together, then archive the rest."""
        chosen = {card.card_id for card in selection.chosen}
        kept = [(desk, outcome) for desk, outcome in pool if desk.card_id in chosen]
        ratio_finding = selection_finding(approved, self.field)
        signed = self.sign_together(kept, lambda desk: [*script_findings(desk.bundle), ratio_finding])
        return signed + tuple(self.archive_surplus(outcome) for desk, outcome in pool
                              if desk.card_id not in chosen)

    def approved_profiles(self):
        return [read_profile(read_text(card_path)) for field in FIELDS for card_path in self.signed_cards(field)]

    def shortlisted_records(self):
        """The field's candidates shortlisted for a tag of its full pack, in ranked order."""
        shortlisted = (record for record in read_candidates(self.candidates)
                       if record["fields"] == self.field and record["shortlist"] in self.pack.tags)
        return sorted(shortlisted, key=rank_key)

    def is_due(self, record):
        """True for a drafted, unsigned card of a requested tag, or of any tag once it is judged.

        A judged card costs no call, and the selection needs every passing card of the field.
        """
        card_id = record["id"]
        if not first_attempt_recorded(self.drafts, card_id) or self.shelf.holds_approval(card_id):
            return False
        return record["shortlist"] in self.tags or self.log.final_row(card_id) is not None

    def report_undrafted(self, records):
        for record in records:
            if record["shortlist"] in self.tags and not first_attempt_recorded(self.drafts, record["id"]):
                print(f"{record['id']}: no recorded first attempt; run draft.py first", file=sys.stderr)

    def archive_surplus(self, outcome):
        """A passing card with no place left still counts as a pass, so it is not a discard."""
        self.log.record({**self.log.final_row(outcome.card_id), "outcome": SURPLUS})
        self.archive(outcome.card_id)
        return replace(outcome, state=SURPLUS, reason="the card passed and every place was taken",
                       card_path=str(self.shelf.path(outcome.card_id, Shelf.REJECTED, ".ron")))


# --- The command.

def live_services(args, config):
    return card_services(args, args.field, ARXIV_CARD, live_settings(args.game, config))


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--candidates", type=Path, default=Path("candidates/pla.tsv"))
    parser.add_argument("--field", choices=FIELDS, required=True)
    parser.add_argument("--tags", type=csv_list, required=True,
                        help="check the cards of these tags; only the field's full set can sign")
    parser.add_argument("--keep-per-tag", type=positive_int, default=2,
                        help="only the full pack's own number can sign (default: 2)")
    add_workshop_options(parser)
    return parser.parse_args(argv)


def report_unsigned(tally, pack):
    """Say on standard error why passing cards were left unsigned and what comes next."""
    for tag, missing in tally.short.items():
        if missing:
            print(f"{tag}: {missing} short", file=sys.stderr)
    print(f"{tally.pending} passing cards stay pending and unsigned", file=sys.stderr)
    if not tally.is_short:
        print(f"every place can be filled: run again with --tags {','.join(pack.tags)} "
              f"--keep-per-tag {pack.cards_per_tag} to sign the full pack", file=sys.stderr)


def curate_main(argv, config=None, open_services=None, today=lookup_date):
    args = parse_args(argv)
    try:
        config = read_config(args.config) if config is None else config
        run = FieldRun(args, config, open_services or (lambda: live_services(args, config)), today)
        with only_run(args.root / "cards-src"):
            tally = run.execute()
    except RUN_STOPPED as error:
        print(f"curate: {error}", file=sys.stderr)
        return 2
    print(tally)
    if not tally.is_short and not tally.pending:
        return 0
    report_unsigned(tally, run.pack)
    return 1


if __name__ == "__main__":
    raise SystemExit(curate_main(sys.argv[1:]))
