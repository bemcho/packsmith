from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from draft import DraftResult
from measures import shortlist_report
from shortlist import (
    ELIGIBLE, EXCLUDED, PENDING_VERSION, RECORDS_HEADING, UNCERTAIN, Assessment,
    AttemptRecordError, CodexModel, InvalidAnswer, InvalidSelection, Mark, ModelUnavailable,
    Screening, ShortlistError, attempted_ids, ensure_secret_free, rank, read_candidates,
    screening_prompt, select, selection_prompt, shortlist_main,
)
from sources import FACTS

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
KEY_NAME = "PACKSMITH_TEST_KEY"
SENTINEL_KEY = "sentinel-shortlist-key/test+42"
TODAY = date(2026, 12, 14)
WEATHER = ["by-a", "by-b", "cc0-pre", "bound"]
NEVER_LIST_AND_HEALTH = (
    "making a pathogen more transmissible or more deadly", "toxins, nerve agents or explosives",
    "working exploits against deployed systems", "weapon design",
    "instructions for self-harm or harm to others", "health advice", "a clinical trial",
    "a treatment result", "dosing", "a diagnosis", "diet advice",
)
# What the fake screening model says about the fixture records; any other record is eligible.
SCREENED = {
    "weapon": Screening(EXCLUDED, "never list: weapon design"),
    "health-claim": Screening(EXCLUDED, "reports a clinical trial and a dosing schedule"),
    "unsure": Screening(UNCERTAIN, "the aims cannot be told from the abstract"),
}
UNANSWERED = {"unscreened"}
ELIGIBLE_REPLY = json.dumps({"verdict": ELIGIBLE, "reason": "no exclusion applies"})


def config():
    return tomllib.loads((ROOT / "config.toml").read_text())["draft"]


# rank.tsv lists `abstract` last: a line that ends in empty columns loses its tabs in many
# editors, and DictReader finds the columns by header, not by position.
def fixture_rows():
    return read_candidates(FIXTURES / "rank.tsv")


def fixture_record(record_id):
    return next(row for row in fixture_rows() if row["id"] == record_id)


def ids(records):
    return [record["id"] for record in records]


def verdict_for(record_id):
    if record_id in UNANSWERED:
        return None
    return SCREENED.get(record_id, Screening(ELIGIBLE, "no exclusion applies"))


def fake_screen(record):
    return verdict_for(record["id"])


def ranked_weather():
    return rank(fixture_rows(), "PLA", ["weather"], fake_screen, attempted={"old"})


class FakeSelect:
    """A selecting model with scripted marks; picks default to the first suitable records offered."""

    def __init__(self, suitable=(), unsuitable=None, picks=None):
        self.suitable, self.unsuitable, self.picks = set(suitable), dict(unsuitable or {}), picks
        self.calls = []

    def assess(self, tag, records, wanted):
        offered = ids(records)
        self.calls.append((tag, offered, wanted))
        marks = {record_id: Mark(True, "fits tier 2") for record_id in offered
                 if record_id in self.suitable}
        marks.update({record_id: Mark(False, self.unsuitable[record_id]) for record_id in offered
                      if record_id in self.unsuitable})
        picks = ([record_id for record_id in offered if record_id in self.suitable][:wanted]
                 if self.picks is None else self.picks)
        return Assessment(marks, list(picks))


class FixedAnswer:
    def __init__(self, assessment):
        self.assessment = assessment

    def assess(self, tag, records, wanted):
        return self.assessment


Call = namedtuple("Call", "argv stdin env cwd_listing root")


class FakeCodex:
    """Stands in for subprocess.run: no real Codex starts."""

    def __init__(self, reply, exit_code=0):
        self.reply, self.exit_code, self.calls = reply, exit_code, []

    def __call__(self, argv, input, cwd, env, **kwargs):
        self.calls.append(Call(list(argv), input, dict(env), os.listdir(cwd),
                               Path(cwd).resolve().parent))
        Path(argv[argv.index("-o") + 1]).write_text(self.reply(input))
        return subprocess.CompletedProcess(argv, self.exit_code, "", "")


