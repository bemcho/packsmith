"""Synthetic Wikidata replies, model answers and a temporary workshop for the Primer tests."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from check import (
    PRIMER_INDEPENDENT_NOT_APPLICABLE, Receipt, Verdict, build_result, read_card_file, summary,
    verdict_problems,
)
from draft import DraftResult, run_attempt
from primer_card import PRIMER_CARD
from primer_work import TOPICS, read_recorded_sources, read_works
from primers import PrimerServices, primers_main
from retraction import item_retraction
from sources import TransportFailed
from tests.curation_support import CHECKED, COST, DAY, DRAFT_CONFIG, FIXTURES, LOOKED_UP, load_fixture

WIKIDATA = load_fixture("primer_wikidata.json")
ANSWERS = load_fixture("primer_answers.json")
SOURCES = FIXTURES / "primer_sources.json"
PD_TEXT = (FIXTURES / "primer_pd.txt").read_text(encoding="utf-8")
PD_TEXT_URL = "https://scans.example.test/tide-predicter.txt"
TIDES, BELL, SPARE_BELL, THIN_BELL = "Q9000001", "Q9000002", "Q9000012", "Q9000022"
DUST, GASES, LIGHTNING = "Q9000003", "Q9000004", "Q9000005"
PRIMER_DRAFT_CONFIG = dict(DRAFT_CONFIG, openai_data_use="licensed-material")


def topic_of(primer_of):
    return next(topic for topic in TOPICS if topic.primer_of == primer_of)


class FakeWeb:
    """Answers Wikidata, Crossref and the one verified text, and refuses every other address."""

    def __init__(self):
        self.urls = []
        self.searches = {key: list(found) for key, found in WIKIDATA["searches"].items()}
        self.entities = json.loads(json.dumps(WIKIDATA["entities"]))
        self.texts = {PD_TEXT_URL: PD_TEXT.encode("utf-8")}
        self.down = lambda url: False

    def __call__(self, url):
        self.urls.append(url)
        if self.down(url):
            raise TransportFailed("connection refused")
        if url in self.texts:
            return self.texts[url]
        parts = urlsplit(url)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        if parts.hostname == "www.wikidata.org":
            return json.dumps(self.wikidata(query)).encode("utf-8")
        if parts.hostname == "api.crossref.org":
            return json.dumps(self.crossref(parts.path)).encode("utf-8")
        raise AssertionError(f"unexpected address {url}")

    def wikidata(self, query):
        if query["action"] == "wbgetentities":
            return {"success": 1, "entities": {item: self.entities.get(item, {"id": item, "missing": ""})
                                               for item in query["ids"].split("|")}}
        words = query["srsearch"].lower()
        found = next((ids for key, ids in self.searches.items() if key in words), [])
        return {"query": {"search": [{"title": item} for item in found]}}

    @staticmethod
    def crossref(path):
        if path == "/works":
            return {"status": "ok", "message": {"items": [], "total-results": 0}}
        return {"status": "ok", "message": {"DOI": path.removeprefix("/works/").lower()}}


def fixture_work(primer_of, item_id, web=None):
    return read_works(topic_of(primer_of), [item_id], read_recorded_sources(SOURCES), web or FakeWeb(), DAY)[0]


def primer_check_result(card_path, bundle_digest, attempt, failing=()):
    """A CheckResult made by check.py's own rules for a Primer, with the numbered findings failing."""
    verdict = load_fixture("check_pass.json")["verdict"]
    rows = tuple({**row, "status": "fail" if row["number"] in failing else "not-applicable"
                  if row["number"] in PRIMER_INDEPENDENT_NOT_APPLICABLE else "pass"}
                 for row in verdict["checklist_findings"])
    judged = Verdict(tuple(verdict["sentence_findings"]), rows)
    return build_result(read_card_file(card_path), bundle_digest, attempt, Receipt("fake-opus-v1", COST),
                        judged, summary(verdict_problems(judged, True)), lambda: CHECKED)


