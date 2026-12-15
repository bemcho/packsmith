from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from check import (
    BUDGET_EXHAUSTED, FINAL_FINDINGS, NEVER_LAUNCHED, NO_WRAPPER_REPORT, Receipt, Verdict, build_result, card_digest, read_card,
    read_card_file, signed_card_digest, summary, verdict_problems,
)
from budget import Budget
from curate import (
    CardProfile, CurationError, DraftUnavailable, FieldRun, MechanicalCheckUnavailable, PacksmithCheck, SelectionUnsupported,
    Services, approval_matches, choose, curate, curate_main, default_game, ratios, read_profile,
    only_run, parse_args, sign_card, stamp_lookup_date, with_lookup_date,
)
from draft import INTERRUPTED, DraftAttempt, DraftResult, read_candidate, run_attempt, skeleton
from harvest import write_tsv
import measures
from retraction import RetractionResult
from sources import source_bundle
from tests.test_check import Rig

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
CARD = "arxiv:2401.00001"
DAY = "2026-12-20"
LOOKED_UP = "2026-12-21"
CHECKED = "2026-12-22"
TAGS = ("weather", "climate", "giant-planets")
COST = Decimal("0.12")
SENTINEL = "sentinel-curate-key/test+42"
TASK_7_APPROVAL_KEYS = {
    "card_id", "rev", "card_digest", "signed_card_digest", "bundle_digest", "draft_model",
    "check_result", "retraction", "mechanical_pass", "checklist_findings"}
CLEAN = RetractionResult(True, LOOKED_UP, (), ("arxiv:2401.00001:withdrawn=no",), None)


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


ATTEMPTS = load_fixture("attempts.json")
ANSWER = load_fixture("draft_answer.json")
DRAFT_CONFIG = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["draft"]


def base_candidate():
    return read_candidate(FIXTURES / "candidate.tsv", CARD)


def unsigned_card_text():
    candidate = base_candidate()
    bundle = source_bundle(candidate, DRAFT_CONFIG, Path("papers"))
    return skeleton(candidate, ANSWER, "fake-sol-v1", DAY, bundle=bundle)


def check_result(card_path, bundle_digest, attempt, failing=(), model="fake-opus-v1", cost=COST):
    """A CheckResult made by check.py's own rules, with the numbered findings failing."""
    verdict = load_fixture("check_pass.json")["verdict"]
    rows = [dict(row, status="fail" if row["number"] in failing else row["status"])
            for row in verdict["checklist_findings"]]
    judged = Verdict(tuple(verdict["sentence_findings"]), tuple(rows))
    return build_result(read_card_file(card_path), bundle_digest, attempt, Receipt(model, cost),
                        judged, summary(verdict_problems(judged, False)), lambda: CHECKED)


def failed_lookup(kind):
    notice = () if kind == "Crossref lookups disagree" else (f"{kind}:10.1/notice",)
    error = kind if not notice else None
    return RetractionResult(False, None, notice, (), error)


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


class CurateCase(unittest.TestCase):
    def setUp(self):
        self.card_path = Path(self.enterContext(TemporaryDirectory())) / "arxiv_2401.00001.ron"
        self.card_path.write_text(unsigned_card_text(), encoding="utf-8")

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
        self.assertEqual(fakes.rewrite_findings, ["discarded: no answer (timeout)"])
        self.assertEqual(fakes.log_rows[0], [CARD, "1", "rewrite", "no", "0", "1"])

    def test_absence_after_the_rewrite_discards(self):
        outcome, fakes = self.curate(checks=[(8,)], rewrite="rewrite_no_answer")
        self.assertEqual((fakes.draft_calls, fakes.check_calls, outcome.state), (1, 1, "discard"))
        self.assertEqual(fakes.log_rows[1], [CARD, "2", "discard", "no", "0", "1"])
        self.assertIn("no answer (exit 1)", outcome.reason)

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


