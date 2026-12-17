from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from approval import approval_matches
from budget import Budget
from check import (
    BUDGET_EXHAUSTED, FINAL_FINDINGS, NEVER_LAUNCHED, NO_WRAPPER_REPORT, card_digest, read_card,
    signed_card_digest,
)
from curate import FieldRun, curate_main, parse_args
from curation_files import write_json
from curation_run import only_run
from draft import INTERRUPTED, DraftAttempt, DraftResult
from harvest import ServerBusy, write_tsv
import measures
from one_rewrite import DraftUnavailable, LookupUnavailable, MechanicalCheckUnavailable, curate
from retraction import (
    FETCH_FAILED, INCOMPLETE, MALFORMED, NOT_HELD, OTHER_WORK, RetractionResult, retraction,
)
from selection import FullPack
from sources import RETRIES, SourceClient, atomic_write
from tests.curation_support import (
    CARD, CHECKED, CLEAN, COST, DRAFT_CONFIG, LOOKED_UP, ROOT, TAGS, CardCase, Workshop, answer_for,
    base_candidate, check_result, load_fixture, six_card_workshop, timing_out, unsigned_card_text,
)
from tests.test_check import Rig
from workshop_services import PacksmithCheck, default_game

SERVICE_ERRORS = ("exit 1", "timeout", "HTTP 429", "HTTP request or response failed", "Codex or staging unavailable")
SEVENTH = "arxiv:2401.00007"
SENTINEL = "sentinel-curate-key/test+42"
TASK_7_APPROVAL_KEYS = {
    "card_id", "rev", "card_digest", "signed_card_digest", "bundle_digest", "draft_model",
    "check_result", "retraction", "mechanical_pass", "checklist_findings"}
ATTEMPTS = load_fixture("attempts.json")


def failed_lookup(kind):
    notice = () if kind == "Crossref lookups disagree" else (f"{kind}:10.1/notice",)
    error = kind if not notice else None
    return RetractionResult(False, None, notice, (), error)


def unanswered_lookup(error=FETCH_FAILED, notices=()):
    return RetractionResult(False, None, notices, (), error)


class Fakes:
    """Counts what `curate` asks for; `checks` holds the failing numbers of each check in turn."""

    def __init__(self, card_path, checks=(), lookup=CLEAN, mechanical=(), rewrite="rewritten"):
        self.card_path, self.checks, self.lookup = card_path, list(checks), lookup
        self.mechanical, self.rewrite = list(mechanical), rewrite
        self.draft_calls = self.check_calls = self.lookup_calls = 0
        self.rewrite_findings, self.log_rows = None, []
        self.model = "fake-opus-v1"

    def draft(self, findings):
        self.draft_calls += 1
        self.rewrite_findings = list(findings)
        attempt = attempt_fixture(self.rewrite, self.card_path)
        if attempt.card_path:
            self.card_path.write_text(unsigned_card_text(), encoding="utf-8")
        return attempt

    def mechanical_check(self, attempt):
        return self.mechanical.pop(0) if self.mechanical else ()

    def check_model(self, attempt):
        self.check_calls += 1
        return check_result(Path(attempt.card_path), attempt.bundle_digest, attempt.attempt,
                            self.checks.pop(0), self.model)

    def look_up(self, candidate):
        self.lookup_calls += 1
        return self.lookup

    def record(self, review, lookup):
        self.log_rows.append(list(review.log_row().values()))


def attempt_fixture(name, card_path):
    attempt = DraftAttempt(**ATTEMPTS[name])
    return replace(attempt, card_path=str(card_path)) if attempt.card_path else attempt


class CurateCase(CardCase):
    def curate(self, attempt="drafted", **fakes):
        fakes = Fakes(self.card_path, **fakes)
        outcome = curate(base_candidate(), attempt_fixture(attempt, self.card_path), fakes.draft,
                         fakes.mechanical_check, fakes.check_model, fakes.look_up, fakes.record)
        return outcome, fakes