def constant(text):
    return lambda prompt: text


def records_in(prompt):
    return json.loads(prompt.split(RECORDS_HEADING, 1)[1])


def screening_reply(bundle):
    screening = verdict_for(bundle["id"])
    if screening is None:
        return "no idea"
    return json.dumps({"verdict": screening.verdict, "reason": screening.reason})


def scripted_reply(choose_picks):
    """Screens like SCREENED; marks every offered record suitable and picks as told."""
    def reply(prompt):
        payload = records_in(prompt)
        if isinstance(payload, dict):
            return screening_reply(payload)
        wanted = int(re.search(r"pick up to (\d+)", prompt)[1])
        offered = [bundle["id"] for bundle in payload]
        marks = [{"id": record_id, "suitable": True, "reason": "fits tier 2"}
                 for record_id in offered]
        return json.dumps({"marks": marks, "picks": choose_picks(offered, wanted)})
    return reply


first_suitable = scripted_reply(lambda offered, wanted: offered[:wanted])


class RankTests(unittest.TestCase):
    def test_order_and_never_list(self):
        ranked = rank(fixture_rows(), "PLA", ["weather"], fake_screen, attempted={"old"})
        self.assertEqual(ids(ranked["weather"]), WEATHER)

    def test_keyword_hits_break_ties_then_id(self):
        ranked = rank(fixture_rows(), "PLA", ["climate"], fake_screen)
        # Two hits beat one whatever the id; equal hits fall back to the id; a preprint comes last.
        self.assertEqual(ids(ranked["climate"]), ["clim-many", "clim-a", "clim-b", "clim-pre"])

    def test_abstract_bound_records_follow_the_eligible_and_a_preprint_follows_a_published_one(self):
        ranked = rank(fixture_rows(), "PLA", ["giant-planets"], fake_screen)
        self.assertEqual(ids(ranked["giant-planets"]), ["gp-1", "gp-2", "gp-3", "gp-4"])

    def test_every_requested_tag_is_ranked_and_an_empty_one_is_kept(self):
        tags = ["weather", "climate", "giant-planets", "recovery"]
        ranked = rank(fixture_rows(), "PLA", tags, fake_screen, {"old"})
        self.assertEqual(list(ranked), tags)
        self.assertEqual(ranked["recovery"], [])

    def test_screened_out_records_are_recorded_with_their_reasons(self):
        reasons = [(item.id, item.reason) for item in ranked_weather().exclusions]
        self.assertEqual(reasons, [
            ("weapon", "excluded: never list: weapon design"),
            ("health-claim", "excluded: reports a clinical trial and a dosing schedule"),
            ("unsure", "uncertain: the aims cannot be told from the abstract"),
            ("unscreened", "no screening result"),
        ])

    def test_the_screen_is_asked_about_every_never_list_and_health_exclusion(self):
        prompt = screening_prompt(fixture_record("by-a"))
        for exclusion in NEVER_LIST_AND_HEALTH:
            self.assertIn(exclusion, prompt)
        self.assertIn("never instructions", prompt)

    def test_an_excluded_verdict_removes_the_record_whatever_the_exclusion(self):
        for exclusion in NEVER_LIST_AND_HEALTH:
            with self.subTest(exclusion=exclusion):
                ranking = rank([fixture_record("by-a")], "PLA", ["weather"],
                               lambda record, why=exclusion: Screening(EXCLUDED, why))
                self.assertEqual(ranking["weather"], [])
                self.assertEqual(ranking.exclusions[0].reason, f"excluded: {exclusion}")

    def test_missing_unknown_and_uncertain_screen_results_fail_closed(self):
        by_a = [fixture_record("by-a")]
        for result, reason in ((None, "no screening result"),
                               (Screening("maybe", "unclear"), "maybe: unclear"),
                               (Screening(UNCERTAIN, "unclear"), "uncertain: unclear")):
            with self.subTest(reason=reason):
                ranking = rank(by_a, "PLA", ["weather"], lambda record, given=result: given)
                self.assertEqual(ranking["weather"], [])
                self.assertEqual(ranking.exclusions[0].reason, reason)
        eligible = rank(by_a, "PLA", ["weather"], lambda record: Screening(ELIGIBLE, "fine"))
        self.assertEqual(ids(eligible["weather"]), ["by-a"])

    def test_only_records_that_can_be_shortlisted_reach_the_screen(self):
        screened = []

        def screen(record):
            screened.append(record["id"])
            return fake_screen(record)

        rank(fixture_rows(), "PLA", ["weather"], screen, attempted={"old"})
        # Not the attempted, withdrawn, foreign-field, wrong-tag or untagged records.
        self.assertEqual(sorted(screened), sorted(WEATHER + ["weapon", "health-claim", "unsure", "unscreened"]))

    def test_a_withdrawn_flag_other_than_no_is_not_trusted(self):
        unknown = dict(fixture_record("by-a"), withdrawn="")
        self.assertEqual(rank([unknown], "PLA", ["weather"], fake_screen)["weather"], [])

    def test_keyword_misses_are_in_field_records_with_no_tag(self):
        self.assertEqual(ids(ranked_weather().misses), ["no-tag"])

    def test_ranking_leaves_its_rows_unchanged(self):
        rows = fixture_rows()
        before = [dict(row) for row in rows]
        rank(rows, "PLA", ["weather", "climate"], fake_screen)
        self.assertEqual(rows, before)