class Signing(CurateCase):
    def test_signing_changes_just_the_two_values(self):
        stamp_lookup_date(self.card_path, LOOKED_UP)
        unsigned = self.card_path.read_bytes()
        signed = sign_card(unsigned, "fake-opus-v1", CHECKED)
        changed = [(old, new) for old, new in zip(unsigned.split(b"\n"), signed.split(b"\n"), strict=True)
                   if old != new]
        self.assertEqual(changed, [
            (b'        reviewed_by: "",', b'        reviewed_by: "fake-opus-v1",'),
            (b'        reviewed_on: "",', b'        reviewed_on: "2026-12-22",')])
        self.assertEqual(card_digest(signed), card_digest(unsigned))
        self.assertEqual(sign_card(signed, "fake-opus-v1", CHECKED), signed)

    def test_a_value_that_breaks_the_signature_line_is_refused(self):
        for model in ('fake"model', "fake\nmodel", "modèle", "back\\slash"):
            with self.subTest(model), self.assertRaises(ValueError):
                sign_card(self.card_path.read_bytes(), model, CHECKED)

    def test_the_shared_game_fixture_is_signed_byte_for_byte(self):
        game = Path(os.environ.get("PACKSMITH_GAME", ROOT.parent / "aetherfall"))
        fixture = json.loads((game / "crates/af_packsmith/tests/fixtures/approval_digest.json")
                             .read_text(encoding="utf-8"))
        signed = sign_card(fixture["unsigned_card"].encode("utf-8"), "Check Model 2.1 (fixture)", "2026-12-12")
        self.assertEqual(signed, fixture["signed_card"].encode("utf-8"))


def profile(number, tag, *effects, field="PLA", tier=2):
    """A card with one use in each of three areas; `effects` are (area, effect) pairs."""
    chosen = dict(effects)
    return CardProfile(f"c{number}", field, tier, (tag,),
                       tuple((area, chosen.get(area, "")) for area in ("Science", "People", "Planet")))


BENCH_DAY = ("Science", "BenchDayDiscount(fields: [PLA], tiers: [2, 3], percent: 15)")
HEADROOM = ("People", "Headroom(20)")
PER_MENDING = ("Planet", "RemainingPerMending(2)")


class Choose(unittest.TestCase):
    def choose(self, cards, existing=(), tags=TAGS, keep=2):
        selection = choose(cards, "PLA", tags, keep, existing)
        return [card.card_id for card in selection.chosen], selection.short

    def six(self, *changed):
        cards = {number: profile(number, tag) for number, tag in enumerate(
            ("weather", "weather", "climate", "climate", "giant-planets", "giant-planets"), 1)}
        cards.update({int(card.card_id[1:]): card for card in changed})
        return list(cards.values())

    def test_two_per_tag_in_ranked_order(self):
        cards = [*self.six(), profile(7, "weather")]
        self.assertEqual(self.choose(cards), (["c1", "c2", "c3", "c4", "c5", "c6"],
                                              dict.fromkeys(TAGS, 0)))

    def test_each_planetary_limit_moves_the_choice_to_an_alternate(self):
        spare = profile(7, "climate")
        for name, effect, allowed in (("bench-day Methods", BENCH_DAY, 2), ("Headroom", HEADROOM, 1),
                                      ("per-Mending", PER_MENDING, 1)):
            with self.subTest(name):
                tags = ("weather", "weather", "climate")
                limited = [profile(number, tags[number - 1], effect) for number in range(4 - allowed, 4)]
                within = self.six(*limited)
                self.assertEqual(self.choose([*within, spare])[0], ["c1", "c2", "c3", "c4", "c5", "c6"])
                over = self.six(*limited, profile(3 - allowed, tags[2 - allowed], effect))
                self.assertEqual(self.choose([*over, spare])[0], ["c1", "c2", "c4", "c5", "c6", "c7"])

    def test_one_in_four_counts_only_the_relevant_uses(self):
        three, four = ([profile(1, "weather", HEADROOM), *(profile(n, "climate") for n in range(2, size + 1))]
                       for size in (3, 4))
        self.assertFalse(all(ratio.holds for ratio in ratios(three, "PLA")))
        self.assertTrue(all(ratio.holds for ratio in ratios(four, "PLA")))
        horizon = replace(profile(1, "weather"), uses=(("Horizon", "Headroom(20)"),))
        self.assertFalse(all(ratio.holds for ratio in ratios([horizon, *three[1:]], "PLA")))

    def test_existing_cards_fill_places_and_count_against_the_limits(self):
        existing = [profile(1, "weather", BENCH_DAY), profile(2, "weather", BENCH_DAY)]
        cards = [profile(3, "weather"), profile(4, "climate", BENCH_DAY), profile(5, "climate")]
        self.assertEqual(self.choose(cards, existing),
                         (["c5"], {"weather": 0, "climate": 1, "giant-planets": 2}))

    def test_a_shortfall_is_reported_by_tag(self):
        chosen, short = self.choose(self.six()[:5])
        self.assertEqual((chosen, short), (["c1", "c2", "c3", "c4", "c5"],
                                           {"weather": 0, "climate": 0, "giant-planets": 1}))

    def test_other_tiers_fields_and_tags_are_not_selected(self):
        cards = [profile(1, "weather", tier=3), profile(2, "weather", field="ENG"), profile(3, "recovery")]
        self.assertEqual(self.choose(cards)[0], [])

    def test_fields_and_link_plans_without_limits_are_refused(self):
        with self.assertRaisesRegex(SelectionUnsupported, "ENG"):
            choose([], "ENG", TAGS, 2, [])
        with self.assertRaises(SelectionUnsupported):
            choose([], "PLA", TAGS, 2, [], link_plan={"L1": ("a", "b")})

    def test_existing_cards_outside_the_limits_stop_the_selection(self):
        existing = [profile(number, "weather", BENCH_DAY) for number in range(3)]
        with self.assertRaisesRegex(CurationError, "already"):
            self.choose([], existing)

    def test_the_profile_comes_from_the_card_text(self):
        text = with_lookup_date(unsigned_card_text(), LOOKED_UP)
        card = read_profile(text)
        self.assertEqual((card.card_id, card.field, card.tier, card.tags), (CARD, "PLA", 2, ("weather",)))
        self.assertEqual([area for area, _ in card.uses], ["Science", "People", "Planet", "Common"])
        with self.assertRaises(ValueError):
            read_profile(text.replace("        tier: 2,\n", ""))