class PrimerWorkshop:
    """A temporary workshop run through the real command; only the models, tools and the web are fakes."""

    def __init__(self, test):
        self.root = Path(test.enterContext(TemporaryDirectory()))
        (self.root / "cards-src").mkdir()
        (self.root / "candidates").mkdir()
        self.web = FakeWeb()
        self.answers = {item: json.dumps(answer) for item, answer in ANSWERS.items()}
        self.rewrites = {}
        self.choices = {}     # topic -> the ids the model chooses; by default all that it is offered
        self.failing = {}     # (item id, attempt) -> failing finding numbers
        self.mechanical = {}  # item id -> findings of each check in turn
        self.draft_result = None  # replaces every draft answer
        self.config = {"draft": dict(PRIMER_DRAFT_CONFIG)}
        self.calls, self.offers, self.prompts, self.checked = [], {}, {}, {}
        self.open_calls = 0

    def services(self):
        self.open_calls += 1
        return PrimerServices(
            rewrite=self.rewrite, packsmith_check=self.packsmith_check, check_card=self.check,
            look_up=lambda candidate: item_retraction(candidate, self.web, LOOKED_UP),
            fetch=self.web, ask=self.choose)

    def choose(self, prompt):
        topic = next(topic for topic in TOPICS if topic.question in prompt)
        offered = [item for item in WIKIDATA["entities"] if f'"{item}"' in prompt]
        self.calls.append(("choose", topic.primer_of))
        self.offers[topic.primer_of] = offered
        return self.choices.get(topic.primer_of) or json.dumps({"works": offered})

    def send(self, config, prompt, run=None):
        """Stands in for the drafting model at `draft.send`."""
        item = next(item for item in ANSWERS if f"/wiki/{item}\"" in prompt)
        rewriting = "Findings on the earlier draft" in prompt
        self.calls.append(("rewrite" if rewriting else "draft", item))
        self.prompts.setdefault(item, []).append(prompt)
        if self.draft_result is not None:
            return self.draft_result
        answer = self.rewrites.get(item, self.answers[item]) if rewriting else self.answers[item]
        return DraftResult(answer, "fake-sol-v1", called=True)

    def rewrite(self, card_id, findings):
        self.findings = findings
        run_attempt(card_id, self.candidates, self.root, self.root / "drafts", self.config["draft"], DAY,
                    rewrite=True, findings=findings, form=PRIMER_CARD)

    def packsmith_check(self, card_path):
        item = card_path.stem.removeprefix("primer_")
        self.calls.append(("mechanical", item))
        pending = self.mechanical.get(item, [])
        return pending.pop(0) if pending else ()

    def check(self, card_path, bundle, attempt):
        item = card_path.stem.removeprefix("primer_")
        self.calls.append(("check", item, attempt))
        self.checked[item] = bundle.canonical_json()
        return primer_check_result(card_path, bundle.digest, attempt, self.failing.get((item, attempt), ()))

    @property
    def candidates(self):
        return self.root / "candidates/primers.tsv"

    def argv(self):
        return ["--candidates", str(self.candidates), "--root", str(self.root), "--sources", str(SOURCES)]

    def run(self):
        self.calls.clear()
        self.web.urls.clear()
        with (patch("draft.send", self.send), redirect_stdout(io.StringIO()) as out,
              redirect_stderr(io.StringIO()) as err):
            status = primers_main(self.argv(), self.config, self.services, lambda: DAY)
        return SimpleNamespace(status=status, stdout=out.getvalue(), stderr=err.getvalue())

    def remove_first_attempt(self, item):
        """What the messages about an attempt without a model run ask for."""
        for path in (self.root / "drafts").glob(f"primer_{item}.1.*"):
            path.unlink()

    def model_calls(self, item):
        return [call[0] for call in self.calls if call[1] == item and call[0] != "mechanical"]

    def cards(self, folder=""):
        return sorted(path.stem.removeprefix("primer_")
                      for path in (self.root / "cards-src/PLA" / folder).glob("*.ron"))

    def path(self, item, suffix, folder=""):
        return self.root / "cards-src/PLA" / folder / f"primer_{item}{suffix}"

    def read(self, item, suffix, folder=""):
        return self.path(item, suffix, folder).read_text(encoding="utf-8")

    def log(self):
        path = self.root / "reports/checks.tsv"
        return path.read_text(encoding="utf-8").splitlines()[1:] if path.exists() else []

    def approvals(self):
        return sorted(self.root.rglob("*.approval.json"))

    def snapshot(self):
        return {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