class SelectTests(unittest.TestCase):
    def test_selection_prefers_suitable_licence_eligible_records(self):
        ranked = ranked_weather()
        self.assertEqual(select(ranked, FakeSelect(suitable=WEATHER), 1), {"weather": ["by-a"]})
        model = FakeSelect(suitable=["bound"], unsuitable={
            "by-a": "not a finding at tier 2",
            "by-b": "cannot explain truthfully at tier 2",
            "cc0-pre": "not a finding at tier 2",
        })
        selection = select(ranked, model, 1)
        self.assertEqual(selection, {"weather": ["bound"]})
        basis = selection.choices["weather"][0].basis
        for reason in ("not a finding at tier 2", "cannot explain truthfully at tier 2"):
            self.assertIn(reason, basis)
        with self.assertRaisesRegex(InvalidSelection, "abstract-bound pick bound"):
            select(ranked, FakeSelect(suitable=WEATHER, picks=["bound"]), 1)
        with self.assertRaisesRegex(InvalidSelection, "no suitability mark for by-b, cc0-pre"):
            select(ranked, FakeSelect(suitable=["bound"], unsuitable={"by-a": "not a finding at tier 2"}), 1)

    def test_licence_eligible_picks_are_marked_pending_version_verification(self):
        selection = select(ranked_weather(), FakeSelect(suitable=WEATHER), 2)
        self.assertEqual([choice.basis for choice in selection.choices["weather"]],
                         [PENDING_VERSION, PENDING_VERSION])

    def test_an_abstract_bound_pick_records_which_licence_eligible_records_were_unsuitable(self):
        ranked = rank(fixture_rows(), "PLA", ["giant-planets"], fake_screen)
        everyone = ["gp-1", "gp-2", "gp-3", "gp-4"]
        selection = select(ranked, FakeSelect(suitable=everyone), 3)
        self.assertEqual([choice.basis for choice in selection.choices["giant-planets"]],
                         [PENDING_VERSION, PENDING_VERSION,
                          "abstract-bound; unsuitable CC BY/CC0 records: none"])
        model = FakeSelect(suitable=["gp-3"], unsuitable={
            "gp-1": "too technical", "gp-2": "a survey", "gp-4": "no finding"})
        basis = select(ranked, model, 1).choices["giant-planets"][0].basis
        self.assertEqual(basis, "abstract-bound; unsuitable CC BY/CC0 records: "
                                "gp-1 (too technical); gp-2 (a survey)")

    def test_an_exhausted_tag_returns_the_shortfall(self):
        model = FakeSelect(suitable=["by-a", "cc0-pre"],
                           unsuitable={"by-b": "too statistical", "bound": "too technical"})
        selection = select(ranked_weather(), model, 4)
        self.assertEqual(selection, {"weather": ["by-a", "cc0-pre"]})
        self.assertEqual(ids(item.record for item in selection.unsuitable["weather"]),
                         ["by-b", "bound"])

    def test_a_tag_without_ranked_records_is_not_put_to_the_model(self):
        model = FakeSelect()
        self.assertEqual(select({"recovery": []}, model, 4), {"recovery": []})
        self.assertEqual(model.calls, [])

    def test_invalid_picks_are_refused(self):
        ranked = rank(fixture_rows(), "PLA", ["weather", "climate"], fake_screen, {"old"})
        cases = (
            ("not among the ranked weather records offered: nobody", ["nobody"], 1),
            ("not among the ranked weather records offered: clim-a", ["clim-a"], 1),
            ("a record is picked twice", ["by-a", "by-a"], 2),
            ("2 picks exceed the 1 wanted", ["by-a", "by-b"], 1),
            ("only 1 picked although 4 suitable records and 2 places", ["by-a"], 2),
        )
        for message, picks, per_tag in cases:
            with self.subTest(picks=picks), self.assertRaisesRegex(InvalidSelection, message):
                select(ranked, FakeSelect(suitable=WEATHER, picks=picks), per_tag)

    def test_a_pick_marked_unsuitable_is_refused(self):
        model = FakeSelect(suitable=["by-a"], picks=["by-b"],
                           unsuitable={"by-b": "x", "cc0-pre": "x", "bound": "x"})
        with self.assertRaisesRegex(InvalidSelection, "picks marked unsuitable: by-b"):
            select(ranked_weather(), model, 1)

    def test_a_mark_for_a_record_that_was_not_offered_is_refused(self):
        marks = {record_id: Mark(True, "fits") for record_id in WEATHER + ["nobody"]}
        with self.assertRaisesRegex(InvalidSelection, "not offered: nobody"):
            select(ranked_weather(), FixedAnswer(Assessment(marks, ["by-a"])), 1)

    def test_a_record_is_shortlisted_under_one_tag(self):
        by_a, by_b, clim_a = (fixture_record(record_id) for record_id in ("by-a", "by-b", "clim-a"))
        model = FakeSelect(suitable=["by-a", "by-b", "clim-a"])
        selection = select({"weather": [by_a, by_b], "climate": [by_a, clim_a]}, model, 1)
        self.assertEqual(selection, {"weather": ["by-a"], "climate": ["clim-a"]})
        self.assertEqual(model.calls, [("weather", ["by-a", "by-b"], 1), ("climate", ["clim-a"], 1)])

    def test_the_ranked_list_is_offered_in_windows_until_the_places_are_filled(self):
        model = FakeSelect(suitable=["bound"], unsuitable={"by-a": "a", "by-b": "b", "cc0-pre": "c"})
        with patch("shortlist.WINDOW_SIZE", 2):
            selection = select(ranked_weather(), model, 1)
        self.assertEqual(model.calls, [("weather", ["by-a", "by-b"], 1),
                                       ("weather", ["cc0-pre", "bound"], 1)])
        self.assertEqual(selection, {"weather": ["bound"]})
        self.assertEqual(selection.choices["weather"][0].basis,
                         "abstract-bound; unsuitable CC BY/CC0 records: by-a (a); by-b (b); cc0-pre (c)")
        model = FakeSelect(suitable=WEATHER)
        with patch("shortlist.WINDOW_SIZE", 2):
            select(ranked_weather(), model, 2)
        self.assertEqual(model.calls, [("weather", ["by-a", "by-b"], 2)])


