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
from collections.abc import Callable
from contextlib import contextmanager
import csv
from dataclasses import dataclass, replace
from decimal import Decimal
import fcntl
from functools import cached_property
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tomllib

from approval import (
    approval_document, approval_matches, passed_finding, require_approval, script_findings, sign_card,
    signing_finding, stamp_lookup_date, stored_check, with_lookup_date,
)
from attempts import attempt_file, card_stem, first_attempt_recorded
from check import (
    NEVER_LAUNCHED, WORKSHOP_FAULTS, CheckFailed, CheckResult, check_card, check_settings, read_card,
    sentence_row_problems, single_line_value,
)
from curation_files import (
    DISCARD, PASS, REWRITE, SURPLUS, CheckLog, Dossier, Notes, Shelf, read_text, write_json,
)
from draft import (
    FIELDS, INTERRUPTED, RUNTIME_VARS, DraftAttempt, backend_error, contains_secret, parse_answer,
    run_attempt, secrets, skeleton,
)
from harvest import csv_list
import measures
from retraction import retraction
from selection import SELECTED_TIER, choose, count_for_tag, full_pack, ratios, read_profile
from shortlist import positive_int, rank_key, read_candidates
from sources import (
    SourceClient, atomic_write, load_bundle, lookup_date, request_delay, source_bundle, urlopen_fetch,
)


