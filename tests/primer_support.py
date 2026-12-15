"""Synthetic Wikidata replies, model answers and a temporary workshop for the Primer tests."""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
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
from curation_files import write_json
from draft import DraftResult, run_attempt
from primer_card import PRIMER_CARD
from primer_work import MIN_EXPLAINING_FACTS, TOPICS, read_recorded_sources, read_works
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
VERIFIED_TEXT = "verified public-domain text"  # as the choosing model is told
PRIMER_DRAFT_CONFIG = dict(DRAFT_CONFIG, openai_data_use="licensed-material")


def topic_of(primer_of):
    return next(topic for topic in TOPICS if topic.primer_of == primer_of)


class FakeWeb:
    """Answers Wikidata, Crossref and the one verified text, and refuses every other address."""

    def __init__(self):
        self.urls = []
        self.searches = {key: list(found) for key, found in WIKIDATA["searches"].items()}
        self.entities = json.loads(json.dumps(WIKIDATA["entities"]))
        self.texts = {PD_TEXT_URL: PD_TEXT.encode("utf-8")}  # bytes, or the error that its server gives
        self.down = lambda url: False

    def __call__(self, url):
        self.urls.append(url)
        if self.down(url):
            raise TransportFailed("connection refused")
        if isinstance(self.texts.get(url), Exception):
            raise self.texts[url]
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
        self.sources = SOURCES
        self.answers = {item: json.dumps(answer) for item, answer in ANSWERS.items()}
        self.rewrites = {}
        self.choices = {}     # topic -> the model's whole answer, in place of `judged_choice`
        self.failing = {}     # (item id, attempt) -> failing finding numbers
        self.mechanical = {}  # item id -> findings of each check in turn
        self.draft_result = None  # replaces every draft answer
        self.rewrite_result = None  # replaces every rewrite's answer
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
        offered = json.loads(prompt.partition("### Works\n\n")[2])
        self.calls.append(("choose", topic.primer_of))
        self.offers[topic.primer_of] = [work["id"] for work in offered]
        return self.choices.get(topic.primer_of) or json.dumps({"works": self.judged_choice(offered)})

    @staticmethod
    def judged_choice(offered):
        """The choice of a model that knows only what it is told: verified texts first, then works with enough facts."""
        verified = [work["id"] for work in offered if work.get("evidence") == VERIFIED_TEXT]
        return verified + [work["id"] for work in offered
                           if work["id"] not in verified and len(work["facts"]) >= MIN_EXPLAINING_FACTS]

    def send(self, config, prompt, run=None):
        """Stands in for the drafting model at `draft.send`."""
        item = next(item for item in self.answers if f"/wiki/{item}\"" in prompt)
        rewriting = "Findings on the earlier draft" in prompt
        self.calls.append(("rewrite" if rewriting else "draft", item))
        self.prompts.setdefault(item, []).append(prompt)
        replaced = self.rewrite_result if rewriting else self.draft_result
        if replaced is not None:
            return replaced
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
        return ["--candidates", str(self.candidates), "--root", str(self.root), "--sources", str(self.sources)]

    def run(self):
        self.calls.clear()
        self.web.urls.clear()
        with (patch("draft.send", self.send), redirect_stdout(io.StringIO()) as out,
              redirect_stderr(io.StringIO()) as err):
            status = primers_main(self.argv(), self.config, self.services, lambda: DAY)
        return SimpleNamespace(status=status, stdout=out.getvalue(), stderr=err.getvalue())

    def verify_text(self, item, text):
        """Record a verified public-domain text for the item, as README section 14 says."""
        records = json.loads(self.sources.read_text(encoding="utf-8"))
        url = f"https://scans.example.test/{item}.txt"
        records[item] = {"work": "A synthetic edition", "page_url": f"https://scans.example.test/{item}",
                         "text_url": url, "licence": "PD-old", "basis": "Synthetic.", "verified_on": DAY,
                         "text_sha256": sha256(text).hexdigest()}
        self.sources = self.root / "primer_sources.json"
        write_json(self.sources, records)
        self.web.texts[url] = text

    def remove_attempt(self, item, number=1):
        """What the messages about an attempt that a service fault ended ask for."""
        for path in (self.root / "drafts").glob(f"primer_{item}.{number}.*"):
            path.unlink()

    def traces(self, item):
        """Every file that holds something about the item."""
        return [path for path, data in self.snapshot().items()
                if item in path.name or (item.encode() in data and path.name != "primer_sources.json")]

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