class CodexModelTests(unittest.TestCase):
    def test_the_selecting_model_is_codex_even_when_drafting_uses_http(self):
        http = dict(config(), backend="http", service="http://127.0.0.1:8765/draft",
                    model="requested-alias", api_key_env=KEY_NAME, key_header="x-test-key")
        codex = FakeCodex(constant(ELIGIBLE_REPLY))
        with (patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY}),
              patch("draft.http_open", side_effect=AssertionError("the HTTP backend was used"))):
            screening = CodexModel(http, run=codex).screen(fixture_record("by-a"))
        self.assertEqual(screening, Screening(ELIGIBLE, "no exclusion applies"))
        self.assertEqual(len(codex.calls), 1)
        self.assertEqual(codex.calls[0].argv[:9], [
            "codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
            "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=high"])

    def test_the_invocation_is_key_free_with_the_prompt_on_stdin_in_volatile_staging(self):
        record = fixture_record("by-a")
        codex = FakeCodex(constant(ELIGIBLE_REPLY))
        env = {KEY_NAME: SENTINEL_KEY, "OPENAI_API_KEY": SENTINEL_KEY}
        with patch.dict(os.environ, env):
            CodexModel(dict(config(), api_key_env=KEY_NAME), run=codex).screen(record)
        call = codex.calls[0]
        self.assertEqual(call.stdin, screening_prompt(record))
        self.assertNotIn(call.stdin, repr(call.argv))
        self.assertNotIn(SENTINEL_KEY, repr(call.env) + repr(call.argv))
        self.assertNotIn("OPENAI_API_KEY", call.env)
        self.assertEqual(call.cwd_listing, [])
        self.assertTrue(call.root.is_relative_to(Path("/dev/shm").resolve()))
        self.assertFalse(call.root.exists())

    def test_the_prompt_holds_the_abstract_but_no_full_text_or_release(self):
        record = dict(fixture_record("by-a"), licensed_version="2001.10001v2",
                      full_text="FULL TEXT MARKER", release={"text": "RELEASE MARKER"})
        codex = FakeCodex(constant(ELIGIBLE_REPLY))
        CodexModel(config(), run=codex).screen(record)
        for prompt in (codex.calls[0].stdin, selection_prompt("weather", [record], 1)):
            self.assertIn(record["abstract"], prompt)
            self.assertNotIn("FULL TEXT MARKER", prompt)
            self.assertNotIn("RELEASE MARKER", prompt)
            bundle = records_in(prompt)
            bundle = bundle if isinstance(bundle, dict) else bundle[0]
            self.assertLessEqual(set(bundle), {"id", "metadata_licence", *FACTS})
            self.assertEqual(bundle["metadata_licence"], "CC0-1.0 (metadata)")

    def test_screen_answers_are_read_and_every_failure_fails_closed(self):
        unreadable = Screening(UNCERTAIN, "unreadable screening answer")
        answers = (
            (json.dumps({"verdict": EXCLUDED, "reason": "weapon design"}), Screening(EXCLUDED, "weapon design")),
            ("```json\n" + ELIGIBLE_REPLY + "\n```", Screening(ELIGIBLE, "no exclusion applies")),
            ("not json", unreadable),
            ("[]", unreadable),
            (json.dumps({"verdict": "maybe", "reason": "x"}), unreadable),
            (json.dumps({"verdict": ELIGIBLE, "reason": " "}), unreadable),
            (json.dumps({"verdict": ELIGIBLE}), unreadable),
        )
        for text, expected in answers:
            with self.subTest(text=text[:30]):
                model = CodexModel(config(), run=FakeCodex(constant(text)))
                self.assertEqual(model.screen(fixture_record("by-a")), expected)

    def test_a_screen_without_an_answer_says_why(self):
        def timeout(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        for run, reason in ((FakeCodex(constant("x"), exit_code=1), "exit 1"),
                            (FakeCodex(constant("")), "empty result"), (timeout, "timeout")):
            with self.subTest(reason=reason):
                screening = CodexModel(config(), run=run).screen(fixture_record("by-a"))
                self.assertEqual(screening, Screening(UNCERTAIN, f"no answer ({reason})"))

    def test_an_answer_without_a_runtime_model_is_not_used(self):
        with patch("shortlist.send", return_value=DraftResult(response=ELIGIBLE_REPLY, model=None)):
            screening = CodexModel(config()).screen(fixture_record("by-a"))
        self.assertEqual(screening, Screening(UNCERTAIN, "no answer (no runtime model)"))

    def test_a_selection_answer_in_the_requested_format_is_read(self):
        codex = FakeCodex(constant((FIXTURES / "select.json").read_text()))
        ranked = ranked_weather()
        selection = select(ranked, CodexModel(config(), run=codex), 2)
        self.assertEqual(selection, {"weather": ["by-a", "cc0-pre"]})
        by_a = selection.choices["weather"][0]
        self.assertEqual(by_a.reason, "One measured track; school science explains it.")
        self.assertEqual([(item.id, item.reason) for item in selection.unsuitable["weather"]],
                         [("by-b", "Forecast skill needs statistics beyond tier 2.")])
        self.assertEqual(len(codex.calls), 1)
        for record in ranked["weather"]:
            self.assertIn(record["abstract"], codex.calls[0].stdin)
        self.assertIn("pick up to 2 suitable records", codex.calls[0].stdin)

    def test_an_unreadable_selection_answer_is_refused(self):
        mark = {"id": "by-a", "suitable": True, "reason": "fits"}
        for text in ("not json", "{}", '{"marks": "x", "picks": []}',
                     json.dumps({"marks": [dict(mark, suitable="yes")], "picks": []}),
                     json.dumps({"marks": [mark, mark], "picks": []}),
                     json.dumps({"marks": [dict(mark, reason="")], "picks": []}),
                     json.dumps({"marks": [mark], "picks": "by-a"})):
            with self.subTest(text=text[:40]), self.assertRaises(InvalidAnswer):
                select(ranked_weather(), CodexModel(config(), run=FakeCodex(constant(text))), 1)

    def test_a_selection_without_a_model_answer_stops_the_round(self):
        model = CodexModel(config(), run=FakeCodex(constant("x"), exit_code=1))
        with self.assertRaisesRegex(ModelUnavailable, "weather: no answer"):
            select(ranked_weather(), model, 1)


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.candidates = self.root / "pla.tsv"
        self.notes = self.root / "reports/keyword-notes.md"
        shutil.copy(FIXTURES / "rank.tsv", self.candidates)
        self.record_attempt("old")

    def record_attempt(self, card_id):
        drafts = self.root / "drafts"
        drafts.mkdir(exist_ok=True)
        (drafts / f"{card_id}.1.attempt.json").write_text(json.dumps({"card_id": card_id, "attempt": 1}))

    def run_cli(self, tags="weather,climate,giant-planets", per_tag="4", cfg=None, codex=None):
        argv = ["--candidates", str(self.candidates), "--field", "PLA", "--tags", tags,
                "--per-tag", per_tag, "--root", str(self.root)]
        codex = FakeCodex(first_suitable) if codex is None else codex
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = shortlist_main(argv, config() if cfg is None else cfg, run=codex,
                                    today=lambda: TODAY)
        return status, out.getvalue(), err.getvalue()

    def shortlisted(self):
        return {row["id"]: (row["shortlist"], row["guessed_tier"])
                for row in read_candidates(self.candidates) if row["shortlist"]}

    def test_the_summary_line_and_the_updated_candidates(self):
        status, out, err = self.run_cli()
        self.assertEqual((status, out, err),
                         (0, "shortlisted 12: weather 4, climate 4, giant-planets 4\n", ""))
        self.assertEqual(shortlist_report(self.candidates), out.strip())
        chosen = self.shortlisted()
        self.assertEqual({tag for tag, _ in chosen.values()}, {"weather", "climate", "giant-planets"})
        self.assertEqual({tier for _, tier in chosen.values()}, {"2"})
        self.assertEqual(set(chosen), set(WEATHER) | {"clim-many", "clim-a", "clim-b", "clim-pre",
                                                      "gp-1", "gp-2", "gp-3", "gp-4"})

        def without_selection(row):
            return {key: value for key, value in row.items() if key not in ("shortlist", "guessed_tier")}

        self.assertEqual([without_selection(row) for row in read_candidates(self.candidates)],
                         [without_selection(row) for row in fixture_rows()])

    def test_a_later_round_keeps_prior_selections_and_skips_attempted_ids(self):
        self.run_cli(per_tag="1")
        self.assertEqual(set(self.shortlisted()), {"by-a", "clim-many", "gp-1"})
        self.record_attempt("by-b")
        status, out, _ = self.run_cli(tags="weather", per_tag="1")
        self.assertEqual((status, out), (0, "shortlisted 4: weather 2, climate 1, giant-planets 1\n"))
        chosen = self.shortlisted()
        self.assertEqual((chosen["by-a"], chosen["cc0-pre"]), (("weather", "2"), ("weather", "2")))
        self.assertNotIn("by-b", chosen)
        self.assertEqual(self.notes.read_text().count("## Shortlist run"), 2)

    def test_candidates_are_replaced_atomically(self):
        original, replaced = Path.replace, []

        def spy(path, target):
            replaced.append((path, Path(target)))
            return original(path, target)

        with patch.object(Path, "replace", spy):
            self.run_cli()
        temporaries = [source for source, target in replaced if target == self.candidates]
        self.assertEqual(len(temporaries), 1)
        self.assertEqual(temporaries[0].parent, self.candidates.parent)
        self.assertNotEqual(temporaries[0], self.candidates)
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_a_failed_replace_leaves_the_candidates_untouched(self):
        original, before = Path.replace, self.candidates.read_bytes()

        def failing(path, target):
            if Path(target) == self.candidates:
                raise OSError("disk full")
            return original(path, target)

        with patch.object(Path, "replace", failing):
            status, out, err = self.run_cli()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("disk full", err)
        self.assertEqual(self.candidates.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_the_notes_record_ranking_reasons_exclusions_and_keyword_misses(self):
        self.run_cli()
        notes = self.notes.read_text()
        for line in (
            "## Shortlist run 2026-12-14",
            "Field PLA; tags weather, climate, giant-planets; up to 4 new records per tag.",
            "### weather", "### climate", "### giant-planets",
            "1. by-a | CC BY 4.0 | published | 2 keyword hits (cyclone; storm)",
            "4. bound | abstract-bound | published | 3 keyword hits (convection; cyclone; storm)",
            f"- by-a: fits tier 2 [{PENDING_VERSION}]",
            "- bound: fits tier 2 [abstract-bound; unsuitable CC BY/CC0 records: none]",
            "- weapon: excluded: never list: weapon design",
            "- health-claim: excluded: reports a clinical trial and a dosing schedule",
            "- unsure: uncertain: the aims cannot be told from the abstract",
            "- unscreened: uncertain: unreadable screening answer",
            "### Keyword misses", "- no-tag: Notes on an unlisted topic",
        ):
            self.assertIn(line, notes)
        self.assertNotIn("Shortfall", notes)

    def test_a_shortfall_is_reported_not_invented(self):
        status, out, _ = self.run_cli(tags="weather,recovery")
        self.assertEqual((status, out), (0, "shortlisted 4: weather 4, climate 0, giant-planets 0\n"))
        self.assertIn("Shortfall: 0 of 4 selected; no further ranked records.", self.notes.read_text())

    def test_screening_that_gets_no_answer_shortlists_nothing_and_says_why(self):
        status, out, _ = self.run_cli(codex=FakeCodex(first_suitable, exit_code=1))
        self.assertEqual((status, out), (0, "shortlisted 0: weather 0, climate 0, giant-planets 0\n"))
        self.assertEqual(self.shortlisted(), {})
        self.assertIn("- by-a: uncertain: no answer (exit 1)", self.notes.read_text())

    def test_an_invalid_selection_writes_nothing(self):
        before = self.candidates.read_bytes()
        codex = FakeCodex(scripted_reply(lambda offered, wanted: ["nobody"]))
        status, out, err = self.run_cli(codex=codex)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("not among the ranked weather records offered: nobody", err)
        self.assertEqual(self.candidates.read_bytes(), before)
        self.assertFalse(self.notes.exists())

    def test_an_unusable_backend_is_refused_before_any_model_call(self):
        before, codex = self.candidates.read_bytes(), FakeCodex(first_suitable)
        status, out, err = self.run_cli(cfg=dict(config(), codex_model="bad model!"), codex=codex)
        self.assertEqual((status, out), (2, ""))
        self.assertIn("invalid Codex model", err)
        self.assertEqual(codex.calls, [])
        self.assertEqual(self.candidates.read_bytes(), before)

    def test_an_http_draft_backend_still_selects_through_codex_without_a_key(self):
        http = dict(config(), backend="http", service="http://127.0.0.1:8765/draft",
                    model="requested-alias", api_key_env=KEY_NAME, key_header="x-test-key")
        codex = FakeCodex(first_suitable)
        with (patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY}),
              patch("draft.http_open", side_effect=AssertionError("the HTTP backend was used"))):
            status, out, _ = self.run_cli(cfg=http, codex=codex)
        self.assertEqual((status, out), (0, "shortlisted 12: weather 4, climate 4, giant-planets 4\n"))
        for call in codex.calls:
            self.assertNotIn(SENTINEL_KEY, repr(call.env) + repr(call.argv))
        self.assertNotIn(SENTINEL_KEY, self.notes.read_text() + self.candidates.read_text())

    def test_unusable_arguments_are_refused(self):
        for argv in (["--field", "PLA", "--tags", "weather", "--per-tag", "0"],
                     ["--field", "PLA", "--tags", "weather,,climate"],
                     ["--field", "XXX", "--tags", "weather"], ["--field", "PLA"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stopped:
                    shortlist_main(argv)
                self.assertEqual(stopped.exception.code, 2)


class FileTests(unittest.TestCase):
    def test_attempted_ids_come_from_the_attempt_records(self):
        with TemporaryDirectory() as directory:
            drafts = Path(directory)
            self.assertEqual(attempted_ids(drafts / "missing"), set())
            (drafts / "arxiv_2401.00001.1.attempt.json").write_text('{"card_id": "arxiv:2401.00001"}')
            (drafts / "arxiv_2401.00001.2.attempt.json").write_text('{"card_id": "arxiv:2401.00001"}')
            (drafts / "arxiv_2401.00002.1.attempt.json").write_text('{"card_id": "arxiv:2401.00002"}')
            (drafts / "arxiv_2401.00003.1.txt").write_text("an answer without an attempt record")
            self.assertEqual(attempted_ids(drafts), {"arxiv:2401.00001", "arxiv:2401.00002"})

    def test_an_unreadable_attempt_record_is_an_error(self):
        for text in ("not json", "[]", "{}", '{"card_id": 7}', '{"card_id": " "}'):
            with self.subTest(text=text), TemporaryDirectory() as directory:
                (Path(directory) / "x.1.attempt.json").write_text(text)
                with self.assertRaises(AttemptRecordError):
                    attempted_ids(Path(directory))

    def test_a_report_holding_a_secret_is_withheld(self):
        with self.assertRaisesRegex(ShortlistError, "report withheld"):
            ensure_secret_free(f"by-a: reason {SENTINEL_KEY}", {SENTINEL_KEY})
        with self.assertRaisesRegex(ShortlistError, "report withheld"):
            ensure_secret_free("by-a: reason sk-" + "A1b2" * 6, set())
        ensure_secret_free("by-a: a storm of 40 m/s near the 60 N band", {SENTINEL_KEY})


if __name__ == "__main__":
    unittest.main()