ROOT = Path(__file__).resolve().parent
FAILED_OUTCOME = {1: REWRITE, 2: DISCARD}  # the first failure earns the one rewrite
MECHANICAL_TIMEOUT_S = 1800  # `cargo run` may first have to build the checker
CARGO_VARS = ("CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "CARGO_TARGET_DIR", "TMPDIR")

# Safe, fixed texts that replace or describe what must not be copied.
WITHHELD_FINDING = "finding withheld: it contains credential-shaped text"
WITHHELD_CHECK = "check result withheld: it contains credential-shaped text"
DRAFT_DRIFT = "the card file differs from its recorded draft and source record"
OTHER_BUNDLE = "the rewrite did not use the first attempt's source bundle"

# As `draft.skeleton` writes it.
LICENCE_SEEN_LINE = re.compile(r'^ +licence_seen_on: "([0-9-]{10})",$', re.M)


class CurationError(Exception):
    """The run cannot go on; the message is safe to print."""


class DraftUnavailable(CurationError):
    """A recorded attempt never ran to its end, which says nothing about the card."""


class LookupUnavailable(CurationError):
    """Crossref gave no usable answer, which says nothing about the card."""


class CheckUnavailable(CurationError):
    """The independent check could not run, which says nothing about the card."""


class MechanicalCheckUnavailable(CurationError):
    """`packsmith check` gave no verdict, which says nothing about the card."""


# --- One card: at most one rewrite.

@dataclass(frozen=True)
class AttemptReview:
    """What became of one attempt; `findings` say why it did not pass."""
    attempt: DraftAttempt
    outcome: str
    findings: tuple[str, ...] = ()
    mechanical_pass: bool = False
    check: CheckResult | None = None

    @property
    def check_called(self):
        return self.check is not None and self.check.error not in NEVER_LAUNCHED

    @property
    def cost_usd(self):
        """The check's charge: zero when none was launched, None when the charge is unknown."""
        return self.check.cost_usd if self.check_called else Decimal(0)

    def log_row(self):
        """This attempt's row of `reports/checks.tsv`; an unreported charge is never zero."""
        cost = "unknown" if self.cost_usd is None else format(self.cost_usd, "f")
        values = (self.attempt.card_id, self.attempt.attempt, self.outcome,
                  "yes" if self.check_called else "no", cost, self.attempt.draft_runs)
        return dict(zip(measures.CHECK_COLUMNS, map(str, values), strict=True))


@dataclass(frozen=True)
class CurateOutcome:
    card_id: str
    state: str
    attempts: tuple[DraftAttempt, ...]
    card_path: str | None
    check_result: CheckResult | None
    approval: str | None  # set only once the selection has signed the card
    supported_tags: tuple[tuple[str, str], ...]
    reason: str
    draft_count: int
    check_count: int
    cost_usd: Decimal | None


def draft_findings(attempt, bundle_digest):
    """Why this attempt holds no card that can be checked; empty when it does."""
    if attempt.card_path is None:
        return (attempt.error or "no answer",)
    if not attempt.model:
        return ("the draft has no recorded model",)
    if attempt.bundle_digest != bundle_digest:
        return (OTHER_BUNDLE,)
    return ()


def check_findings(check):
    """Why the independent check does not count as a pass; empty when it does."""
    if check.passed and check.model and check.date:
        return ()
    failed = [f"checklist {row['number']}: {row['reason']}"
              for row in check.checklist_findings if row["status"] == "fail"]
    failed += [f"{problem}: {row['reason']}"
               for row in check.sentence_findings for problem in sentence_row_problems(row)]
    return (f"independent check: {check.error or 'no runtime model or date'}", *failed)


def lookup_reason(lookup):
    return "retraction look-up: " + ", ".join(filter(None, (*lookup.notices, lookup.error)))


def review_attempt(attempt, bundle_digest, looked_up_on, mechanical_check, check_model):
    """Judge one attempt; a draft or mechanical failure spends no independent check."""
    failed = FAILED_OUTCOME[attempt.attempt]
    if findings := draft_findings(attempt, bundle_digest):
        return AttemptReview(attempt, failed, findings)
    stamp_lookup_date(Path(attempt.card_path), looked_up_on)
    if findings := tuple(mechanical_check(attempt)):
        return AttemptReview(attempt, failed, findings)
    check = check_model(attempt)
    findings = check_findings(check)
    return AttemptReview(attempt, failed if findings else PASS, findings, mechanical_pass=True,
                         check=check)


def supported_tags(card_path, check):
    """Each tag of the card with the independent check's evidence for it (finding 17)."""
    evidence = next(row["reason"] for row in check.checklist_findings if row["number"] == 17)
    return tuple((tag, evidence) for tag in read_profile(read_text(card_path)).tags)


def total_cost(reviews):
    costs = [review.cost_usd for review in reviews]
    return None if None in costs else sum(costs, Decimal(0))


def outcome_of(reviews):
    last = reviews[-1]
    passed = last.outcome == PASS
    card_path = last.attempt.card_path if passed else None
    return CurateOutcome(
        card_id=last.attempt.card_id, state=last.outcome,
        attempts=tuple(review.attempt for review in reviews), card_path=card_path,
        check_result=last.check if passed else None, approval=None,
        supported_tags=supported_tags(Path(card_path), last.check) if passed else (),
        reason=f"passed on attempt {last.attempt.attempt}" if passed else "; ".join(last.findings),
        draft_count=sum(review.attempt.draft_runs for review in reviews),
        check_count=sum(review.check_called for review in reviews), cost_usd=total_cost(reviews))


def require_finished(first_attempt):
    """An attempt stopped before its source was read is no evidence against that source."""
    if first_attempt.error == INTERRUPTED and first_attempt.bundle_digest is None:
        card_id = first_attempt.card_id
        raise DraftUnavailable(
            f"{card_id}: the first attempt was interrupted; remove drafts/{card_stem(card_id)}.1.* and any "
            "unsigned card and notes it left, then run draft.py for this card again")


def require_answered(card_id, lookup):
    """Crossref being out is no evidence against the source, so the card waits for the next run."""
    if lookup.unanswered:
        raise LookupUnavailable(
            f"{card_id}: {lookup_reason(lookup)}; the card was not judged, run curate.py again later. "
            "If Crossref never answers for it, README section 13 says how to set the card aside")


def require_started(rewrite):
    """A rewrite without a model run is the workshop's fault and does not use up the card's one rewrite.

    One stopped while it wrote its files can leave the first draft's backup, which would block the
    next rewrite. The card may still be the same file as the backup, which `mv` refuses to overwrite.
    """
    if rewrite.draft_runs == 0:
        stem = card_stem(rewrite.card_id)
        raise DraftUnavailable(
            f"{rewrite.card_id}: the rewrite recorded no model run ({rewrite.error}); fix the cause, remove "
            f"drafts/{stem}.2.* and run curate.py again. If {stem}.ron.2.bak is beside the card, it is the "
            f"first draft: before that run, delete {stem}.ron and rename the backup to {stem}.ron")


def curate(candidate, first_attempt, draft, mechanical_check, check_model, retraction, record):
    """Take one card from its recorded first attempt to a pass or a discard.

    `draft(findings)` writes the one rewrite, `mechanical_check(attempt)` returns findings,
    `check_model(attempt)` a CheckResult and `retraction(candidate)` a RetractionResult.
    `record(review, lookup)` keeps each review before the next step. An attempt that never ran to
    its end raises DraftUnavailable, and a look-up that Crossref did not answer LookupUnavailable.
    """
    require_finished(first_attempt)
    if first_attempt.bundle_digest is None:
        return rejected(first_attempt, f"no valid source: {first_attempt.error}", None, record)
    lookup = retraction(candidate)
    require_answered(first_attempt.card_id, lookup)
    if not lookup.clean:
        return rejected(first_attempt, lookup_reason(lookup), lookup, record)

    def review(attempt):
        reviewed = review_attempt(attempt, first_attempt.bundle_digest, lookup.date,
                                  mechanical_check, check_model)
        record(reviewed, lookup)
        return reviewed

    reviews = [review(first_attempt)]
    if reviews[0].outcome == REWRITE:
        rewritten = draft(reviews[0].findings)
        require_started(rewritten)
        reviews.append(review(rewritten))
    return outcome_of(reviews)


def rejected(attempt, reason, lookup, record):
    """A source fault ends the card: no rewrite can repair it."""
    review = AttemptReview(attempt, DISCARD, (reason,))
    record(review, lookup)
    return outcome_of([review])


# --- The run over one field.

def selection_finding(selected, field):
    return passed_finding(24, f"{field} tier {SELECTED_TIER} with this selection: "
                              + "; ".join(map(str, ratios(selected, field))) + ".")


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

    def drift(self):
        """A finding when the card is not exactly its recorded draft: cards are never repaired by hand."""
        text = read_text(Path(self.attempt.card_path))
        answer = parse_answer(read_text(self.answer_path), self.attempt.card_id)
        seen_on = single_line_value(LICENCE_SEEN_LINE, text, "licence_seen_on")
        looked_up_on = read_card(text.encode("utf-8")).retraction_checked_on
        rendered = skeleton(self.candidate, answer, self.attempt.model, seen_on, bundle=self.bundle)
        return () if text == with_lookup_date(rendered, looked_up_on) else (DRAFT_DRIFT,)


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
        path = attempt_file(self.run.drafts, self.card_id, number)
        try:
            attempt = DraftAttempt(**json.loads(path.read_bytes()))
        except (TypeError, ValueError) as error:
            raise CurationError(f"{path.name}: not an attempt record") from error
        return replace(attempt, card_path=str(self.card_path)) if attempt.card_path else attempt

    @cached_property
    def bundle(self):
        return load_bundle(self.run.root / "source-bundles", self.attempt(1).bundle_digest)

    def rewrite(self, findings):
        """Attempt 2; one already recorded (an interrupted run) is used and not drafted again."""
        if not attempt_file(self.run.drafts, self.card_id, 2).exists():
            current = source_bundle(self.candidate, self.run.draft_config, self.run.root / "papers")
            if current.digest != self.bundle.digest:
                raise CurationError(f"{self.card_id}: the source changed since the first attempt")
            self.run.services.rewrite(self.card_id, findings)
        return self.attempt(2)

    def mechanical_findings(self, attempt):
        if recorded := self.dossier.review(attempt.attempt):
            return () if recorded["mechanical_pass"] else tuple(recorded["findings"])
        draft = RecordedDraft(self.candidate, attempt, self.bundle, self.run.root / attempt.response_path)
        findings = draft.drift() or self.run.services.packsmith_check(self.card_path)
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

    def sign(self, outcome, selected):
        """The signed card with its proof, or an error; nothing is written."""
        unsigned = self.card_path.read_bytes()
        check = outcome.check_result
        others = [*script_findings(self.bundle), selection_finding(selected, self.run.field),
                  signing_finding(check)]
        approval = approval_document(unsigned, outcome.attempts[-1].model, check, self.dossier.lookup(), others)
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


class FieldRun:
    """One curation run: judge the unfinished cards of the requested tags, then sign the full pack.

    The request only narrows which cards are judged. What is full is the field's own `FullPack`, and
    nothing is signed unless the request is for all of it.
    """

    def __init__(self, args, config, open_services, today):
        self.root, self.field = args.root, args.field
        self.pack = full_pack(args.field)  # an unsupported field must not cost anything
        self.tags = frozenset(args.tags)
        self.may_sign = self.pack.is_requested_by(args.tags, args.keep_per_tag)
        self.candidates = args.candidates
        self.draft_config = config_table(config, "draft")
        self.drafts = args.root / "drafts"
        self.sensitive = secrets(self.draft_config)
        self.shelf = Shelf(args.root / "cards-src", args.field)
        self.log = CheckLog(args.root / "reports/checks.tsv")
        self.today = today
        self._open_services = open_services

    @cached_property
    def services(self):
        """Opened for the first unfinished card, so a finished run needs no login, key or tool."""
        return self._open_services()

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
        """Sign the chosen cards and archive the rest.

        Every proof is made before the first is written, so one bad card leaves them all unsigned.
        """
        chosen = {card.card_id for card in selection.chosen}
        signed = {desk.card_id: desk.sign(outcome, approved) for desk, outcome in pool if desk.card_id in chosen}
        return tuple(desk.approve(outcome, signed[desk.card_id]) if desk.card_id in chosen
                     else self.archive_surplus(outcome) for desk, outcome in pool)

    def approved_profiles(self):
        """The signed cards of every field; one that no longer matches its proof stops the run."""
        profiles = []
        for field in FIELDS:
            for card_path in sorted((self.root / "cards-src" / field).glob("*.ron")):
                approval_path = card_path.with_suffix(".approval.json")
                if not approval_path.exists():
                    continue
                if not approval_matches(card_path, approval_path):
                    raise CurationError(f"{card_path.name}: the approval does not match the card")
                profiles.append(read_profile(read_text(card_path)))
        return profiles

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

    def archive_surplus(self, outcome):
        """A passing card with no place left still counts as a pass, so it is not a discard."""
        self.log.record({**self.log.final_row(outcome.card_id), "outcome": SURPLUS})
        self.archive(outcome.card_id)
        return replace(outcome, state=SURPLUS, reason="the card passed and every place was taken",
                       card_path=str(self.shelf.path(outcome.card_id, Shelf.REJECTED, ".ron")))

    def archive(self, card_id):
        self.shelf.gather(card_id, Shelf.REJECTED)
        notes = Notes(self.shelf.path(card_id, Shelf.REJECTED, ".notes.md"))
        notes.set_state("rejected")
        if self.log.final_row(card_id)["outcome"] == SURPLUS:
            notes.add_once("selection", self.today(), ["surplus: the card passed and every place was taken"])


# --- The live services.

@dataclass(frozen=True)
class PacksmithCheck:
    """The game's own `packsmith check`, run on a copy of one card.

    It runs inside the game checkout, whose `rust-toolchain.toml` rustup finds from there, so every
    path it is given is absolute.
    """
    game: Path
    field: str
    candidates: Path
    tables: Path
    run: Callable = subprocess.run

    def __call__(self, card_path):
        with TemporaryDirectory() as directory:
            cards = Path(directory) / "cards-src" / self.field
            cards.mkdir(parents=True)
            shutil.copyfile(card_path, cards / card_path.name)
            return self.findings(cards.parent)

    def argv(self, cards_src):
        game, candidates, tables = (path.absolute() for path in (self.game, self.candidates, self.tables))
        return ["cargo", "run", "--quiet", "--locked", "--message-format=short",
                "--manifest-path", str(game / "Cargo.toml"), "-p", "af_packsmith", "--",
                "check", str(cards_src.absolute()), "--candidates", str(candidates),
                "--tables", str(tables), "--data", str(game / "data")]

    def findings(self, cards_src):
        env = {name: os.environ[name] for name in (*RUNTIME_VARS, *CARGO_VARS) if name in os.environ}
        try:
            completed = self.run(self.argv(cards_src), cwd=self.game, env=env, text=True,
                                 capture_output=True, timeout=MECHANICAL_TIMEOUT_S)
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
            raise MechanicalCheckUnavailable("packsmith check could not run") from error
        *lines, total = completed.stdout.splitlines() or [""]
        if (completed.returncode, total, lines) == (0, "checked 1 cards: 1 pass, 0 fail", []):
            return ()
        if (completed.returncode, total) == (1, "checked 1 cards: 0 pass, 1 fail") and lines:
            return tuple(lines)
        raise MechanicalCheckUnavailable(
            f"packsmith check gave no verdict (exit {completed.returncode}); run it by hand")


def default_game():
    return Path(os.environ.get("PACKSMITH_GAME") or ROOT.parent / "aetherfall")


def config_table(config, name):
    if not isinstance(config.get(name), dict):
        raise CurationError(f"the configuration has no [{name}] table")
    return config[name]


def live_services(args, config):
    """The real drafter, checkers and look-up, refused before any work when one is not configured."""
    draft_config, check_config, harvest_config = (
        config_table(config, name) for name in ("draft", "check", "harvest"))
    if error := backend_error(draft_config, secrets(draft_config)):
        raise CurationError(error)
    check_settings(check_config)
    if not (args.game / "Cargo.toml").is_file():
        raise CurationError("--game names no Aetherfall checkout")
    client = SourceClient(urlopen_fetch(harvest_config), time.sleep, request_delay(harvest_config))

    def rewrite(card_id, findings):
        run_attempt(card_id, args.candidates, args.root, args.root / "drafts", draft_config, lookup_date(),
                    rewrite=True, findings=findings)

    return Services(
        rewrite=rewrite,
        packsmith_check=PacksmithCheck(args.game, args.field, args.candidates, args.root / "tables"),
        check_card=lambda card_path, bundle, attempt: check_card(card_path, bundle, check_config, attempt),
        look_up=lambda candidate: retraction(candidate, client.get, lookup_date()))


# --- The command.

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


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--candidates", type=Path, default=Path("candidates/pla.tsv"))
    parser.add_argument("--field", choices=FIELDS, required=True)
    parser.add_argument("--tags", type=csv_list, required=True,
                        help="check the cards of these tags; only the field's full set can sign")
    parser.add_argument("--keep-per-tag", type=positive_int, default=2,
                        help="only the full pack's own number can sign (default: 2)")
    parser.add_argument("--game", type=Path, default=default_game(),
                        help="Aetherfall checkout (default: $PACKSMITH_GAME or ../aetherfall)")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--root", type=Path, default=Path("."))
    return parser.parse_args(argv)


def read_config(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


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
    except (CurationError, CheckFailed, OSError, ValueError, KeyError, csv.Error) as error:
        print(f"curate: {error}", file=sys.stderr)
        return 2
    print(tally)
    if not tally.is_short and not tally.pending:
        return 0
    report_unsigned(tally, run.pack)
    return 1


if __name__ == "__main__":
    raise SystemExit(curate_main(sys.argv[1:]))