USE_OF = {"bench_day": (0, {"BenchDayDiscount": {"fields": ["PLA"], "tiers": [2], "percent": 15}}),
          "headroom": (1, {"Headroom": 20}), "per_mending": (2, {"RemainingPerMending": 2})}


def answer_for(tag, effect=None):
    answer = json.loads(json.dumps(ANSWER))
    answer["part_c"]["tags"][0]["tag"] = tag
    if effect:
        use, value = USE_OF[effect]
        answer["part_d"]["uses"][use]["effects"] = [value]
    return json.dumps(answer)


class Workshop:
    """A temporary workshop holding real recorded first attempts, run through the CLI with fakes."""

    def __init__(self, test):
        self.test = test
        self.root = Path(test.enterContext(TemporaryDirectory()))
        self.candidates = self.root / "candidates/pla.tsv"
        self.candidates.parent.mkdir()
        self.rows, self.calls = [], []
        self.failing, self.lookups, self.mechanical, self.rewrites = {}, {}, {}, {}
        self.check_error = None
        self.open_calls = 0

    def add(self, number, tag, effect=None, answer=None):
        source_id = f"2401.{number:05d}"
        self.rows.append(dict(base_candidate(), id=f"arxiv:{source_id}", source_id=source_id, tags=tag,
                              shortlist=tag))
        write_tsv(self.rows, self.candidates)
        self.draft(f"arxiv:{source_id}", answer_for(tag, effect) if answer is None else answer)

    def draft(self, card_id, answer, **rewrite):
        result = DraftResult(answer or None, "fake-sol-v1", None if answer else "timeout", called=True)
        return self.record_draft(card_id, result, **rewrite)

    def record_draft(self, card_id, result, **rewrite):
        with patch("draft.send", return_value=result) as send:
            run_attempt(card_id, self.candidates, self.root, self.root / "drafts", DRAFT_CONFIG, DAY, **rewrite)
        return send

    def services(self):
        self.open_calls += 1
        return Services(self.rewrite, self.packsmith_check, self.check, self.look_up)

    def rewrite(self, card_id, findings):
        self.calls.append(("rewrite", card_id))
        self.findings = findings
        self.draft(card_id, self.rewrites.get(card_id, answer_for("weather")), rewrite=True, findings=findings)

    def packsmith_check(self, card_path):
        self.calls.append(("mechanical", card_path.name))
        return self.mechanical.get(card_path.name, ())

    def check(self, card_path, bundle, attempt):
        self.calls.append(("check", card_path.name, attempt))
        result = check_result(card_path, bundle.digest, attempt, self.failing.get((card_path.name, attempt), ()))
        return replace(result, passed=False, error=self.check_error) if self.check_error else result

    def look_up(self, candidate):
        self.calls.append(("look up", candidate["id"]))
        return self.lookups.get(candidate["id"], CLEAN)

    def run(self, *extra):
        self.calls.clear()
        argv = ["--candidates", str(self.candidates), "--root", str(self.root), "--field", "PLA",
                "--tags", ",".join(TAGS), "--keep-per-tag", "2", *extra]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = curate_main(argv, config={"draft": DRAFT_CONFIG}, open_services=self.services)
        return status, out.getvalue(), err.getvalue()

    def cards(self, folder=""):
        return sorted(path.stem[-1] for path in (self.root / "cards-src/PLA" / folder).glob("*.ron"))

    def path(self, number, suffix, folder=""):
        return self.root / "cards-src/PLA" / folder / f"arxiv_2401.{number:05d}{suffix}"

    def log(self):
        return (self.root / "reports/checks.tsv").read_text(encoding="utf-8").splitlines()

    def snapshot(self):
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}