class OneRewrite(CurateCase):
    def test_first_pass_needs_no_redraft(self):
        outcome, fakes = self.curate(checks=[()])
        self.assertEqual((fakes.draft_calls, fakes.check_calls), (0, 1))
        self.assertEqual((outcome.state, outcome.draft_count, outcome.check_count, outcome.cost_usd),
                         ("pass", 1, 1, COST))
        self.assertEqual(outcome.card_path, str(self.card_path))
        self.assertIsNone(outcome.approval)  # pending until the selection passes item 24
        self.assertEqual([tag for tag, _ in outcome.supported_tags], ["weather"])
        self.assertIn("storm motion", outcome.supported_tags[0][1])
        self.assertEqual(fakes.log_rows, [[CARD, "1", "pass", "yes", "0.12", "1"]])

    def test_existing_first_attempt_then_rewrite_then_discard(self):
        outcome, fakes = self.curate(checks=[(10,), (11,)])
        self.assertEqual((fakes.draft_calls, fakes.check_calls, fakes.lookup_calls), (1, 2, 1))
        self.assertTrue(any(finding.startswith("checklist 10: ") for finding in fakes.rewrite_findings))
        self.assertEqual((outcome.state, outcome.check_result, outcome.card_path, outcome.approval),
                         ("discard", None, None, None))
        self.assertEqual([attempt.attempt for attempt in outcome.attempts], [1, 2])
        self.assertEqual(outcome.cost_usd, Decimal("0.24"))
        self.assertEqual(fakes.log_rows, [[CARD, "1", "rewrite", "yes", "0.12", "1"],
                                          [CARD, "2", "discard", "yes", "0.12", "1"]])

    def test_retry_passes_with_the_second_check_result(self):
        outcome, fakes = self.curate(checks=[(20,), ()])
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 2, "pass"))
        self.assertEqual((outcome.check_result.attempt, outcome.check_result.model), (2, "fake-opus-v1"))
        self.assertEqual([row[2] for row in fakes.log_rows], ["rewrite", "pass"])

    def test_missing_first_answer_gets_the_one_rewrite(self):
        outcome, fakes = self.curate("no_answer", checks=[()])
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 1, "pass"))
        self.assertEqual(fakes.rewrite_findings, ["discarded: no answer (empty result)"])
        self.assertEqual(fakes.log_rows[0], [CARD, "1", "rewrite", "no", "0", "1"])

    def test_absence_after_the_rewrite_discards(self):
        outcome, fakes = self.curate(checks=[(8,)], rewrite="rewrite_no_answer")
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 1, "discard"))
        self.assertEqual(fakes.log_rows[1], [CARD, "2", "discard", "no", "0", "1"])
        self.assertIn("no answer (empty result)", outcome.reason)

    def test_invalid_source_is_rejected_before_any_call(self):
        outcome, fakes = self.curate("source_failure")
        self.assertEqual((fakes.draft_calls, fakes.check_calls, fakes.lookup_calls), (0, 0, 0))
        self.assertEqual(outcome.state, "discard")
        self.assertEqual(fakes.log_rows, [[CARD, "1", "discard", "no", "0", "0"]])

    def test_adverse_or_disagreeing_lookup_rejects_without_rewrite(self):
        for kind in ("correction", "expression_of_concern", "retraction", "withdrawal",
                     "Crossref lookups disagree"):
            with self.subTest(kind):
                outcome, fakes = self.curate(lookup=failed_lookup(kind))
                self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (0, 0, "discard"))
                self.assertIn(kind, outcome.reason)
                self.assertEqual(fakes.log_rows, [[CARD, "1", "discard", "no", "0", "1"]])

    def test_a_lookup_without_an_answer_stops_and_judges_nothing(self):
        for error in (FETCH_FAILED, MALFORMED, OTHER_WORK, INCOMPLETE):
            with self.subTest(error):
                fakes = Fakes(self.card_path, lookup=unanswered_lookup(error))
                with self.assertRaisesRegex(LookupUnavailable, f"{CARD}.*{error}"):
                    curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                           fakes.mechanical_check, fakes.check_model, fakes.look_up, fakes.record)
                self.assertEqual((fakes.draft_calls, fakes.check_calls, fakes.log_rows), (0, 0, []))

    def test_a_notice_rejects_even_when_the_other_crossref_view_failed(self):
        outcome, fakes = self.curate(lookup=unanswered_lookup(notices=("retraction:10.1/notice",)))
        self.assertEqual((outcome.state, fakes.draft_calls, fakes.check_calls), ("discard", 0, 0))
        self.assertIn("retraction:10.1/notice", outcome.reason)

    def test_a_doi_crossref_does_not_hold_rejects_the_card(self):
        outcome, _ = self.curate(lookup=unanswered_lookup(NOT_HELD))
        self.assertEqual(outcome.state, "discard")
        self.assertIn(NOT_HELD, outcome.reason)

    def test_an_outage_stops_the_card_only_after_the_retries(self):
        requests = []

        def refused(url):
            requests.append(url)
            raise TimeoutError("slow")

        client = SourceClient(refused, lambda seconds: None, 0)
        fakes = Fakes(self.card_path)
        with self.assertRaises(LookupUnavailable):
            curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                   fakes.mechanical_check, fakes.check_model,
                   lambda candidate: retraction(candidate, client.get, LOOKED_UP), fakes.record)
        self.assertEqual(len(requests), 2 * (1 + RETRIES))  # both Crossref views
        self.assertEqual(fakes.log_rows, [])

    def test_a_crossref_that_stays_busy_stops_the_card_before_the_second_view(self):
        for status in (429, 503):
            with self.subTest(status=status):
                requests = []

                def busy(url):
                    requests.append(url)
                    raise HTTPError(url, status, "busy", {}, io.BytesIO())

                client = SourceClient(busy, lambda seconds: None, 0)
                fakes = Fakes(self.card_path)
                with self.assertRaisesRegex(ServerBusy, "api.crossref.org is still busy"):
                    curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                           fakes.mechanical_check, fakes.check_model,
                           lambda candidate: retraction(candidate, client.get, LOOKED_UP), fakes.record)
                self.assertEqual(len(requests), 1 + RETRIES)
                self.assertEqual((fakes.draft_calls, fakes.check_calls, fakes.log_rows), (0, 0, []))

    def test_mechanical_failure_spends_no_check_and_goes_to_the_rewrite(self):
        finding = "FAIL 30 arxiv:2401.00001 game.name: five words"
        outcome, fakes = self.curate(checks=[()], mechanical=[(finding,), ()])
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 1, "pass"))
        self.assertEqual(fakes.rewrite_findings, [finding])
        self.assertEqual(fakes.log_rows[0][2:5], ["rewrite", "no", "0"])
        outcome, fakes = self.curate(mechanical=[(finding,), (finding,)])
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 0, "discard"))

    def test_a_result_without_verdict_or_model_version_never_passes(self):
        passing = lambda attempt: check_result(self.card_path, attempt.bundle_digest, attempt.attempt)
        changes = {"no verdict": dict(passed=False, error="report missing or malformed", model=None,
                                      date=None, checklist_findings=(), sentence_findings=()),
                   "no model": dict(model=None), "no date": dict(date=None)}
        for name, change in changes.items():
            with self.subTest(name):
                fakes = Fakes(self.card_path)
                outcome = curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                                 fakes.mechanical_check, lambda attempt: replace(passing(attempt), **change),
                                 fakes.look_up, fakes.record)
                self.assertEqual((outcome.state, fakes.draft_calls), ("discard", 1))

    def test_an_unreported_cost_is_unknown_and_never_zero(self):
        fakes = Fakes(self.card_path)
        outcome = curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                         fakes.mechanical_check,
                         lambda attempt: check_result(self.card_path, attempt.bundle_digest, 1, cost=None),
                         fakes.look_up, fakes.record)
        self.assertIsNone(outcome.cost_usd)
        self.assertEqual(fakes.log_rows[0][4], "unknown")

    def test_a_check_that_never_launched_is_logged_as_not_called_and_free(self):
        for reason in sorted(NEVER_LAUNCHED):
            with self.subTest(reason):
                fakes = Fakes(self.card_path)
                refused = lambda attempt: replace(
                    check_result(self.card_path, attempt.bundle_digest, attempt.attempt, cost=None),
                    passed=False, error=reason)
                outcome = curate(base_candidate(), attempt_fixture("drafted", self.card_path), fakes.draft,
                                 fakes.mechanical_check, refused, fakes.look_up, fakes.record)
                self.assertEqual((outcome.state, outcome.check_count, outcome.cost_usd), ("discard", 0, 0))
                self.assertEqual(fakes.log_rows, [[CARD, "1", "rewrite", "no", "0", "1"],
                                                  [CARD, "2", "discard", "no", "0", "1"]])

    def test_an_interrupted_first_attempt_is_not_a_source_fault(self):
        interrupted = replace(attempt_fixture("source_failure", self.card_path), error=INTERRUPTED)
        fakes = Fakes(self.card_path)
        with self.assertRaisesRegex(DraftUnavailable, CARD):
            curate(base_candidate(), interrupted, fakes.draft, fakes.mechanical_check, fakes.check_model,
                   fakes.look_up, fakes.record)
        self.assertEqual((fakes.lookup_calls, fakes.log_rows), (0, []))

    def test_a_first_attempt_whose_service_failed_is_stopped_before_any_call(self):
        failed = replace(attempt_fixture("no_answer", self.card_path), service_failed=True)
        fakes = Fakes(self.card_path)
        with self.assertRaisesRegex(DraftUnavailable, CARD):
            curate(base_candidate(), failed, fakes.draft, fakes.mechanical_check, fakes.check_model,
                   fakes.look_up, fakes.record)
        self.assertEqual((fakes.lookup_calls, fakes.draft_calls, fakes.log_rows), (0, 0, []))

    def test_a_rewrite_from_another_bundle_is_not_checked(self):
        fakes = Fakes(self.card_path, checks=[(8,)])
        other = replace(attempt_fixture("rewritten", self.card_path), bundle_digest="sha256:" + "b" * 64)
        outcome = curate(base_candidate(), attempt_fixture("drafted", self.card_path), lambda findings: other,
                         fakes.mechanical_check, fakes.check_model, fakes.look_up, fakes.record)
        self.assertEqual((outcome.state, fakes.check_calls), ("discard", 1))

    def test_the_lookup_date_is_in_the_checked_bytes(self):
        outcome, _ = self.curate(checks=[()])
        card = read_card(self.card_path.read_bytes())
        self.assertEqual((card.retraction_checked_on, card.digest),
                         (LOOKED_UP, outcome.check_result.card_digest))


