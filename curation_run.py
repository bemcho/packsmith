"""What every curation command does with its cards: judge, hold, sign together and archive them.

An imported helper: it prints nothing and starts no tool itself. `curate.py` and `primers.py` each
add how their cards are found and when their set is full.
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
import fcntl
from functools import cached_property
import json
import os
from pathlib import Path
import re

from approval import (
    approval_document, approval_matches, require_approval, sign_card, signing_finding, stored_check,
    with_lookup_date,
)
from attempts import attempt_file
from check import WORKSHOP_FAULTS, read_card, single_line_value
from curation_files import DISCARD, SURPLUS, CheckLog, Dossier, Notes, Shelf, read_text, write_json
from draft import CardForm, DraftAttempt, contains_secret, read_attempt, secrets
from one_rewrite import CheckUnavailable, CurationError, curate
from sources import atomic_write, load_bundle


# Safe, fixed texts that replace or describe what must not be copied.
WITHHELD_FINDING = "finding withheld: it contains credential-shaped text"
WITHHELD_CHECK = "check result withheld: it contains credential-shaped text"
DRAFT_DRIFT = "the card file differs from its recorded draft and source record"

# As every card form writes it.
LICENCE_SEEN_LINE = re.compile(r'^ +licence_seen_on: "([0-9-]{10})",$', re.M)


def config_table(config, name):
    if not isinstance(config.get(name), dict):
        raise CurationError(f"the configuration has no [{name}] table")
    return config[name]


@dataclass(frozen=True)
class Services:
    """Everything that starts a tool, a model or a request; tests replace all four."""
    rewrite: Callable      # (card_id, findings): records attempt 2
    packsmith_check: Callable  # (card_path) -> findings
    check_card: Callable   # (card_path, bundle, attempt number) -> CheckResult
    look_up: Callable      # (candidate) -> RetractionResult


@dataclass(frozen=True)
class RecordedDraft:
    """A card's recorded answer and source, from which the script can render the card again."""
    candidate: dict
    attempt: DraftAttempt
    bundle: object
    answer_path: Path
    form: CardForm

    @cached_property
    def answer(self):
        return self.form.parse(read_text(self.answer_path), self.attempt.card_id)

    def drift(self):
        """A finding when the card is not exactly its recorded draft: cards are never repaired by hand."""
        text = read_text(Path(self.attempt.card_path))
        seen_on = single_line_value(LICENCE_SEEN_LINE, text, "licence_seen_on")
        looked_up_on = read_card(text.encode("utf-8")).retraction_checked_on
        rendered = self.form.render(self.candidate, self.answer, self.attempt.model, seen_on, bundle=self.bundle)
        return () if text == with_lookup_date(rendered, looked_up_on) else (DRAFT_DRIFT,)

    def findings(self):
        """What the script finds wrong without the game's tool."""
        return self.drift() or tuple(self.form.findings(self.candidate, self.answer, self.bundle))


@dataclass(frozen=True)
class SignedCard:
    """A card's signed bytes and the approval that proves them, before either is written."""
    data: bytes
    approval: dict


class CardDesk:
    """The collaborators `curate` needs for one card, answered from its dossier where recorded."""

    def __init__(self, run, candidate, folder):
        self.run = run
        self.candidate = candidate
        self.card_id = candidate["id"]
        self.card_path = run.shelf.path(self.card_id, folder, ".ron")
        self.notes = Notes(run.shelf.path(self.card_id, folder, ".notes.md"))
        self.dossier = Dossier(run.shelf.path(self.card_id, folder, ".evidence.json"), self.card_id)

    def curate(self):
        return curate(self.candidate, self.attempt(1), self.rewrite, self.mechanical_findings,
                      self.independent_check, self.look_up, self.record)

    def attempt(self, number):
        attempt = read_attempt(self.run.drafts, self.card_id, number)
        return replace(attempt, card_path=str(self.card_path)) if attempt.card_path else attempt

    @cached_property
    def bundle(self):
        return load_bundle(self.run.root / "source-bundles", self.attempt(1).bundle_digest)

    def rewrite(self, findings):
        """Attempt 2; one already recorded (an interrupted run) is used and not drafted again."""
        if not attempt_file(self.run.drafts, self.card_id, 2).exists():
            current = self.run.form.source(self.candidate, self.run.draft_config, self.run.root)
            if current.digest != self.bundle.digest:
                raise CurationError(f"{self.card_id}: the source changed since the first attempt")
            self.run.services.rewrite(self.card_id, findings)
        rewritten = self.attempt(2)
        self.run.require_draft_service(rewritten)
        return rewritten

    def mechanical_findings(self, attempt):
        if recorded := self.dossier.review(attempt.attempt):
            return () if recorded["mechanical_pass"] else tuple(recorded["findings"])
        draft = RecordedDraft(self.candidate, attempt, self.bundle, self.run.root / attempt.response_path,
                              self.run.form)
        findings = draft.findings() or self.run.services.packsmith_check(self.card_path)
        return tuple(WITHHELD_FINDING if contains_secret(finding, self.run.sensitive) else finding
                     for finding in findings)

    def independent_check(self, attempt):
        if recorded := self.dossier.review(attempt.attempt):
            return stored_check(recorded["check_result"])
        result = self.run.services.check_card(self.card_path, self.bundle, attempt.attempt)
        if result.error in WORKSHOP_FAULTS:
            raise CheckUnavailable(f"{self.card_id}: {result.error}")
        return secret_free(result, self.run.sensitive)

    def look_up(self, candidate):
        return self.dossier.lookup() or self.run.services.look_up(candidate)

    def record(self, review, lookup):
        """Evidence first, then the log and the notes, each written once however often this runs."""
        self.dossier.add(review, lookup)
        self.run.log.record(review.log_row())
        self.notes.add_once(f"check {review.attempt.attempt}", self.run.today(),
                            [f"outcome: {review.outcome}", *review.findings])

    def sign(self, outcome, script_rows):
        """The signed card with its proof, or an error; nothing is written.

        `script_rows` are findings 5, 6, 14-16 and 24, which the run proves for its kind of card.
        """
        unsigned = self.card_path.read_bytes()
        check = outcome.check_result
        approval = approval_document(unsigned, outcome.attempts[-1].model, check, self.dossier.lookup(),
                                     [*script_rows, signing_finding(check)])
        signed = SignedCard(sign_card(unsigned, check.model, check.date), approval)
        require_approval(signed.data, signed.approval)
        return signed

    def approve(self, outcome, signed):
        """Write the proof, the signature and the state, then move the card where `build` reads it."""
        write_json(self.card_path.with_suffix(".approval.json"), signed.approval)
        atomic_write(self.card_path, signed.data.decode("utf-8"))
        self.notes.set_state("approved")
        self.run.shelf.gather(self.card_id, Shelf.ACTIVE)
        active = self.run.shelf.path(self.card_id, Shelf.ACTIVE, ".ron")
        return replace(outcome, card_path=str(active), approval=str(active.with_suffix(".approval.json")))