def six_card_workshop(test):
    workshop = Workshop(test)
    for number, tag in enumerate(("weather", "weather", "climate", "climate", "giant-planets",
                                  "giant-planets"), 1):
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

    def test_a_shortfall_keeps_the_pool_and_a_later_round_fills_it(self):
        workshop = Workshop(self)
        for number, tag in enumerate(("weather", "weather", "weather", "climate", "climate", "giant-planets"), 1):
            workshop.add(number, tag)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (1, "curate: 5 approved, 1 short\n"))
        self.assertIn("giant-planets: 1 short", err)
        self.assertEqual((workshop.cards(), workshop.cards("pending")), (list("12456"), ["3"]))
        self.assertFalse(workshop.path(3, ".approval.json", "pending").exists())
        signed = workshop.path(1, ".ron").read_bytes()
        workshop.add(7, "giant-planets")
        self.assertEqual(workshop.run()[:2], (0, "curate: 6 approved, 0 short\n"))
        self.assertEqual([call for call in workshop.calls if call[0] == "check"],
                         [("check", "arxiv_2401.00007.ron", 1)])
        self.assertEqual((workshop.cards("rejected"), workshop.path(1, ".ron").read_bytes()), (["3"], signed))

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
        self.assertEqual(workshop.run()[:2], (1, "curate: 5 approved, 1 short\n"))
        self.assertEqual(workshop.cards("rejected"), ["2"])
        for number, reason in ((2, "retraction:10.1/notice"), (7, "no answer (timeout)")):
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

    def test_a_rewrite_that_never_started_stops_the_run_and_keeps_the_card(self):
        workshop = six_card_workshop(self)
        workshop.failing["arxiv_2401.00001.ron", 1] = (10,)
        unavailable = DraftResult(error="Codex or staging unavailable")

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

    def test_a_run_stopped_at_any_file_move_is_finished_by_the_next(self):
        one_place = ("--tags", "weather", "--keep-per-tag", "1")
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

    def test_a_pending_card_changed_after_its_check_is_not_signed(self):
        workshop = Workshop(self)
        for number in (1, 2, 3):
            workshop.add(number, "weather")
        workshop.run()
        card = workshop.path(3, ".ron", "pending")
        card.write_bytes(card.read_bytes().replace(b"Turning Winds", b"Mended Winds"))
        for number in (1, 2):
            for path in workshop.path(number, ".ron").parent.glob(f"arxiv_2401.{number:05d}.*"):
                path.unlink()
        (workshop.root / "reports/checks.tsv").write_text(
            "\n".join([workshop.log()[0], workshop.log()[3]]) + "\n", encoding="utf-8")
        write_tsv(workshop.rows[2:], workshop.candidates)
        status, out, err = workshop.run()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("card_digest", err)
        self.assertFalse(workshop.path(3, ".ron").exists())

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
                patch(f"{__name__}.check_result", leaky):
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
        with patch("curate.urlopen_fetch") as fetch:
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

        with (patch("curate.urlopen_fetch"), patch("curate.check_card", check),
              patch("curate.run_attempt", rewrite), patch("curate.PacksmithCheck.findings", return_value=()),
              patch("curate.retraction", lambda candidate, fetch, today: workshop.look_up(candidate))):
            self.assertEqual(self.run_live(workshop, config), (0, "curate: 6 approved, 0 short\n", ""))
        self.assertTrue(any(finding.startswith("checklist 10: ") for finding in workshop.findings))


    def run_with_wrapper(self, workshop, config):
        """The live wiring with the real `check_card`, whose wrapper and Claude are `Rig`'s fakes."""
        def rewrite(card_id, candidates, root, drafts, table, today, **options):
            workshop.rewrite(card_id, options["findings"])

        workshop.calls.clear()
        with (patch("curate.urlopen_fetch"), patch("curate.run_attempt", rewrite),
              patch("curate.PacksmithCheck.findings", return_value=()),
              patch("curate.retraction", lambda candidate, fetch, today: workshop.look_up(candidate))):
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
                self.assertEqual((status, out, err), (2, "", f"curate: {CARD}: {NO_WRAPPER_REPORT}\n"))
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


