"""Cards, recorded attempts and a temporary workshop shared by the curation tests."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from attempts import card_stem
from check import CHECK_TIMED_OUT, Receipt, Verdict, build_result, read_card_file, summary, verdict_problems
from curate import curate_main
from curation_run import Services
from draft import DraftResult, read_candidate, run_attempt, skeleton
from harvest import write_tsv
from retraction import RetractionResult
from sources import source_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
CARD = "arxiv:2401.00001"
DAY = "2026-12-20"
LOOKED_UP = "2026-12-21"
CHECKED = "2026-12-22"
TAGS = ("weather", "climate", "giant-planets")
COST = Decimal("0.12")
CLEAN = RetractionResult(True, LOOKED_UP, (), ("arxiv:2401.00001:withdrawn=no",), None)


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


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


def timing_out(check, on_attempt):
    """The fake `check` whose call for this attempt runs into the time limit."""
    def timed(card_path, bundle, attempt):
        result = check(card_path, bundle, attempt)
        if attempt != on_attempt:
            return result
        return replace(result, passed=False, model=None, date=None, cost_usd=None, error=CHECK_TIMED_OUT,
                       sentence_findings=(), checklist_findings=())
    return timed


class CardCase(unittest.TestCase):
    """One unsigned card file in a temporary directory."""

    def setUp(self):
        self.card_path = Path(self.enterContext(TemporaryDirectory())) / "arxiv_2401.00001.ron"
        self.card_path.write_text(unsigned_card_text(), encoding="utf-8")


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
        result = DraftResult(answer or None, "fake-sol-v1", None if answer else "empty result", called=True)
        return self.record_draft(card_id, result, **rewrite)

    def record_draft(self, card_id, result, **rewrite):
        with patch("draft.send", return_value=result) as send:
            run_attempt(card_id, self.candidates, self.root, self.root / "drafts", DRAFT_CONFIG, DAY, **rewrite)
        return send

    def remove_attempt(self, card_id, number):
        """What the messages about an attempt that a service fault ended ask for."""
        for path in (self.root / "drafts").glob(f"{card_stem(card_id)}.{number}.*"):
            path.unlink()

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
