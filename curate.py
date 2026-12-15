"""Give each recorded first draft one rewrite at most, then sign the cards the selection keeps.

`python3 curate.py --candidates candidates/pla.tsv --field PLA --tags weather,climate,giant-planets
--keep-per-tag 2` takes every shortlisted card with a recorded first attempt through the retraction
look-up, the mechanical check and the independent check. A failure that the source allows gets one
rewrite. Passing cards wait in `cards-src/<FIELD>/pending/` until a combination inside the field's
pack ratios is chosen; only then are they signed. Every review is recorded beside its card, so a
rerun repeats no call.
"""

import argparse
from collections.abc import Callable
from contextlib import contextmanager
import csv
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import fcntl
from functools import cached_property
import glob
import io
from itertools import chain, combinations, product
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

from attempts import attempt_file, card_stem, first_attempt_recorded
from check import (
    INDEPENDENT_FINDINGS, NEVER_LAUNCHED, RETRACTION_LINE, SIGNATURE_KEYS, WORKSHOP_FAULTS, CheckFailed,
    CheckResult, Verdict, card_digest, check_card, check_settings, checklist_row, final_checklist, read_card,
    rows_of, sentence_row, sentence_row_problems, signature_value_span, signed_card_digest,
    single_line_value, split_lines, verdict_problems,
)
from draft import (
    FIELDS, INTERRUPTED, RUNTIME_VARS, DraftAttempt, backend_error, contains_secret, parse_answer, ron_str,
    run_attempt, secrets, skeleton,
)
from harvest import csv_list
import measures
from retraction import RetractionResult, is_date, retraction
from shortlist import SLICE_TIER, positive_int, rank_key, read_candidates
from sources import (
    DIGEST, SourceClient, atomic_write, load_bundle, lookup_date, request_delay, source_bundle,
    urlopen_fetch,
)