class ApprovalContract(unittest.TestCase):
    def setUp(self):
        workshop = Workshop(self)
        workshop.add(1, "weather")
        workshop.run()
        self.card, self.sidecar = workshop.path(1, ".ron"), workshop.path(1, ".approval.json")
        self.approval = json.loads(self.sidecar.read_text(encoding="utf-8"))

    def matches(self, approval):
        self.sidecar.write_text(json.dumps(approval), encoding="utf-8")
        return approval_matches(self.card, self.sidecar)

    def changed(self, *path, value):
        approval = json.loads(json.dumps(self.approval))
        target = approval
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return approval

    def test_every_key_is_required_and_no_other_is_allowed(self):
        self.assertTrue(self.matches(self.approval))
        self.assertFalse(self.matches(dict(self.approval, note="x")))
        for key in self.approval:
            with self.subTest(key):
                self.assertFalse(self.matches({name: value for name, value in self.approval.items()
                                               if name != key}))
        for name in ("check_result", "retraction"):
            for key in self.approval[name]:
                with self.subTest(f"{name}.{key}"):
                    part = {inner: value for inner, value in self.approval[name].items() if inner != key}
                    self.assertFalse(self.matches(dict(self.approval, **{name: part})))

    def test_any_changed_value_breaks_the_proof(self):
        other = "sha256:" + "0" * 64
        for path, value in (
                (("card_id",), "arxiv:2401.00002"), (("rev",), 2), (("rev",), True), (("card_digest",), other),
                (("signed_card_digest",), other), (("bundle_digest",), other), (("draft_model",), "other"),
                (("mechanical_pass",), False), (("mechanical_pass",), 1),
                (("check_result", "attempt"), 3), (("check_result", "card_digest"), other),
                (("check_result", "bundle_digest"), other), (("check_result", "model"), "other"),
                (("check_result", "model"), None), (("check_result", "date"), LOOKED_UP),
                (("check_result", "passed"), False), (("check_result", "error"), "timeout"),
                (("check_result", "cost_usd"), 0.12), (("check_result", "cost_usd"), "NaN"),
                (("check_result", "sentence_findings"), []), (("check_result", "sentence_findings"), None),
                (("retraction", "clean"), False), (("retraction", "date"), CHECKED),
                (("retraction", "notices"), ["correction:10.1/x"]), (("retraction", "evidence"), []),
                (("retraction", "error"), "failed"), (("check_result",), 5), (("retraction",), None)):
            with self.subTest(path=path, value=value):
                self.assertFalse(self.matches(self.changed(*path, value=value)))

    def test_every_required_finding_must_be_there_once_and_pass(self):
        for where in (("checklist_findings",), ("check_result", "checklist_findings")):
            rows = self.approval[where[0]] if len(where) == 1 else self.approval[where[0]][where[1]]
            for index, row in enumerate(rows):
                others = rows[:index] + rows[index + 1:]
                for name, changed in (("omit", others), ("repeat", [*rows, row]),
                                      ("fail", [*others, dict(row, status="fail")]),
                                      ("not-applicable", [*others, dict(row, status="not-applicable")]),
                                      ("no reason", [*others, dict(row, reason=" ")])):
                    with self.subTest(where=where[0], number=row["number"], change=name):
                        self.assertFalse(self.matches(self.changed(*where, value=changed)))

    def test_changed_unsigned_or_missing_files_do_not_match(self):
        signed = self.card.read_bytes()
        for name, data in (("a byte", signed + b" "), ("a revision", signed.replace(b"rev: 1,", b"rev: 2,")),
                           ("a date", signed.replace(LOOKED_UP.encode(), CHECKED.encode())),
                           ("unsigned", signed.replace(b'"fake-opus-v1"', b'""')), ("not a card", b"\xff")):
            with self.subTest(name):
                self.assertNotEqual(data, signed)
                self.card.write_bytes(data)
                self.assertFalse(approval_matches(self.card, self.sidecar))
        self.card.write_bytes(signed)
        self.sidecar.write_text("{", encoding="utf-8")
        self.assertFalse(approval_matches(self.card, self.sidecar))
        self.sidecar.unlink()
        self.assertFalse(approval_matches(self.card, self.sidecar))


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
