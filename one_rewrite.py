"""The rule that gives a checked card one rewrite at most, and the log row of each of its attempts.

An imported helper: it decides and prints nothing. `curate` is told how to draft, check, look up and
record, so every card, whatever its source, is judged by this one copy of the rule.
"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from approval import stamp_lookup_date
from attempts import card_stem
from check import NEVER_LAUNCHED, CheckResult, sentence_row_problems
from curation_files import DISCARD, PASS, REWRITE, read_text
from draft import INTERRUPTED, DraftAttempt
import measures
from selection import read_profile


FAILED_OUTCOME = {1: REWRITE, 2: DISCARD}  # the first failure earns the one rewrite
# How each attempt is made again once its files are removed.
REDRAFT = {1: "draft this card again (draft.py, or primers.py for a Primer)", 2: "run the same command again"}
OTHER_BUNDLE = "the rewrite did not use the first attempt's source bundle"


class CurationError(Exception):
    """The run cannot go on; the message is safe to print."""


class DraftUnavailable(CurationError):
    """A recorded attempt was cut short or its drafting service failed, which says nothing about the card."""


class LookupUnavailable(CurationError):
    """The retraction look-up got no usable answer, which says nothing about the card."""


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
            f"unsigned card and notes it left, then {REDRAFT[1]}")


def require_draft_service(attempt):
    """A drafting service that failed is no evidence against the card, so the attempt is made again."""
    if attempt.service_failed:
        raise DraftUnavailable(
            f"{attempt.card_id}: the drafting service failed during attempt {attempt.attempt} ({attempt.error}); "
            f"fix the cause, remove drafts/{card_stem(attempt.card_id)}.{attempt.attempt}.* and "
            f"{REDRAFT[attempt.attempt]}")


def require_answered(card_id, lookup):
    """A service being out is no evidence against the source, so the card waits for the next run."""
    if lookup.unanswered:
        raise LookupUnavailable(
            f"{card_id}: {lookup_reason(lookup)}; the card was not judged. Run curate.py (primers.py "
            "for a Primer) again later. If it is never answered, README section 13 says how to set the card aside")


def require_started(rewrite):
    """A rewrite without a model run is the workshop's fault and does not use up the card's one rewrite.

    One stopped while it wrote its files can leave the first draft's backup, which would block the
    next rewrite. The card may still be the same file as the backup, which `mv` refuses to overwrite.
    """
    if rewrite.draft_runs == 0:
        stem = card_stem(rewrite.card_id)
        raise DraftUnavailable(
            f"{rewrite.card_id}: the rewrite recorded no model run ({rewrite.error}); fix the cause, remove "
            f"drafts/{stem}.2.* and run the same command again. If {stem}.ron.2.bak is beside the card, it "
            f"is the first draft: before that run, delete {stem}.ron and rename the backup to {stem}.ron")


def curate(candidate, first_attempt, draft, mechanical_check, check_model, retraction, record):
    """Take one card from its recorded first attempt to a pass or a discard.

    `draft(findings)` writes the one rewrite, `mechanical_check(attempt)` returns findings,
    `check_model(attempt)` a CheckResult and `retraction(candidate)` a RetractionResult.
    `record(review, lookup)` keeps each review before the next step. An attempt that never ran to
    its end, or whose drafting service failed, raises DraftUnavailable, and a look-up that got no
    answer LookupUnavailable.
    """
    require_finished(first_attempt)
    require_draft_service(first_attempt)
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
        require_draft_service(rewritten)
        reviews.append(review(rewritten))
    return outcome_of(reviews)


def rejected(attempt, reason, lookup, record):
    """A source fault ends the card: no rewrite can repair it."""
    review = AttemptReview(attempt, DISCARD, (reason,))
    record(review, lookup)
    return outcome_of([review])