def secret_free(result, sensitive):
    """The result, or a failed one without its texts when any of them looks like a credential."""
    if not contains_secret(json.dumps(result.to_dict(), ensure_ascii=False), sensitive):
        return result
    return replace(result, passed=False, model=None, date=None, sentence_findings=(),
                   checklist_findings=(), error=WITHHELD_CHECK)


class CurationRun:
    """The folders, log, settings and services one run shares among its cards; `form` is their kind."""
    form: CardForm

    def __init__(self, args, field, config, open_services, today):
        self.root, self.candidates, self.field = args.root, args.candidates, field
        self.draft_config = config_table(config, "draft")
        self.drafts = args.root / "drafts"
        self.sensitive = secrets(self.draft_config)
        self.shelf = Shelf(args.root / "cards-src", field)
        self.log = CheckLog(args.root / "reports/checks.tsv")
        self.today = today
        self._open_services = open_services

    @cached_property
    def services(self):
        """Opened for the first unfinished card, so a finished run needs no login, key or tool."""
        return self._open_services()

    def require_draft_service(self, attempt):
        """Stop when a failed drafting service must not count against the card.

        It counts here: the plan gives a tier-2 card without an answer its one rewrite, then a discard.
        """

    def signed_cards(self, field):
        """The signed cards of a field; one that no longer matches its proof stops the run."""
        for card_path in sorted((self.root / "cards-src" / field).glob("*.ron")):
            approval_path = card_path.with_suffix(".approval.json")
            if not approval_path.exists():
                continue
            if not approval_matches(card_path, approval_path):
                raise CurationError(f"{card_path.name}: the approval does not match the card")
            yield card_path

    def settle(self, candidate):
        """(desk, outcome) for a card that passed and waits in `pending/`, else None."""
        card_id = candidate["id"]
        final = self.log.final_row(card_id)
        if final is not None and final["outcome"] in (DISCARD, SURPLUS):
            self.archive(card_id)
            return None
        if final is None:
            self.shelf.gather(card_id, Shelf.ACTIVE)
            if CardDesk(self, candidate, Shelf.ACTIVE).curate().state == DISCARD:
                self.archive(card_id)
                return None
        self.shelf.gather(card_id, Shelf.PENDING)
        desk = CardDesk(self, candidate, Shelf.PENDING)
        return desk, desk.curate()  # replayed from the dossier: no call is made

    def sign_together(self, passed, script_rows):
        """Sign these passing cards; `script_rows(desk)` gives the findings the run proves for one.

        Every proof is made before the first is written, so one bad card leaves them all unsigned.
        """
        signed = [(desk, outcome, desk.sign(outcome, script_rows(desk))) for desk, outcome in passed]
        return tuple(desk.approve(outcome, card) for desk, outcome, card in signed)

    def archive(self, card_id):
        self.shelf.gather(card_id, Shelf.REJECTED)
        notes = Notes(self.shelf.path(card_id, Shelf.REJECTED, ".notes.md"))
        notes.set_state("rejected")
        if self.log.final_row(card_id)["outcome"] == SURPLUS:
            notes.add_once("selection", self.today(), ["surplus: the card passed and every place was taken"])


@contextmanager
def only_run(cards_src):
    """Two runs at once could pay for the same check twice."""
    descriptor = os.open(cards_src, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CurationError("another curation run is active") from error
        yield
    finally:
        os.close(descriptor)
