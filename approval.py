"""The signing of a checked card, and the Task 7 approval that binds its bytes to their evidence.

An imported helper: it reads and judges card bytes and sidecars and prints nothing. The same rules
write an approval and verify it, so a signed card and its sidecar cannot drift apart.
"""

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from check import (
    INDEPENDENT_FINDINGS, RETRACTION_LINE, SIGNATURE_KEYS, CheckResult, Verdict, card_digest, checklist_row,
    final_checklist, read_card, require_attempt, rows_of, sentence_row, signature_value_span,
    signed_card_digest, split_lines, verdict_problems,
)
from draft import ron_str
from retraction import RetractionResult, is_date
from sources import DIGEST, atomic_write


APPROVAL_KEYS = ("card_id", "rev", "card_digest", "signed_card_digest", "bundle_digest", "draft_model",
                 "check_result", "retraction", "mechanical_pass", "checklist_findings")


class ApprovalInvalid(ValueError):
    """An approval cannot be made from, or does not prove, these card bytes."""


# --- What the script writes into a card: the look-up date before its check, the signature after it.

def stamp_lookup_date(card_path, looked_up_on):
    """Write the clean look-up date into the unsigned card, the last provenance before its check."""
    text = card_path.read_bytes().decode("utf-8")
    stamped = with_lookup_date(text, looked_up_on)
    if stamped != text:
        atomic_write(card_path, stamped)


def with_lookup_date(text, looked_up_on):
    lines = list(RETRACTION_LINE.finditer(text))
    if len(lines) != 1:
        raise ApprovalInvalid("card needs exactly one retraction_checked_on line")
    start, end = lines[0].span(1)
    return text[:start] + looked_up_on + text[end:]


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


# --- The sidecar.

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
    require_attempt(check.attempt)
    verdict = Verdict(check.sentence_findings, check.checklist_findings)
    if (check.passed is not True or check.error is not None or verdict_problems(verdict, card.primer)
            or not isinstance(check.model, str) or not check.model.strip() or not is_date(check.date)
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


# --- The findings that the script proves itself.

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


def signing_finding(check):
    return passed_finding(25, f"Mechanical check, independent check ({check.model}, {check.date}) and "
                              f"retraction look-up all passed for {check.card_digest}.")