def short_workshop(test):
    """Five cards that pass, one giant-planets card short of a full selection."""
    workshop = Workshop(test)
    for number, tag in enumerate(("weather", "weather", "climate", "climate", "giant-planets"), 1):
        workshop.add(number, tag)
    return workshop


class CommandLine(unittest.TestCase):
    def test_six_approved_and_the_proof_beside_each(self):
        workshop = six_card_workshop(self)
        self.assertEqual(workshop.run(), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertEqual((workshop.cards(), workshop.cards("pending")), (list("123456"), []))
        for number in range(1, 7):
            card, sidecar = workshop.path(number, ".ron"), workshop.path(number, ".approval.json")
            approval = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertTrue(approval_matches(card, sidecar))
            self.assertEqual(set(approval), TASK_7_APPROVAL_KEYS)
            self.assertEqual([row["number"] for row in approval["checklist_findings"]], list(FINAL_FINDINGS))
            self.assertEqual({row["status"] for row in approval["checklist_findings"]}, {"pass"})
            self.assertEqual(approval["signed_card_digest"], signed_card_digest(card.read_bytes()))
            self.assertEqual(approval["card_digest"], card_digest(card.read_bytes()))
            self.assertEqual(approval["check_result"]["card_digest"], approval["card_digest"])
            notes = workshop.path(number, ".notes.md").read_text(encoding="utf-8")
            self.assertTrue(notes.startswith("state: approved\n"))
        self.assertEqual(workshop.log(), ["\t".join(measures.CHECK_COLUMNS)] + [
            f"arxiv:2401.{number:05d}\t1\tpass\tyes\t0.12\t1" for number in range(1, 7)])

    def test_a_rerun_repeats_no_call_and_changes_no_byte(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        workshop.add(7, "weather")
        workshop.failing["arxiv_2401.00007.ron", 1] = workshop.failing["arxiv_2401.00007.ron", 2] = (10,)
        first = workshop.run()
        before, opened = workshop.snapshot(), workshop.open_calls
        self.assertEqual(workshop.run(), first)
        self.assertEqual((workshop.calls, workshop.snapshot(), workshop.open_calls), ([], before, opened))
        self.assertEqual(workshop.cards("rejected"), ["7"])

    def test_the_alternate_combination_is_kept_and_the_surplus_archived(self):
        workshop = Workshop(self)
        for number, tag, effect in ((1, "weather", "bench_day"), (2, "weather", "bench_day"),
                                    (3, "climate", "bench_day"), (4, "climate", None), (5, "climate", None),
                                    (6, "giant-planets", None), (7, "giant-planets", None)):
            workshop.add(number, tag, effect)
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual((workshop.cards(), workshop.cards("rejected")), (list("124567"), ["3"]))
        self.assertIn("arxiv:2401.00003\t1\tsurplus\tyes\t0.12\t1", workshop.log())
        notes = workshop.path(3, ".notes.md", "rejected").read_text(encoding="utf-8")
        self.assertTrue(notes.startswith("state: rejected\n"))
        self.assertIn("surplus", notes)
        self.assertTrue(workshop.path(3, ".evidence.json", "rejected").exists())
        self.assertIn("first-check passes: 7", measures.checks_report(workshop.root / "reports/checks.tsv"))

    def test_the_outcomes_name_the_approval_or_the_surplus(self):
        workshop = six_card_workshop(self)
        workshop.add(7, "weather")
        args = parse_args(["--candidates", str(workshop.candidates), "--root", str(workshop.root),
                           "--field", "PLA", "--tags", ",".join(TAGS)])
        tally = FieldRun(args, {"draft": DRAFT_CONFIG}, workshop.services, lambda: CHECKED).execute()
        *signed, surplus = sorted(tally.outcomes, key=lambda outcome: outcome.card_id)
        for outcome in signed:
            self.assertEqual(outcome.state, "pass")
            self.assertTrue(approval_matches(outcome.card_path, outcome.approval))
        self.assertEqual((surplus.state, surplus.approval), ("surplus", None))
        self.assertTrue(Path(surplus.card_path).exists())

    def assert_stopped(self, workshop, *parts):
        """The run stopped for this reason, and no card was approved or discarded."""
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        for part in parts:
            self.assertIn(part, err)
        self.assertEqual((workshop.cards("rejected"), list(workshop.root.rglob("*.approval.json"))), ([], []))
        log = workshop.root / "reports/checks.tsv"
        self.assertNotIn("discard", log.read_text(encoding="utf-8") if log.exists() else "")

    def assert_nothing_signed(self, workshop, pending):
        self.assertEqual((workshop.cards(), workshop.cards("pending")), ([], list(pending)))
        self.assertEqual(list(workshop.root.rglob("*.approval.json")), [])
        for number in map(int, pending):
            self.assertIn(b'reviewed_by: ""', workshop.path(number, ".ron", "pending").read_bytes())
            self.assertTrue(workshop.path(number, ".evidence.json", "pending").exists())
            notes = workshop.path(number, ".notes.md", "pending").read_text(encoding="utf-8")
            self.assertTrue(notes.startswith("state: drafted\n"))

    def test_a_short_round_signs_nothing_and_a_later_round_signs_all_six(self):
        workshop = short_workshop(self)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (1, "curate: 0 approved, 1 short\n"))
        self.assertEqual(err, "giant-planets: 1 short\n5 passing cards stay pending and unsigned\n")
        self.assert_nothing_signed(workshop, "12345")
        short = workshop.snapshot()
        self.assertEqual(workshop.run(), (status, out, err))
        self.assertEqual((workshop.calls, workshop.snapshot()), ([], short))
        workshop.add(6, "giant-planets")
        self.assertEqual(workshop.run(), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertEqual({call[1] for call in workshop.calls}, {"arxiv:2401.00006", "arxiv_2401.00006.ron"})
        self.assertEqual((workshop.cards(), workshop.cards("pending")), (list("123456"), []))
        for number in range(1, 7):
            card, sidecar = workshop.path(number, ".ron"), workshop.path(number, ".approval.json")
            self.assertTrue(approval_matches(card, sidecar))

    def test_a_short_round_keeps_the_spare_passing_cards_and_archives_none(self):
        workshop = short_workshop(self)
        workshop.add(6, "weather")
        self.assertEqual(workshop.run()[:2], (1, "curate: 0 approved, 1 short\n"))
        self.assert_nothing_signed(workshop, "123456")
        self.assertEqual(workshop.cards("rejected"), [])
        workshop.add(7, "giant-planets")
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual((workshop.cards(), workshop.cards("rejected")), (list("123457"), ["6"]))
        self.assertIn("arxiv:2401.00006\t1\tsurplus\tyes\t0.12\t1", workshop.log())

    def test_a_run_for_the_short_tag_checks_its_cards_and_leaves_the_signing_to_the_full_command(self):
        workshop = Workshop(self)
        for number, tag in enumerate(("weather", "weather", "climate", "climate"), 1):
            workshop.add(number, tag)
        workshop.run()
        short_tag = ("--tags", "giant-planets")
        workshop.add(5, "giant-planets")
        self.assertEqual(workshop.run(*short_tag), (
            1, "curate: 0 approved, 1 short\n",
            "giant-planets: 1 short\n5 passing cards stay pending and unsigned\n"))
        self.assertIn(("check", "arxiv_2401.00005.ron", 1), workshop.calls)
        self.assert_nothing_signed(workshop, "12345")
        workshop.add(6, "giant-planets")
        status, out, err = workshop.run(*short_tag)
        self.assertEqual((status, out), (1, "curate: 0 approved, 0 short\n"))
        self.assertIn("--tags weather,climate,giant-planets --keep-per-tag 2", err)
        self.assertEqual({call[1] for call in workshop.calls}, {"arxiv:2401.00006", "arxiv_2401.00006.ron"})
        self.assert_nothing_signed(workshop, "123456")
        self.assertEqual(workshop.run(), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertEqual((workshop.calls, workshop.cards()), ([], list("123456")))
        self.assertEqual(workshop.run(*short_tag), (0, "curate: 6 approved, 0 short\n", ""))

    def test_one_place_for_one_tag_is_no_full_pack(self):
        workshop = Workshop(self)
        workshop.add(1, "weather")
        status, out, err = workshop.run("--tags", "weather", "--keep-per-tag", "1")
        self.assertEqual((status, out), (1, "curate: 0 approved, 5 short\n"))
        self.assertIn("weather: 1 short\nclimate: 2 short\ngiant-planets: 2 short\n", err)
        self.assert_nothing_signed(workshop, "1")

    def test_only_the_packs_own_tags_and_number_sign_a_complete_pack(self):
        workshop = six_card_workshop(self)
        for narrower in (("--keep-per-tag", "1"), ("--tags", "weather,climate"), ("--keep-per-tag", "3")):
            with self.subTest(narrower):
                self.assertEqual(workshop.run(*narrower)[0], 1)
                self.assertEqual(list(workshop.root.rglob("*.approval.json")), [])
        self.assertEqual(workshop.run("--tags", "giant-planets,weather,climate")[:2],
                         (0, "curate: 6 approved, 0 short\n"))

    def test_a_narrower_run_leaves_the_undrafted_and_unchecked_cards_of_other_tags_alone(self):
        workshop = six_card_workshop(self)
        workshop.rows.append(dict(workshop.rows[0], id="arxiv:2401.00009", source_id="2401.00009"))
        write_tsv(workshop.rows, workshop.candidates)
        _, _, err = workshop.run("--tags", "climate")
        self.assertEqual({call[1] for call in workshop.calls if call[0] == "look up"},
                         {"arxiv:2401.00003", "arxiv:2401.00004"})
        self.assertNotIn("00009", err)
        self.assertEqual(workshop.cards("pending"), ["3", "4"])

    def test_one_drafted_card_starts_a_live_run_with_the_full_command(self):
        workshop = Workshop(self)
        workshop.add(1, "weather")
        workshop.rows.append(dict(workshop.rows[0], id="arxiv:2401.00002", source_id="2401.00002"))
        write_tsv(workshop.rows, workshop.candidates)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (1, "curate: 0 approved, 5 short\n"))
        self.assertIn("arxiv:2401.00002: no recorded first attempt", err)
        self.assertEqual([call[0] for call in workshop.calls], ["look up", "mechanical", "check"])
        self.assert_nothing_signed(workshop, "1")

    def test_cards_that_break_the_pack_ratios_together_leave_the_round_short(self):
        workshop = Workshop(self)
        for number, tag, effect in ((1, "weather", "bench_day"), (2, "weather", "bench_day"),
                                    (3, "climate", "bench_day"), (4, "climate", None),
                                    (5, "giant-planets", None), (6, "giant-planets", None)):
            workshop.add(number, tag, effect)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (1, "curate: 0 approved, 1 short\n"))
        self.assertIn("climate: 1 short", err)
        self.assert_nothing_signed(workshop, "123456")

    def test_a_crossref_outage_stops_the_run_and_keeps_the_card(self):
        workshop = six_card_workshop(self)
        workshop.lookups["arxiv:2401.00002"] = unanswered_lookup()
        before = {suffix: workshop.path(2, suffix).read_bytes() for suffix in (".ron", ".notes.md")}
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        for part in ("arxiv:2401.00002", FETCH_FAILED):
            self.assertIn(part, err)
        self.assertEqual(workshop.calls[-1], ("look up", "arxiv:2401.00002"))
        self.assertEqual(workshop.log()[1:], ["arxiv:2401.00001\t1\tpass\tyes\t0.12\t1"])
        self.assertEqual({suffix: workshop.path(2, suffix).read_bytes() for suffix in before}, before)
        self.assertFalse(workshop.path(2, ".evidence.json").exists())
        self.assertEqual((workshop.cards("rejected"), list(workshop.root.rglob("*.approval.json"))), ([], []))
        workshop.lookups.clear()
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertNotIn(("look up", CARD), workshop.calls)

    def test_a_card_crossref_never_answers_can_be_set_aside_and_taken_up_again(self):
        """The steps README section 13 gives for it."""
        workshop = six_card_workshop(self)
        workshop.add(7, "weather")
        workshop.lookups["arxiv:2401.00002"] = unanswered_lookup()
        status, _, err = workshop.run()
        self.assertEqual(status, 2)
        self.assertIn("README", err)
        workshop.rows[1]["shortlist"] = ""
        write_tsv(workshop.rows, workshop.candidates)
        rejected = workshop.root / "cards-src/PLA/rejected"  # in the repository it always exists
        rejected.mkdir(exist_ok=True)
        for path in rejected.parent.glob("arxiv_2401.00002.*"):
            path.rename(rejected / path.name)
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual((workshop.cards(), workshop.cards("rejected")), (list("134567"), ["2"]))
        self.assertFalse(any("00002" in row for row in workshop.log()))
        workshop.rows[1]["shortlist"] = "weather"
        write_tsv(workshop.rows, workshop.candidates)
        workshop.lookups.clear()
        workshop.run()
        self.assertIn(("check", "arxiv_2401.00002.ron", 1), workshop.calls)

    def test_the_rewrite_gets_the_findings_and_both_attempts_are_kept(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertTrue(any(finding.startswith("checklist 10: ") for finding in workshop.findings))
        self.assertEqual(workshop.log()[1:3], ["arxiv:2401.00001\t1\trewrite\tyes\t0.12\t1",
                                               "arxiv:2401.00001\t2\tpass\tyes\t0.12\t1"])
        approval = json.loads(workshop.path(1, ".approval.json").read_text(encoding="utf-8"))
        self.assertEqual(approval["check_result"]["attempt"], 2)
        self.assertTrue(workshop.path(1, ".ron.2.bak").exists())
        evidence = json.loads(workshop.path(1, ".evidence.json").read_text(encoding="utf-8"))
        self.assertEqual([review["outcome"] for review in evidence["reviews"]], ["rewrite", "pass"])

    def test_rejected_cards_are_archived_with_their_reason(self):
        workshop = six_card_workshop(self)
        workshop.lookups["arxiv:2401.00002"] = failed_lookup("retraction")
        workshop.add(7, "weather", answer="")
        workshop.rewrites["arxiv:2401.00007"] = ""
        self.assertEqual(workshop.run()[:2], (1, "curate: 0 approved, 1 short\n"))
        self.assertEqual(workshop.cards("rejected"), ["2"])
        for number, reason in ((2, "retraction:10.1/notice"), (7, "no answer (empty result)")):
            notes = workshop.path(number, ".notes.md", "rejected").read_text(encoding="utf-8")
            self.assertTrue(notes.startswith("state: rejected\n"))
            self.assertIn(reason, notes)
            self.assertFalse(workshop.path(number, ".notes.md").exists())

    def test_a_hand_edited_draft_is_never_checked(self):
        workshop = six_card_workshop(self)
        card = workshop.path(1, ".ron")
        card.write_text(card.read_text(encoding="utf-8").replace("Turning Winds", "Mended Winds"), encoding="utf-8")
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertNotIn(("check", card.name, 1), workshop.calls)
        self.assertIn("differs from its recorded draft", workshop.findings[0])
        self.assertIn("Turning Winds", card.read_text(encoding="utf-8"))

    def test_a_workshop_fault_stops_the_run_and_costs_no_card_its_rewrite(self):
        workshop = six_card_workshop(self)
        workshop.check_error = BUDGET_EXHAUSTED
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("ask the owner", err)
        self.assertEqual([call[0] for call in workshop.calls], ["look up", "mechanical", "check"])
        self.assertFalse((workshop.root / "reports/checks.tsv").exists())
        workshop.check_error = None
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))

    def test_a_check_that_times_out_stops_the_run_and_costs_the_card_nothing(self):
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                workshop = six_card_workshop(self)
                if attempt == 2:
                    workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
                with patch.object(workshop, "check", timing_out(workshop.check, attempt)):
                    for _ in range(2):  # however often it times out
                        self.assert_stopped(workshop, CARD, "timed out", "full cap held",
                                            "raise [check].timeout_s before running again", "no file has to be removed")
                self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
                self.assertNotIn(("rewrite", CARD), workshop.calls)  # the recorded rewrite stands

    def test_a_first_draft_whose_service_failed_stops_the_run_until_it_is_drafted_again(self):
        for error in SERVICE_ERRORS:
            with self.subTest(error):
                workshop = six_card_workshop(self)
                workshop.rows.append(dict(workshop.rows[0], id=SEVENTH, source_id="2401.00007"))
                write_tsv(workshop.rows, workshop.candidates)
                workshop.record_draft(SEVENTH, DraftResult(error=error, called=True, service_failed=True))
                for _ in range(2):  # a rerun without the repair is stopped again
                    self.assert_stopped(workshop, SEVENTH, error, "drafts/arxiv_2401.00007.1.*", "draft.py")
                workshop.remove_attempt(SEVENTH, 1)
                workshop.draft(SEVENTH, answer_for("weather"))
                self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
                self.assertNotIn(("rewrite", SEVENTH), workshop.calls)

    def test_a_rewrite_whose_service_failed_stops_the_run_and_stays_open(self):
        for error in SERVICE_ERRORS:
            with self.subTest(error):
                workshop = six_card_workshop(self)
                workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
                failed = DraftResult(error=error, called=True, service_failed=True)

                def rewrite(card_id, findings):
                    workshop.record_draft(card_id, failed, rewrite=True, findings=findings)

                with patch.object(workshop, "rewrite", rewrite):
                    for _ in range(2):
                        self.assert_stopped(workshop, CARD, error, "drafts/arxiv_2401.00001.2.*",
                                            "run the same command again")
                workshop.remove_attempt(CARD, 2)
                self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
                self.assertIn(("rewrite", CARD), workshop.calls)
                self.assertNotIn(("check", "arxiv_2401.00001.ron", 1), workshop.calls)

    def test_a_rewrite_that_never_started_stops_the_run_and_keeps_the_card(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        unavailable = DraftResult(error="Codex or staging unavailable", service_failed=True)

        def rewrite(card_id, findings):
            workshop.record_draft(card_id, unavailable, rewrite=True, findings=findings)

        with patch.object(workshop, "rewrite", rewrite):
            status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        for part in (CARD, "Codex or staging unavailable", "drafts/arxiv_2401.00001.2.*"):
            self.assertIn(part, err)
        self.assertEqual((workshop.cards("rejected"), workshop.log()[1:]),
                         ([], ["arxiv:2401.00001\t1\trewrite\tyes\t0.12\t1"]))
        for path in (workshop.root / "drafts").glob("arxiv_2401.00001.2.*"):
            path.unlink()
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertIn(("rewrite", CARD), workshop.calls)
        self.assertNotIn(("check", "arxiv_2401.00001.ron", 1), workshop.calls)

    def test_a_rewrite_stopped_after_its_backup_recovers_as_the_message_says(self):
        card_writes = {"before the new card": lambda path, text: None, "after the new card": atomic_write}
        for moment, write_card in card_writes.items():
            with self.subTest(moment):
                workshop = six_card_workshop(self)
                workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
                card, backup = workshop.path(1, ".ron"), workshop.path(1, ".ron.2.bak")

                def stopped_write(path, text):
                    if path != card:
                        return atomic_write(path, text)
                    write_card(path, text)
                    raise KeyboardInterrupt

                with patch("draft.atomic_write", stopped_write), self.assertRaises(KeyboardInterrupt):
                    workshop.run()
                first_draft = backup.read_bytes()
                status, out, err = workshop.run()
                self.assertEqual((status, out), (2, ""))
                for part in ("drafts/arxiv_2401.00001.2.*", "arxiv_2401.00001.ron.2.bak",
                             "delete arxiv_2401.00001.ron", "rename the backup"):
                    self.assertIn(part, err)
                for path in (workshop.root / "drafts").glob("arxiv_2401.00001.2.*"):
                    path.unlink()
                card.unlink()
                backup.rename(card)
                self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
                self.assertEqual(backup.read_bytes(), first_draft)

    def test_an_interrupted_first_attempt_stops_the_run_and_can_be_drafted_again(self):
        workshop = six_card_workshop(self)
        workshop.rows.append(dict(workshop.rows[0], id="arxiv:2401.00007", source_id="2401.00007"))
        write_tsv(workshop.rows, workshop.candidates)
        with patch("draft.prepared_bundle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            workshop.draft("arxiv:2401.00007", answer_for("weather"))
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        for part in ("arxiv:2401.00007", "interrupted", "drafts/arxiv_2401.00007.1.*", "draft.py"):
            self.assertIn(part, err)
        self.assertEqual(workshop.cards("rejected"), [])
        self.assertFalse(any("00007" in row for row in workshop.log()))
        for path in (workshop.root / "drafts").glob("arxiv_2401.00007.1.*"):
            path.unlink()
        workshop.draft("arxiv:2401.00007", answer_for("weather"))
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))

    def test_an_interrupted_approval_is_finished_without_new_calls(self):
        workshop = six_card_workshop(self)
        workshop.run()
        approved = workshop.snapshot()
        workshop.path(4, ".ron", "pending").parent.mkdir(exist_ok=True)
        workshop.path(4, ".ron").replace(workshop.path(4, ".ron", "pending"))  # the card file moves last
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual((workshop.calls, workshop.snapshot()), ([], approved))

    def test_a_signing_stopped_part_way_is_finished_by_the_next_run(self):
        uninterrupted, workshop = six_card_workshop(self), six_card_workshop(self)
        uninterrupted.run()
        expected = {path.relative_to(uninterrupted.root): data for path, data in uninterrupted.snapshot().items()}
        sidecars = []

        def failing_write(path, value):
            sidecars.append(path)
            if len(sidecars) == 4:
                raise OSError("disk full")
            write_json(path, value)

        with patch("curation_run.write_json", failing_write):
            self.assertEqual(workshop.run()[:2], (2, ""))
        self.assertEqual((workshop.cards(), workshop.cards("pending")), (list("123"), list("456")))
        self.assertEqual(workshop.run(), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertEqual(workshop.calls, [])
        self.assertEqual({path.relative_to(workshop.root): data for path, data in workshop.snapshot().items()},
                         expected)

    def test_a_run_stopped_at_any_file_move_is_finished_by_the_next(self):
        one_place = ("--tags", "weather", "--keep-per-tag", "1")
        self.enterContext(patch.dict("selection.FULL_PACKS", PLA=FullPack(("weather",), 1)))
        replace_file = Path.replace

        def finished_after(stop_at):
            """The files left when move number `stop_at` fails and the command is run again."""
            workshop = Workshop(self)
            workshop.add(1, "weather")
            workshop.add(2, "weather")
            moves = []

            def failing_replace(path, target):
                moves.append(target)
                if len(moves) == stop_at:
                    raise OSError("stopped")
                return replace_file(path, target)

            with patch.object(Path, "replace", failing_replace):
                stopped = workshop.run(*one_place)[0] == 2
            active = workshop.path(1, ".ron")
            if active.exists() and b'reviewed_by: ""' not in active.read_bytes():
                self.assertTrue(approval_matches(active, active.with_suffix(".approval.json")))
                self.assertTrue(workshop.path(1, ".notes.md").read_text(encoding="utf-8")
                                .startswith("state: approved\n"))
            self.assertEqual(workshop.run(*one_place)[:2], (0, "curate: 1 approved, 0 short\n"))
            return stopped, {str(path.relative_to(workshop.root)): data
                             for path, data in workshop.snapshot().items()}

        _, expected = finished_after(0)
        stop_at, stopped = 0, True
        while stopped:
            stop_at += 1
            with self.subTest(stop_at=stop_at):
                stopped, files = finished_after(stop_at)
                self.assertEqual(files, expected)
        self.assertGreater(stop_at, 20)

    def test_an_interrupted_rewrite_is_checked_and_not_drafted_again(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        with patch.object(workshop, "packsmith_check", side_effect=[(), MechanicalCheckUnavailable("stop")]):
            self.assertEqual(workshop.run()[0], 2)
        self.assertEqual(workshop.log()[1:], ["arxiv:2401.00001\t1\trewrite\tyes\t0.12\t1"])
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertNotIn(("rewrite", CARD), workshop.calls)
        self.assertNotIn(("check", "arxiv_2401.00001.ron", 1), workshop.calls)

    def test_a_changed_approved_card_stops_the_run(self):
        workshop = six_card_workshop(self)
        workshop.run()
        card = workshop.path(1, ".ron")
        card.write_bytes(card.read_bytes() + b" ")
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("arxiv_2401.00001.ron", err)

    def test_one_pending_card_changed_after_its_check_leaves_all_six_unsigned(self):
        workshop = short_workshop(self)
        workshop.run()
        card = workshop.path(3, ".ron", "pending")
        card.write_bytes(card.read_bytes().replace(b"Turning Winds", b"Mended Winds"))
        workshop.add(6, "giant-planets")
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("card_digest", err)
        self.assert_nothing_signed(workshop, "123456")

    def test_a_secret_from_a_tool_or_checker_is_never_kept(self):
        workshop = six_card_workshop(self)
        workshop.mechanical["arxiv_2401.00001.ron"] = (f"FAIL 30 {SENTINEL}",)
        leaking = check_result

        def leaky(*args, **kwargs):
            result = leaking(*args, **kwargs)
            if "00002" not in str(args[0]):
                return result
            rows = [dict(row, reason=SENTINEL) for row in result.checklist_findings]
            return replace(result, checklist_findings=tuple(rows))

        with patch.dict(os.environ, {"PACKSMITH_TEST_API_KEY": SENTINEL}), \
                patch("tests.curation_support.check_result", leaky):
            _, out, err = workshop.run()
        for path, data in workshop.snapshot().items():
            self.assertNotIn(SENTINEL.encode(), data, path)
        self.assertNotIn(SENTINEL, out + err)
        self.assertEqual(workshop.cards("rejected"), ["1", "2"])
        self.assertIn("withheld", workshop.path(2, ".notes.md", "rejected").read_text(encoding="utf-8"))

    def test_a_card_without_a_first_attempt_is_reported_and_not_drafted(self):
        workshop = six_card_workshop(self)
        workshop.rows.append(dict(workshop.rows[0], id="arxiv:2401.00009", source_id="2401.00009"))
        write_tsv(workshop.rows, workshop.candidates)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual(err.count("arxiv:2401.00009: no recorded first attempt"), 1)

    def test_a_source_changed_since_the_first_attempt_is_not_redrafted(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        workshop.rows[0] = dict(workshop.rows[0], abstract="Another abstract.")
        write_tsv(workshop.rows, workshop.candidates)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("source changed", err)
        self.assertNotIn(("rewrite", CARD), workshop.calls)

    def test_a_second_run_at_the_same_time_is_refused(self):
        workshop = six_card_workshop(self)
        with only_run(workshop.root / "cards-src"):
            status, out, err = workshop.run()
        self.assertEqual((status, out, workshop.calls), (2, "", []))
        self.assertIn("another curation run", err)

    def test_a_malformed_attempt_record_stops_the_run(self):
        workshop = six_card_workshop(self)
        (workshop.root / "drafts/arxiv_2401.00001.1.attempt.json").write_text('{"card": 1}', encoding="utf-8")
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("arxiv_2401.00001.1.attempt.json", err)

    def test_engineering_is_refused_before_any_work(self):
        workshop = six_card_workshop(self)
        before = workshop.snapshot()
        status, out, err = workshop.run("--field", "ENG")
        self.assertEqual((status, out, workshop.calls, workshop.snapshot()), (2, "", [], before))
        self.assertIn("ENG", err)


class LiveServices(unittest.TestCase):
    """The live wiring, with every function that would start a tool or a request replaced."""

    def config(self, **check):
        tables = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
        tables["harvest"]["contact"] = "team@example.test"
        tables["check"].update(check)
        return tables

    def run_live(self, workshop, config):
        game = workshop.root / "game"
        game.mkdir(exist_ok=True)
        (game / "Cargo.toml").touch()
        argv = ["--candidates", str(workshop.candidates), "--root", str(workshop.root), "--field", "PLA",
                "--tags", ",".join(TAGS), "--game", str(game)]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = curate_main(argv, config)
        return status, out.getvalue(), err.getvalue()

    def test_a_missing_cap_is_refused_before_any_request_or_write(self):
        workshop = six_card_workshop(self)
        before = workshop.snapshot()
        with patch("workshop_services.urlopen_fetch") as fetch:
            status, out, err = self.run_live(workshop, self.config())
        fetch.assert_not_called()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("cap", err)
        after = {path: data for path, data in workshop.snapshot().items() if path.name != "Cargo.toml"}
        self.assertEqual(after, before)

    def test_each_service_gets_its_own_table_and_the_findings(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        config = self.config(cap="0.75")

        def check(card_path, bundle, table, attempt):
            self.assertIs(table, config["check"])
            return workshop.check(card_path, bundle, attempt)

        def rewrite(card_id, candidates, root, drafts, table, today, **options):
            self.assertIs(table, config["draft"])
            self.assertTrue(options["rewrite"])
            workshop.rewrite(card_id, options["findings"])

        with (patch("workshop_services.urlopen_fetch"), patch("workshop_services.check_card", check),
              patch("workshop_services.run_attempt", rewrite),
              patch("workshop_services.PacksmithCheck.findings", return_value=()),
              patch("workshop_services.retraction", lambda candidate, fetch, today: workshop.look_up(candidate))):
            self.assertEqual(self.run_live(workshop, config), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertTrue(any(finding.startswith("checklist 10: ") for finding in workshop.findings))

    def run_with_wrapper(self, workshop, config):
        """The live wiring with the real `check_card`, whose wrapper and Claude are `Rig`'s fakes."""
        def rewrite(card_id, candidates, root, drafts, table, today, **options):
            workshop.rewrite(card_id, options["findings"])

        workshop.calls.clear()
        with (patch("workshop_services.urlopen_fetch"), patch("workshop_services.run_attempt", rewrite),
              patch("workshop_services.PacksmithCheck.findings", return_value=()),
              patch("workshop_services.retraction", lambda candidate, fetch, today: workshop.look_up(candidate))):
            return self.run_live(workshop, config)

    def budgeted(self, rig):
        budget = Budget(rig.dir / "budget.sqlite", Decimal("15"))
        budget.initialize()
        return budget, self.config(**rig.table(budget_usd="15", ledger=str(budget.ledger)))

    def test_a_wrapper_refusal_stops_the_run_and_charges_no_card(self):
        for exit_code, streams in ((2, {"stdout": "refused: $200.00 used this month"}),
                                   (1, {"stderr": "error: no key file at /no/key"})):
            with self.subTest(exit_code=exit_code):
                workshop = six_card_workshop(self)
                rig = Rig(self, dict(streams, exit_code=exit_code))
                budget, config = self.budgeted(rig)
                status, out, err = self.run_with_wrapper(workshop, config)
                self.assertEqual((status, out), (2, ""))
                self.assertTrue(err.startswith(f"curate: {CARD}: {NO_WRAPPER_REPORT}; "), err)
                self.assertIsNotNone(rig.call())
                self.assertEqual(workshop.calls, [("look up", CARD)])  # no rewrite and no second card
                self.assertFalse((workshop.root / "reports/checks.tsv").exists())
                self.assertEqual(workshop.cards("rejected"), [])
                self.assertEqual(budget.remaining(), 15)
                rig.behave(load_fixture("check_pass.json"))
                self.assertEqual(self.run_with_wrapper(workshop, config)[:2],
                                 (0, "curate: 6 approved, 0 short\n"))

    def test_a_paid_check_is_logged_when_its_charge_cannot_be_settled(self):
        workshop = six_card_workshop(self)
        budget, config = self.budgeted(Rig(self))
        with patch.object(Budget, "settle", side_effect=sqlite3.OperationalError("database is locked")), \
                self.assertLogs("check", "WARNING") as logs:
            self.assertEqual(self.run_with_wrapper(workshop, config)[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual(len(logs.output), 6)
        self.assertEqual([row.split("\t")[2:5] for row in workshop.log()[1:]], [["pass", "yes", "0.12"]] * 6)
        self.assertEqual(budget.remaining(), Decimal("10.50"))  # six full caps of 0.75 stay held

    def test_a_missing_table_is_named(self):
        for name in ("draft", "check", "harvest"):
            with self.subTest(name):
                config = self.config(cap="0.75")
                del config[name]
                status, out, err = self.run_live(six_card_workshop(self), config)
                self.assertEqual((status, out, err), (2, "", f"curate: the configuration has no [{name}] table\n"))


class MechanicalAdapter(CurateCase):
    def run_with(self, exit_code, stdout):
        def run(argv, **options):
            self.argv, self.options = argv, options
            cards_src = Path(argv[argv.index("check") + 1])
            self.copied = [path.relative_to(cards_src) for path in cards_src.rglob("*.ron")]
            return subprocess.CompletedProcess(argv, exit_code, stdout, "")

        with patch.dict(os.environ, {"OPENAI_API_KEY": SENTINEL}):
            return PacksmithCheck(Path("game"), "PLA", Path("c.tsv"), Path("tables"), run)(self.card_path)

    def test_only_this_card_is_checked_and_no_key_is_passed(self):
        self.assertEqual(self.run_with(0, "checked 1 cards: 1 pass, 0 fail\n"), ())
        self.assertEqual(self.copied, [Path("PLA/arxiv_2401.00001.ron")])
        self.assertIn("--locked", self.argv)  # never rewrites the game's lockfile
        self.assertNotIn(SENTINEL, repr(self.options["env"]))

    def test_the_tool_runs_in_the_game_checkout_on_absolute_paths(self):
        self.run_with(0, "checked 1 cards: 1 pass, 0 fail\n")
        self.assertEqual(self.options["cwd"], Path("game"))  # where rustup finds rust-toolchain.toml
        here = Path.cwd()
        for option, path in (("--manifest-path", "game/Cargo.toml"), ("--candidates", "c.tsv"),
                             ("--tables", "tables"), ("--data", "game/data")):
            self.assertEqual(self.argv[self.argv.index(option) + 1], str(here / path))
        self.assertTrue(Path(self.argv[self.argv.index("check") + 1]).is_absolute())

    def test_findings_are_returned_and_a_broken_tool_is_not_a_finding(self):
        line = "FAIL 30 arxiv:2401.00001 game.name: too long"
        self.assertEqual(self.run_with(1, f"{line}\nchecked 1 cards: 0 pass, 1 fail\n"), (line,))
        for exit_code, stdout in ((101, ""), (2, ""), (0, ""), (0, "checked 0 cards: 0 pass, 0 fail\n"),
                                  (1, "checked 1 cards: 0 pass, 1 fail\n")):
            with self.subTest(exit_code=exit_code, stdout=stdout), self.assertRaises(MechanicalCheckUnavailable):
                self.run_with(exit_code, stdout)

    def test_the_game_checkout_comes_from_the_environment_or_the_sibling(self):
        with patch.dict(os.environ, {"PACKSMITH_GAME": "/elsewhere"}):
            self.assertEqual(default_game(), Path("/elsewhere"))
        with patch.dict(os.environ):
            os.environ.pop("PACKSMITH_GAME", None)
            self.assertEqual(default_game(), ROOT.parent / "aetherfall")


if __name__ == "__main__":
    unittest.main()