ROOT = Path(__file__).resolve().parent
PASS, REWRITE, DISCARD, SURPLUS = "pass", "rewrite", "discard", "surplus"
FAILED_OUTCOME = {1: REWRITE, 2: DISCARD}  # the first failure earns the one rewrite
SELECTED_TIER = int(SLICE_TIER)
MECHANICAL_TIMEOUT_S = 1800  # `cargo run` may first have to build the checker
CARGO_VARS = ("CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "CARGO_TARGET_DIR", "TMPDIR")

APPROVAL_KEYS = ("card_id", "rev", "card_digest", "signed_card_digest", "bundle_digest", "draft_model",
                 "check_result", "retraction", "mechanical_pass", "checklist_findings")

# Safe, fixed texts that replace or describe what must not be copied.
WITHHELD_FINDING = "finding withheld: it contains credential-shaped text"
WITHHELD_CHECK = "check result withheld: it contains credential-shaped text"
DRAFT_DRIFT = "the card file differs from its recorded draft and source record"
OTHER_BUNDLE = "the rewrite did not use the first attempt's source bundle"

# Lines of a card as `draft.skeleton` writes them; text values are escaped onto their own line.
FIELD_LINE = re.compile(r"^ +field: ([A-Z]{3}),$", re.M)
TIER_LINE = re.compile(r"^ +tier: ([0-9]+),$", re.M)
TAGS_LINE = re.compile(r'^ +tags: \[("[^\n]*")\],$', re.M)
AREA_LINE = re.compile(r"^ +area: (\w+),$", re.M)
EFFECTS_LINE = re.compile(r"^ +effects: \[(.*)\],$", re.M)
LICENCE_SEEN_LINE = re.compile(r'^ +licence_seen_on: "([0-9-]{10})",$', re.M)
BENCH_DAY_FIELDS = re.compile(r"BenchDayDiscount\(fields: \[([A-Z, ]*)\]")
HEADROOM = "Headroom("
PER_MENDING = "RemainingPerMending("


class CurationError(Exception):
    """The run cannot go on; the message is safe to print."""


class DraftUnavailable(CurationError):
    """A recorded attempt never ran to its end, which says nothing about the card."""


class CheckUnavailable(CurationError):
    """The independent check could not run, which says nothing about the card."""


class MechanicalCheckUnavailable(CurationError):
    """`packsmith check` gave no verdict, which says nothing about the card."""


class SelectionUnsupported(CurationError):
    """No selection rules exist yet for this request."""


class ApprovalInvalid(ValueError):
    """An approval cannot be made from, or does not prove, these card bytes."""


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


def stamp_lookup_date(card_path, looked_up_on):
    """Write the clean look-up date into the unsigned card, the last provenance before its check."""
    text = card_path.read_bytes().decode("utf-8")
    stamped = with_lookup_date(text, looked_up_on)
    if stamped != text:
        atomic_write(card_path, stamped)


def with_lookup_date(text, looked_up_on):
    lines = list(RETRACTION_LINE.finditer(text))
    if len(lines) != 1:
        raise CurationError("card needs exactly one retraction_checked_on line")
    start, end = lines[0].span(1)
    return text[:start] + looked_up_on + text[end:]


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


def require_started(rewrite):
    """A rewrite without a model run is the workshop's fault and does not use up the card's one rewrite."""
    if rewrite.draft_runs == 0:
        raise DraftUnavailable(
            f"{rewrite.card_id}: the rewrite recorded no model run ({rewrite.error}); fix the cause, remove "
            f"drafts/{card_stem(rewrite.card_id)}.2.* and run curate.py again")


def curate(candidate, first_attempt, draft, mechanical_check, check_model, retraction, record):
    """Take one card from its recorded first attempt to a pass or a discard.

    `draft(findings)` writes the one rewrite, `mechanical_check(attempt)` returns findings,
    `check_model(attempt)` a CheckResult and `retraction(candidate)` a RetractionResult.
    `record(review, lookup)` keeps each review before the next step. An attempt that never ran to
    its end raises DraftUnavailable.
    """
    require_finished(first_attempt)
    if first_attempt.bundle_digest is None:
        return rejected(first_attempt, f"no valid source: {first_attempt.error}", None, record)
    lookup = retraction(candidate)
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


# --- The selection: checklist item 24.

@dataclass(frozen=True)
class CardProfile:
    """What the pack ratios need from a card; `uses` pairs each area with its effects."""
    card_id: str
    field: str
    tier: int
    tags: tuple[str, ...]
    uses: tuple[tuple[str, str], ...]

    @property
    def primary_tag(self):
        return self.tags[0]

    def uses_in(self, area):
        return sum(used == area for used, _ in self.uses)

    def uses_with(self, effect):
        return sum(effect in effects for _, effects in self.uses)

    def discounts_bench_days_of(self, field):
        return any(field in fields.split(", ")
                   for _, effects in self.uses for fields in BENCH_DAY_FIELDS.findall(effects))


@dataclass(frozen=True)
class FieldLimits:
    """Caps per field and tier over the whole pack (V3 pack 3.6 check 1, fiction 6.3 and 7.4)."""
    bench_day_methods: int
    people_uses_per_headroom: int
    planet_uses_per_mending: int


# M20 adds Engineering here, together with its link planning (`choose`'s `link_plan`).
FIELD_LIMITS = {"PLA": FieldLimits(bench_day_methods=2, people_uses_per_headroom=4,
                                   planet_uses_per_mending=4)}


@dataclass(frozen=True)
class Ratio:
    name: str
    count: int
    allowed: int

    @property
    def holds(self):
        return self.count <= self.allowed

    def __str__(self):
        return f"{self.name} {self.count} of at most {self.allowed}"


@dataclass(frozen=True)
class Selection:
    chosen: tuple[CardProfile, ...]
    short: dict[str, int]  # cards still missing, by tag


def read_profile(text):
    areas, effects = AREA_LINE.findall(text), EFFECTS_LINE.findall(text)
    if len(areas) != len(effects):
        raise CurationError("card use rows are unreadable")
    return CardProfile(
        card_id=read_card(text.encode("utf-8")).card_id,
        field=single_line_value(FIELD_LINE, text, "field"),
        tier=int(single_line_value(TIER_LINE, text, "tier")),
        tags=tuple(json.loads(f"[{single_line_value(TAGS_LINE, text, 'tags')}]")),
        uses=tuple(zip(areas, effects)))


def field_limits(field):
    if field not in FIELD_LIMITS:
        raise SelectionUnsupported(f"no selection limits for field {field} yet")
    return FIELD_LIMITS[field]


def ratios(cards, field):
    """The field's ratios over `cards` at the selected tier.

    Bench-day Methods count whichever field the card has; Headroom counts on any use, against a
    quarter of the People uses.
    """
    limits = field_limits(field)
    in_tier = [card for card in cards if card.tier == SELECTED_TIER]
    own = [card for card in in_tier if card.field == field]
    people, planet = (sum(card.uses_in(area) for card in own) for area in ("People", "Planet"))
    return (
        Ratio(f"{field} bench-day Methods", sum(card.discounts_bench_days_of(field) for card in in_tier),
              limits.bench_day_methods),
        Ratio("Headroom uses", sum(card.uses_with(HEADROOM) for card in own),
              people // limits.people_uses_per_headroom),
        Ratio("per-Mending Planet uses", sum(card.uses_with(PER_MENDING) for card in own),
              planet // limits.planet_uses_per_mending))


def ratios_hold(cards, field):
    return all(ratio.holds for ratio in ratios(cards, field))


def count_for_tag(cards, field, tag):
    return sum(card.field == field and card.tier == SELECTED_TIER and card.primary_tag == tag
               for card in cards)


def ranked_subsets(ranks, places):
    """Every choice of at most `places` of these ranks, the empty one included."""
    return list(chain.from_iterable(combinations(ranks, size) for size in range(places + 1)))


def choose(approved, field, tags, keep_per_tag, existing_cards, link_plan=None):
    """The best-ranked combination that fills the most places inside the field's ratios.

    `approved` are the passing cards in ranked order and `existing_cards` the signed ones, which
    keep their places and count in the ratios. Both are `CardProfile`s.
    """
    if link_plan is not None:
        raise SelectionUnsupported("link planning is not available yet")
    if not ratios_hold(existing_cards, field):
        raise CurationError(f"the approved cards already break the {field} ratios")
    places = {tag: max(0, keep_per_tag - count_for_tag(existing_cards, field, tag)) for tag in tags}
    choices = [ranked_subsets([rank for rank, card in enumerate(approved)
                               if count_for_tag([card], field, tag)], places[tag]) for tag in places]
    candidates = (sorted(chain.from_iterable(choice)) for choice in product(*choices))
    best = min((ranks for ranks in candidates
                if ratios_hold([*existing_cards, *(approved[rank] for rank in ranks)], field)),
               key=lambda ranks: (-len(ranks), ranks))
    chosen = tuple(approved[rank] for rank in best)
    return Selection(chosen, {tag: wanted - count_for_tag(chosen, field, tag)
                              for tag, wanted in places.items()})


# --- Signing, and the Task 7 approval that binds the signed bytes to their evidence.

def sign_card(data, reviewed_by, reviewed_on):
    """The card bytes with only the two signature values set; everything else is kept."""
    values = dict(zip(SIGNATURE_KEYS, (reviewed_by, reviewed_on), strict=True))
    signed = b"".join(signed_line(line, values) for line in split_lines(data))
    if card_digest(signed) != card_digest(data):
        raise ApprovalInvalid("signing changed more than the signature values")
    return signed


def signed_line(line, values):
    for key, value in values.items():
        if span := signature_value_span(line, key):
            return line[:span[0]] + value.encode("utf-8") + line[span[1]:]
    return line


def stored_check(data):
    """The CheckResult a JSON object holds; the row rules are check.py's own."""
    try:
        cost = data["cost_usd"]
        return CheckResult(**{
            **data, "cost_usd": None if cost is None else Decimal(cost),
            "sentence_findings": rows_of(data["sentence_findings"], sentence_row),
            "checklist_findings": rows_of(data["checklist_findings"], checklist_row)})
    except (TypeError, KeyError, ValueError, InvalidOperation) as error:
        raise ApprovalInvalid("not a check result") from error


def stored_retraction(data):
    try:
        return RetractionResult(**{**data, "notices": tuple(data["notices"]),
                                   "evidence": tuple(data["evidence"])})
    except (TypeError, KeyError) as error:
        raise ApprovalInvalid("not a retraction result") from error


def require_passing_check(card, check):
    """`final_checklist` binds the check to the card; this adds what makes the check itself whole."""
    verdict = Verdict(check.sentence_findings, check.checklist_findings)
    if (check.passed is not True or check.error is not None or verdict_problems(verdict, card.primer)
            or check.attempt not in FAILED_OUTCOME or not isinstance(check.model, str)
            or not check.model.strip() or not is_date(check.date)
            or not isinstance(check.bundle_digest, str) or not DIGEST.fullmatch(check.bundle_digest)
            or (check.cost_usd is not None and not check.cost_usd.is_finite())):
        raise ApprovalInvalid("the independent check is not a complete pass")


def require_clean_lookup(card, lookup):
    evidenced = bool(lookup.evidence) and all(isinstance(item, str) and item for item in lookup.evidence)
    if (lookup.clean is not True or lookup.date != card.retraction_checked_on or lookup.notices
            or lookup.error is not None or not evidenced):
        raise ApprovalInvalid("the retraction look-up is not clean or has another date")


def require_drafter(card, draft_model):
    line = f"drafted_by: {ron_str(draft_model)},"
    if not draft_model.strip() or [row.strip() for row in card.text.split("\n")].count(line) != 1:
        raise ApprovalInvalid("the draft model is not the card's drafted_by")


def approval_document(data, draft_model, check, lookup, other_findings):
    """The Task 7 sidecar for this checked card, or a ValueError saying what is missing."""
    card = read_card(data)
    require_passing_check(card, check)
    require_clean_lookup(card, lookup)
    require_drafter(card, draft_model)
    findings = final_checklist(card, check, other_findings)
    signed = sign_card(data, check.model, check.date)
    values = (card.card_id, card.rev, card.digest, signed_card_digest(signed), check.bundle_digest,
              draft_model, check.to_dict(), lookup.to_dict(), True, findings)
    return dict(zip(APPROVAL_KEYS, values, strict=True))


def canonical(value):
    """Text that tells `true` from `1`, which Python's `==` does not."""
    return json.dumps(value, sort_keys=True)


def require_approval(signed, approval):
    """Refuse unless the sidecar is exactly the one its own evidence gives for these signed bytes."""
    if not isinstance(approval, dict) or set(approval) != set(APPROVAL_KEYS):
        raise ApprovalInvalid("the approval does not have exactly the agreed keys")
    check, lookup = stored_check(approval["check_result"]), stored_retraction(approval["retraction"])
    rows = rows_of(approval["checklist_findings"], checklist_row)
    others = [row for row in rows if row["number"] not in INDEPENDENT_FINDINGS]
    expected = approval_document(signed, approval["draft_model"], check, lookup, others)
    if sign_card(signed, check.model, check.date) != signed:
        raise ApprovalInvalid("the card is not signed with the check's model and date")
    in_order = {**approval, "checklist_findings": sorted(rows, key=lambda row: row["number"])}
    if canonical(in_order) != canonical(expected):
        raise ApprovalInvalid("the approval does not agree with its card and evidence")


def approval_matches(card_path, approval_path):
    """True when the sidecar proves these exact signed card bytes under the Task 7 contract."""
    try:
        require_approval(Path(card_path).read_bytes(), json.loads(Path(approval_path).read_bytes()))
    except (OSError, ValueError, AttributeError, RecursionError):
        return False
    return True


def passed_finding(number, reason):
    return {"number": number, "status": "pass", "reason": reason}


def script_findings(bundle):
    """Findings 5, 6 and 14-16, proved by `RecordedDraft.drift`.

    A card that passed the mechanical step is byte for byte what the script renders from the
    harvested record, so these facts are the record's own.
    """
    harvested = bundle.licence_evidence.get("datestamp") or "an unrecorded day"
    licence = bundle.source_licence or "not stated"
    return [
        passed_finding(5, "Year, venue, status and DOI are rendered by script from the harvested record."),
        passed_finding(6, f"The link is the free arXiv page {bundle.source_urls[0]}."),
        passed_finding(14, f"Metadata licence {bundle.metadata_licence}; paper licence {licence}, "
                           f"as harvested (record dated {harvested})."),
        passed_finding(15, "The stored abstract is the harvested abstract, character for character."),
        passed_finding(16, "The credit line is rendered by script from the record's authors, source and licence."),
    ]


def selection_finding(selected, field):
    return passed_finding(24, f"{field} tier {SELECTED_TIER} with this selection: "
                              + "; ".join(map(str, ratios(selected, field))) + ".")


def signing_finding(check):
    return passed_finding(25, f"Mechanical check, independent check ({check.model}, {check.date}) and "
                              f"retraction look-up all passed for {check.card_digest}.")


# --- What is kept on disk.

def read_text(path):
    return path.read_bytes().decode("utf-8")


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class Shelf:
    """One field's card folders. `packsmith build` reads only the active one."""

    ACTIVE, PENDING, REJECTED = "", "pending", "rejected"

    def __init__(self, cards_src, field):
        self.base = cards_src / field

    def path(self, card_id, folder, suffix):
        return self.base / folder / (card_stem(card_id) + suffix)

    def files(self, card_id, folder):
        """The card's files, the card itself last."""
        found = (self.base / folder).glob(glob.escape(card_stem(card_id)) + ".*")
        return sorted(found, key=lambda path: (path.suffix == ".ron", path.name))

    def gather(self, card_id, target):
        """Move every file of the card to `target`.

        The card moves last, so a card in the active folder always has its proof beside it and an
        interrupted move is finished by the next call.
        """
        destination = self.base / target
        destination.mkdir(parents=True, exist_ok=True)
        for folder in (self.ACTIVE, self.PENDING, self.REJECTED):
            if folder == target:
                continue
            for path in self.files(card_id, folder):
                if (destination / path.name).exists():
                    raise CurationError(f"{path.name} exists in two card folders")
                path.replace(destination / path.name)

    def holds_approval(self, card_id):
        return all(self.path(card_id, self.ACTIVE, suffix).exists() for suffix in (".ron", ".approval.json"))


class Notes:
    """A card's notes file: the state on its first line, then dated entries."""

    def __init__(self, path):
        self.path = path

    def lines(self):
        return read_text(self.path).split("\n") if self.path.exists() else [""]

    def set_state(self, state):
        self._write([f"state: {state}", *self.lines()[1:]])

    def add_once(self, heading, day, entries):
        """Append an entry, unless one with this heading is already there."""
        lines = self.lines()
        if any(line.startswith(f"## {heading} ") for line in lines):
            return
        # One line per entry: a finding cannot start a heading of its own.
        bullets = [f"- {' '.join(entry.split())}" for entry in entries]
        self._write([*lines, f"## {heading} {day}", "", *bullets, ""])

    def _write(self, lines):
        text = "\n".join(lines)
        if not self.path.exists() or read_text(self.path) != text:
            atomic_write(self.path, text)


class CheckLog:
    """`reports/checks.tsv`: one row per attempt, replaced and never repeated."""

    def __init__(self, path):
        self.path = path

    def rows(self):
        if not self.path.exists():
            return []
        measures.check_entries(self.path)  # refuses a malformed or inconsistent log
        return list(measures.rows(self.path, *measures.CHECK_COLUMNS))

    def record(self, row):
        key = (row["card"], row["attempt"])
        rows = self.rows()
        kept = [dict(row) if (old["card"], old["attempt"]) == key else old for old in rows]
        if row not in kept:
            kept.append(row)
        if kept != rows:
            self._write(kept)

    def final_row(self, card_id):
        """The card's last row once its outcome is settled, else None."""
        rows = [row for row in self.rows() if row["card"] == card_id]
        return rows[-1] if rows and rows[-1]["outcome"] != REWRITE else None

    def _write(self, rows):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, measures.CHECK_COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        atomic_write(self.path, buffer.getvalue())


class Dossier:
    """A card's recorded look-up and reviews, kept beside it so that nothing is asked twice."""

    def __init__(self, path, card_id):
        self.path = path
        self.data = (json.loads(path.read_bytes()) if path.exists()
                     else {"card_id": card_id, "retraction": None, "reviews": []})

    def lookup(self):
        recorded = self.data["retraction"]
        return None if recorded is None else stored_retraction(recorded)

    def review(self, number):
        return next((review for review in self.data["reviews"] if review["attempt"] == number), None)

    def add(self, review, lookup):
        number = review.attempt.attempt
        if self.review(number) is not None:
            return
        self.data["retraction"] = None if lookup is None else lookup.to_dict()
        self.data["reviews"].append({
            "attempt": number, "outcome": review.outcome, "findings": list(review.findings),
            "mechanical_pass": review.mechanical_pass,
            "check_result": None if review.check is None else review.check.to_dict()})
        write_json(self.path, self.data)


# --- The run over one field.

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

    def approve(self, outcome, selected):
        """Write the proof, the signature and the state, then move the card where `build` reads it."""
        unsigned = self.card_path.read_bytes()
        check = outcome.check_result
        others = [*script_findings(self.bundle), selection_finding(selected, self.run.field),
                  signing_finding(check)]
        approval = approval_document(unsigned, outcome.attempts[-1].model, check, self.dossier.lookup(), others)
        signed = sign_card(unsigned, check.model, check.date)
        require_approval(signed, approval)
        write_json(self.card_path.with_suffix(".approval.json"), approval)
        atomic_write(self.card_path, signed.decode("utf-8"))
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
    approved: int
    short: dict[str, int]
    outcomes: tuple[CurateOutcome, ...]  # the passing cards this run selected from

    def __str__(self):
        return f"curate: {self.approved} approved, {sum(self.short.values())} short"


class FieldRun:
    """One curation run: judge every unfinished card, then sign the combination that is chosen."""

    def __init__(self, args, config, open_services, today):
        self.root, self.field = args.root, args.field
        self.tags, self.keep_per_tag = tuple(dict.fromkeys(args.tags)), args.keep_per_tag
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
        field_limits(self.field)  # an unsupported field must not cost anything
        existing = self.approved_profiles()
        records = self.shortlisted_records()
        self.report_undrafted(records)
        settled = (self.settle(record) for record in records if self.is_unfinished(record["id"]))
        pool = [passed for passed in settled if passed is not None]
        profiles = [read_profile(read_text(desk.card_path)) for desk, _ in pool]
        selection = choose(profiles, self.field, self.tags, self.keep_per_tag, existing)
        signed = [*existing, *selection.chosen]
        outcomes = tuple(self.close(desk, outcome, selection, signed) for desk, outcome in pool)
        return Tally(sum(count_for_tag(signed, self.field, tag) for tag in self.tags), selection.short,
                     outcomes)

    def close(self, desk, outcome, selection, signed):
        """Sign a chosen card; keep the others pending until every place is taken, then archive them."""
        if desk.card_id in {card.card_id for card in selection.chosen}:
            return desk.approve(outcome, signed)
        if any(selection.short.values()):
            return outcome
        return self.archive_surplus(outcome)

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
        """The field's candidates shortlisted for these tags, in ranked order."""
        return sorted((record for record in read_candidates(self.candidates)
                       if record["fields"] == self.field and record["shortlist"] in self.tags), key=rank_key)

    def is_unfinished(self, card_id):
        """True for a drafted card that is not signed."""
        return first_attempt_recorded(self.drafts, card_id) and not self.shelf.holds_approval(card_id)

    def report_undrafted(self, records):
        for record in records:
            if not first_attempt_recorded(self.drafts, record["id"]):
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
    parser.add_argument("--tags", type=csv_list, required=True)
    parser.add_argument("--keep-per-tag", type=positive_int, default=2)
    parser.add_argument("--game", type=Path, default=default_game(),
                        help="Aetherfall checkout (default: $PACKSMITH_GAME or ../aetherfall)")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--root", type=Path, default=Path("."))
    return parser.parse_args(argv)


def read_config(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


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
    for tag, missing in tally.short.items():
        if missing:
            print(f"{tag}: {missing} short", file=sys.stderr)
    print(tally)
    return int(any(tally.short.values()))


if __name__ == "__main__":
    raise SystemExit(curate_main(sys.argv[1:]))
