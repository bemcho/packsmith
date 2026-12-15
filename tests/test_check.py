from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tomllib
import unittest
from unittest.mock import patch

from budget import Budget, Exhausted
from check import (
    BRIEF_SECRET, CHECK_TIMED_OUT, FINAL_FINDINGS, HARDENING_FLAGS, INDEPENDENT_FINDINGS, MAX_FINDING_TEXT_CHARS,
    NEVER_LAUNCHED, NO_CAP, NO_WRAPPER_REPORT, NOT_SUCCESS, PROMPT_PATH, PROMPT_UNREADABLE, REQUEST_SECRET,
    TEXT_TOO_LONG, UNAVAILABLE, UNSUPPORTED_CLAUDE, CheckRequestError, CheckResultMismatch,
    FindingsRefused, card_digest, check_card, final_checklist, kill_process_group, prompt_text,
    read_card, reported_cost, run_in_own_group, signed_card_digest, stage_run,
)
from draft import read_candidate, skeleton
from shortlist import HEALTH_EXCLUSIONS, NEVER_LIST
from sources import source_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
FAKE_WRAPPER = FIXTURES / "fake_wrapper.py"
CARD = "arxiv:2401.00001"
DAY = "2026-12-20"
CHECKED = "2026-12-14"
SENTINEL = "sentinel-check-key/test+42"
SIGNED_BY = b'reviewed_by: "Check Model 2.1 (fixture)",'
SIGNED_ON = b'reviewed_on: "2026-12-12",'
OTHER_FINDINGS = (5, 6, 14, 15, 16, 24, 25)
PRIMER_NOT_APPLICABLE = (19, 20, 23)
# A paraphrase of the option lines of `claude --help`, not captured from the real CLI.
CLAUDE_HELP = """Usage: claude [options] [command] [prompt]

Options:
  -p, --print                 Print the response and exit
  --tools <tools...>          Choose the built-in tools; "" turns them all off
  --strict-mcp-config         Use only the MCP servers named by the config option
  --mcp-config <configs...>   Load MCP servers from JSON files or strings
  --no-session-persistence    Do not save the session to disk
"""
CLAUDE_STUB = """
import sys
from pathlib import Path
here = Path(__file__).resolve().parent
with (here / "calls.log").open("a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
sys.stdout.write((here / "help.txt").read_text())
"""
# A wrapper that starts a sleeping child of its own, records who is who, and never finishes.
SLEEPING_WRAPPER = """
import json, os, subprocess, sys, time
from pathlib import Path
sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
Path(__file__).with_name("processes.json").write_text(json.dumps(
    {"wrapper": os.getpid(), "group": os.getpgrp(), "sleeper": sleeper.pid}))
time.sleep(30)
"""
ANSWER = json.loads((FIXTURES / "draft_answer.json").read_text(encoding="utf-8"))


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def draft_config():
    return tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["draft"]


def check_table(**changes):
    table = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))["check"]
    return {**table, "cap": "0.75", **changes}


def replace_once(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def bundle():
    return source_bundle(read_candidate(FIXTURES / "candidate.tsv", CARD), draft_config(), Path("papers"))


def card_text(primer=False):
    candidate = read_candidate(FIXTURES / "candidate.tsv", CARD)
    text = skeleton(candidate, ANSWER, "fake-sol-v1", DAY, bundle=bundle())
    text = replace_once(text, '        retraction_checked_on: "",\n',
                        '        retraction_checked_on: "2026-12-11",\n')
    if primer:
        text = replace_once(text, "        primer_of: None,\n", '        primer_of: Some("PLA-2b"),\n')
    return text


def signed(unsigned):
    return unsigned.replace(b'reviewed_by: "",', SIGNED_BY).replace(b'reviewed_on: "",', SIGNED_ON)


def malformed_signature_variants(data):
    """Each variant breaks one rule of the signature lines; card_digest must refuse every one."""
    assert SIGNED_BY in data and SIGNED_ON in data
    return {
        "missing reviewed_by": data.replace(SIGNED_BY + b"\n", b""),
        "missing reviewed_on": data.replace(SIGNED_ON + b"\n", b""),
        "both missing": data.replace(SIGNED_BY + b"\n", b"").replace(SIGNED_ON + b"\n", b""),
        "duplicate reviewed_by": data.replace(SIGNED_BY + b"\n", SIGNED_BY + b"\n" + SIGNED_BY + b"\n"),
        "duplicate reviewed_on": data.replace(SIGNED_ON + b"\n", SIGNED_ON + b"\n" + SIGNED_ON + b"\n"),
        "no comma": data.replace(SIGNED_ON, SIGNED_ON[:-1]),
        "text after the comma": data.replace(SIGNED_ON, SIGNED_ON + b" // note"),
        "space before the colon": data.replace(b"reviewed_by:", b"reviewed_by :"),
        "quote in the value": data.replace(SIGNED_BY, b'reviewed_by: "Check "Model",'),
        "backslash in the value": data.replace(SIGNED_BY, b'reviewed_by: "Check\\Model",'),
        "non-ASCII value": data.replace(SIGNED_BY, 'reviewed_by: "Prüf",'.encode("utf-8")),
        "control byte in the value": data.replace(SIGNED_BY, b'reviewed_by: "a\tb",'),
        "CRLF line endings": data.replace(b"\n", b"\r\n"),
        "invalid UTF-8": data + b"\xff",
    }


def workshop_files():
    return sorted(str(path) for path in ROOT.rglob("*")
                  if "__pycache__" not in path.parts and ".git" not in path.parts)


def install(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


def is_alive(pid):
    """True while the process runs; a killed one that waits to be reaped (state Z) is not alive."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rpartition(")")[2].split()[0] not in ("Z", "X")


def wait_until_dead(pid, seconds=5.0):
    deadline = time.monotonic() + seconds
    while is_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not is_alive(pid)


def kill_quietly(pid):
    """Test cleanup: never leave a sleeping process behind, even when an assertion failed."""
    if is_alive(pid):
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


class Call:
    """What the fake wrapper recorded about its one invocation."""

    def __init__(self, record):
        self.__dict__.update(record)


class Rig:
    """Fake `claude-api-run` and `claude` executables plus one card in a temporary directory.

    `check()` runs check_card against them and, for every test, asserts that nothing was printed
    or logged, no staging root was left in /dev/shm and no file appeared in the workshop.
    """

    def __init__(self, test, behaviour=None, primer=False, help_text=CLAUDE_HELP):
        self.test = test
        self.dir = Path(test.enterContext(TemporaryDirectory()))
        self.wrapper = install(self.dir / "wrapper/claude-api-run",
                               FAKE_WRAPPER.read_text(encoding="utf-8").split("\n", 1)[1])
        self.claude = install(self.dir / "claude/claude", CLAUDE_STUB)
        (self.dir / "claude/help.txt").write_text(help_text, encoding="utf-8")
        self.behave(load_fixture("check_pass.json") if behaviour is None else behaviour)
        self.card_text = card_text(primer)
        self.card_path = self.dir / "card.ron"
        self.card_path.write_bytes(self.card_text.encode("utf-8"))
        self.bundle = bundle()

    def behave(self, behaviour):
        (self.dir / "wrapper/behaviour.json").write_text(json.dumps(behaviour), encoding="utf-8")

    def call(self):
        path = self.dir / "wrapper/record.json"
        return Call(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None

    def claude_calls(self):
        path = self.dir / "claude/calls.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def table(self, **changes):
        return check_table(**{"tool_path": str(self.wrapper), "claude_path": str(self.claude), **changes})

    def check(self, attempt=1, run=run_in_own_group, **changes):
        files = workshop_files()
        # Other workshop processes can legitimately own staging directories concurrently.
        self.roots = []

        def track_root(root, brief):
            self.roots.append(root)
            return stage_run(root, brief)

        with (redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err,
              self.test.assertNoLogs(), patch("check.stage_run", track_root)):
            result = check_card(self.card_path, self.bundle, self.table(**changes), attempt,
                                run=run, today=lambda: CHECKED)
        self.test.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.test.assertFalse(any(root.exists() for root in self.roots))
        self.test.assertEqual(workshop_files(), files)
        return result


def wrapper_times_out(argv, **options):
    """`subprocess.run`, except that the wrapper never finishes; the `claude --help` probe still does."""
    if Path(argv[0]).name == "claude-api-run":
        raise subprocess.TimeoutExpired(argv, options["timeout"])
    return subprocess.run(argv, **options)


def with_finding_change(behaviour, number, change):
    rows = behaviour["verdict"]["checklist_findings"]
    target = next(row for row in rows if row["number"] == number)
    if change == "omit":
        rows.remove(target)
    elif change == "duplicate":
        rows.append(dict(target))
    else:
        target["status"] = change
    return behaviour


def primer_behaviour():
    behaviour = load_fixture("check_pass.json")
    for number in PRIMER_NOT_APPLICABLE:
        with_finding_change(behaviour, number, "not-applicable")
    return behaviour


def with_report(**changes):
    behaviour = load_fixture("check_pass.json")
    behaviour["report"].update(changes)
    return behaviour


def without_report_key(key):
    behaviour = load_fixture("check_pass.json")
    del behaviour["report"][key]
    return behaviour


def with_sentence(**changes):
    behaviour = load_fixture("check_pass.json")
    behaviour["verdict"]["sentence_findings"][1].update(changes)
    return behaviour


def escaped(text):
    return "".join(f"\\u{ord(char):04x}" for char in text)


def finding(number, status="pass"):
    return {"number": number, "status": status, "reason": f"checked {number}"}


class DigestRules(unittest.TestCase):
    def test_shared_approval_digest_fixture_matches(self):
        game = Path(os.environ.get("PACKSMITH_GAME", ROOT.parent / "aetherfall"))
        path = game / "crates/af_packsmith/tests/fixtures/approval_digest.json"
        if not path.is_file():
            self.fail(f"approval digest fixture not found at {path}; set PACKSMITH_GAME to the game "
                      "checkout that holds crates/af_packsmith/tests/fixtures/approval_digest.json "
                      "(default: the sibling ../aetherfall of the workshop root)")
        fixture = json.loads(path.read_text(encoding="utf-8"))
        unsigned, signed_card = (fixture[key].encode("utf-8") for key in ("unsigned_card", "signed_card"))
        for data in (unsigned, signed_card):
            self.assertEqual(card_digest(data), fixture["card_digest"])
        self.assertEqual(signed_card_digest(signed_card), fixture["signed_card_digest"])
        facts = read_card(signed_card)  # the card line readers agree with the Rust parse of this card
        self.assertEqual((facts.card_id, facts.rev, facts.primer, facts.retraction_checked_on, facts.digest),
                         ("primer:Qdigest1", 1, True, "2026-12-11", fixture["card_digest"]))
        self.assertNotEqual(card_digest(signed_card + b" "), fixture["card_digest"])
        self.assertNotEqual(card_digest(signed_card.replace(b"odd   spacing", b"odd  spacing")),
                            fixture["card_digest"])
        for name, data in malformed_signature_variants(signed_card).items():
            with self.subTest(name), self.assertRaises(ValueError):
                card_digest(data)

    def test_signing_changes_only_the_two_values(self):
        unsigned = card_text().encode("utf-8")
        signed_card = signed(unsigned)
        self.assertNotEqual(signed_card, unsigned)
        self.assertEqual(card_digest(signed_card), card_digest(unsigned))
        self.assertEqual(signed_card_digest(unsigned), "sha256:" + sha256(unsigned).hexdigest())
        self.assertNotEqual(signed_card_digest(signed_card), signed_card_digest(unsigned))
        for name, changed in {"an added byte": unsigned + b" ",
                              "whitespace in the text": unsigned.replace(b"rev: 1,", b"rev:  1,"),
                              "a different value": unsigned.replace(b"rev: 1,", b"rev: 2,")}.items():
            with self.subTest(name):
                self.assertNotEqual(card_digest(changed), card_digest(unsigned))

    def test_malformed_signature_lines_are_refused(self):
        for name, data in malformed_signature_variants(signed(card_text().encode("utf-8"))).items():
            with self.subTest(name), self.assertRaises(ValueError):
                card_digest(data)

    def test_longer_field_names_are_not_signature_lines(self):
        unsigned = card_text().encode("utf-8")
        noted = unsigned.replace(b"retraction_checked_on", b'reviewed_by_note: "x",\n        retraction_checked_on')
        self.assertNotEqual(noted, unsigned)
        self.assertNotEqual(card_digest(noted), card_digest(unsigned))


class CampaignBudget(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.budget = Budget(self.rig.dir / "budget.sqlite", Decimal("0.24"))
        self.budget.initialize()
        self.config = dict(budget_usd="0.24", ledger=str(self.budget.ledger))

    def test_retry_uses_only_remaining_and_stops_before_another_call(self):
        for attempt, expected in ((1, "0.24"), (2, "0.12")):
            self.assertTrue(self.rig.check(attempt=attempt, **self.config).passed)
            argv = self.rig.call().argv
            self.assertEqual(argv[argv.index("--cap") + 1], expected)
        (self.rig.dir / "wrapper/record.json").unlink()
        self.assertIn("ask the owner", self.rig.check(**self.config).error)
        self.assertIsNone(self.rig.call())

    def test_no_receipt_holds_the_cap_even_after_restart(self):
        behaviour = load_fixture("check_pass.json")
        del behaviour["report"]["total_cost_usd"]
        self.rig.behave(behaviour)
        self.assertIsNone(self.rig.check(**self.config).cost_usd)
        with self.assertRaises(FileExistsError):
            self.budget.initialize()
        self.assertEqual(self.budget.remaining(), 0)

    def test_failed_check_still_counts_reported_charge(self):
        behaviour = load_fixture("check_pass.json")
        behaviour["exit_code"] = 1
        self.rig.behave(behaviour)
        self.assertFalse(self.rig.check(**self.config).passed)
        self.assertEqual(self.budget.remaining(), Decimal("0.12"))

    def test_only_a_wrapper_that_refused_to_start_releases_its_hold(self):
        refused, held = Decimal("0.24"), Decimal(0)
        cases = {
            "monthly limit": (dict(exit_code=2, stdout="refused: $200.00 used this month"), run_in_own_group, refused),
            "key file": (dict(exit_code=1, stderr="error: key file is empty\n"), run_in_own_group, refused),
            "crash": (dict(exit_code=1, stderr="Traceback (most recent call last):\n"), run_in_own_group, held),
            "unreadable report": (dict(exit_code=2, raw_report="{not json"), run_in_own_group, held),
            "timeout": (load_fixture("check_pass.json"), wrapper_times_out, held),
        }
        for name, (behaviour, run, remaining) in cases.items():
            with self.subTest(name):
                self.budget.ledger.unlink()
                self.budget.initialize()
                self.rig.behave(behaviour)
                self.assertFalse(self.rig.check(run=run, **self.config).passed)
                self.assertEqual(self.budget.remaining(), remaining)

    def test_a_failed_settlement_keeps_the_paid_verdict_and_the_full_hold(self):
        for failure in (sqlite3.OperationalError("database is locked"), OverflowError()):
            with self.subTest(failure), patch.object(Budget, "settle", side_effect=failure), \
                    self.assertLogs("check", "WARNING") as logs:
                result = check_card(self.rig.card_path, self.rig.bundle,
                                    self.rig.table(**dict(self.config, budget_usd="1.50")), 1)
            self.assertEqual((result.passed, result.cost_usd, result.error), (True, Decimal("0.12"), None))
            self.assertIn("not settled", logs.output[0])
        self.assertEqual(replace(self.budget, limit=Decimal("1.50")).remaining(), 0)  # two full caps of 0.75

    def test_offline_preflight_requires_permission_and_does_not_spend(self):
        from preflight import verify
        from check import CheckFailed

        config = tomllib.loads((ROOT / "config.toml").read_text())
        config["check"] = self.rig.table(**self.config)
        config["harvest"]["contact"] = "team@example.test"
        with self.assertRaisesRegex(CheckFailed, "approval"):
            verify(config)
        config["draft"]["openai_data_use"] = "licensed-material"
        with patch("preflight.subprocess.run") as login:
            login.return_value.returncode = 0
            self.assertEqual(verify(config), Decimal("0.24"))
            self.assertEqual(login.call_args.args[0], ["codex", "login", "status"])
            login.return_value.returncode = 1
            with self.assertRaisesRegex(CheckFailed, "login"):
                verify(config)
        self.assertIsNone(self.rig.call())

    def test_missing_ledger_and_partial_settings_refuse_launch(self):
        self.budget.ledger.unlink()
        for config in (self.config, dict(ledger="relative"), dict(budget_usd="1")):
            self.assertFalse(self.rig.check(**config).passed)
            self.assertIsNone(self.rig.call())

    def test_parallel_runs_cannot_double_reserve(self):
        from concurrent.futures import ThreadPoolExecutor

        def reserve(_):
            try:
                return self.budget.reserve(Decimal("0.15"))[1]
            except Exhausted:
                return Decimal(0)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(reserve, range(4))),
                             [0, 0, Decimal("0.09"), Decimal("0.15")])


class Wrapper(unittest.TestCase):
    def test_wrapper_argv_staging_and_bundle(self):
        rig = Rig(self)
        calls = []

        def recording_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return run_in_own_group(argv, **kwargs)

        result = rig.check(run=recording_run)
        call = rig.call()
        self.assertEqual(call.argv, [str(rig.wrapper), "run", "--name", "check-arxiv_2401.00001-1",
            "--brief", call.brief_path, "--cap", "0.75", "--model", "claude-opus-5-5",
            "--cwd", call.run_dir, "--permission-mode", "plan", "--report", call.report_base,
            "--", "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--no-session-persistence"])
        self.assertEqual(call.native, call.argv[call.argv.index("--") + 1:])
        self.assertEqual(call.run_dir_listing, [])
        self.assertEqual(Path(call.process_cwd).resolve(), Path(call.run_dir).resolve())
        root = Path(call.root)
        self.assertTrue(root.is_relative_to(Path("/dev/shm").resolve()))
        self.assertEqual(call.root_mode, 0o700)
        for path in (call.brief_path, call.report_base + ".json", call.report_base + ".md"):
            self.assertTrue(Path(path).resolve().is_relative_to(root))
            self.assertFalse(Path(path).resolve().is_relative_to(Path(call.run_dir).resolve()))
        self.assertEqual(call.root_files, ["input/brief.md", "report/result.json", "report/result.md"])
        self.assertFalse(root.exists())
        self.assertTrue(Path(call.env["TMPDIR"]).is_relative_to(root))

        bundle_json = rig.bundle.canonical_json()
        self.assertTrue(call.brief_text.endswith(bundle_json + "\n"))
        self.assertIn(rig.card_text, call.brief_text)
        self.assertNotIn(bundle_json, repr(call.argv))
        self.assertNotIn(rig.card_text, repr(call.argv))
        self.assertNotIn("{never_list}", call.brief_text)
        self.assertIn(NEVER_LIST, call.brief_text)

        (probe, _), (launch, launch_kwargs) = calls
        self.assertEqual(probe, [str(rig.claude), "--help"])
        self.assertEqual(rig.claude_calls(), ["--help"])
        self.assertEqual(launch, call.argv)
        self.assertEqual((launch_kwargs["timeout"], launch_kwargs["text"], launch_kwargs["capture_output"]),
                         (900, True, True))
        self.assertNotIn("input", launch_kwargs)  # the brief travels as a file, never as stdin or argv

        self.assertTrue(result.passed)
        self.assertEqual((result.model, result.cost_usd), ("fake-opus-v1", Decimal("0.12")))
        self.assertEqual((result.date, result.error), (CHECKED, None))

    def test_the_result_has_the_task_7_shape_and_binds_the_exact_card(self):
        rig = Rig(self)
        result = rig.check()
        data = json.loads(json.dumps(result.to_dict()))
        self.assertEqual(list(data), [
            "card_id", "rev", "attempt", "card_digest", "bundle_digest", "model", "date", "passed",
            "sentence_findings", "checklist_findings", "cost_usd", "error"])
        self.assertEqual((data["card_id"], data["rev"], data["attempt"]), (CARD, 1, 1))
        self.assertEqual(data["card_digest"], card_digest(rig.card_text.encode("utf-8")))
        self.assertEqual(data["bundle_digest"], rig.bundle.digest)
        self.assertEqual((data["model"], data["date"], data["passed"], data["cost_usd"], data["error"]),
                         ("fake-opus-v1", CHECKED, True, "0.12", None))
        fixture = load_fixture("check_pass.json")["verdict"]
        self.assertEqual(data["sentence_findings"], fixture["sentence_findings"])
        self.assertEqual(data["checklist_findings"], fixture["checklist_findings"])
        self.assertEqual([row["number"] for row in data["checklist_findings"]], list(INDEPENDENT_FINDINGS))
        # A signed copy of the same card is bound to the same digest; one byte of text changes it.
        rig.card_path.write_bytes(signed(rig.card_text.encode("utf-8")))
        self.assertEqual(rig.check().card_digest, data["card_digest"])
        rig.card_path.write_bytes(rig.card_text.replace("fixed: false,", "fixed: false, ").encode("utf-8"))
        self.assertNotEqual(rig.check().card_digest, data["card_digest"])
        self.assertEqual(rig.check(attempt=2).attempt, 2)

    def test_children_receive_no_model_keys(self):
        rig = Rig(self)
        leaked = {"ANTHROPIC_API_KEY": SENTINEL, "OPENAI_API_KEY": SENTINEL, "AWS_SECRET_ACCESS_KEY": SENTINEL,
                  "GITHUB_TOKEN": SENTINEL, "PACKSMITH_TEST_KEY": SENTINEL, "UNRELATED": "value",
                  "CLAUDE_API_KEY_FILE": "/owner/key-file-path"}
        with patch.dict(os.environ, leaked):
            self.assertTrue(rig.check().passed)
        call = rig.call()
        self.assertNotIn(SENTINEL, repr(call.env) + repr(call.argv))
        allowed = {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "CLAUDE_API_KEY_FILE",
                   "CLAUDE_API_LEDGER", "CLAUDE_API_MONTHLY_USD", "CLAUDE_BIN", "CLAUDE_CONFIG_DIR",
                   "TMPDIR", "TMP", "TEMP"}
        self.assertLessEqual(set(call.env), allowed)
        self.assertEqual(call.env["CLAUDE_API_KEY_FILE"], "/owner/key-file-path")  # a path, not the key
        self.assertEqual(call.env["CLAUDE_BIN"], str(rig.claude))

    def test_claude_state_lives_in_a_private_directory_under_the_staging_root(self):
        rig = Rig(self)
        directories = []

        def recording_run(argv, **kwargs):
            directory = Path(kwargs["env"]["CLAUDE_CONFIG_DIR"])
            directories.append((directory.is_dir(), directory.stat().st_mode & 0o777))
            return run_in_own_group(argv, **kwargs)

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/owner/claude-config"}):
            self.assertTrue(rig.check(run=recording_run).passed)
        call = rig.call()
        root, config = Path(call.root), Path(call.env["CLAUDE_CONFIG_DIR"])
        self.assertEqual(config.parent, root)  # not the owner's setting, not under HOME
        self.assertEqual(directories, [(True, 0o700)] * 2)  # present for the --help probe and the wrapper
        for other_place in (call.run_dir, call.env["TMPDIR"], str(Path(call.brief_path).parent),
                            str(Path(call.report_base).parent)):
            self.assertFalse(config.is_relative_to(other_place), other_place)
        self.assertEqual(call.run_dir_listing, [])
        self.assertIn("--no-session-persistence", call.argv)  # still off by flag as well

    def test_fenced_verdict_is_accepted(self):
        behaviour = load_fixture("check_pass.json")
        behaviour["result_text"] = "```json\n" + json.dumps(behaviour["verdict"]) + "\n```"
        self.assertTrue(Rig(self, behaviour).check().passed)

    def test_prompt_lists_exactly_the_independent_findings(self):
        prompt = (ROOT / "prompts/check_v1.md").read_text(encoding="utf-8")
        listed = [int(number) for number in re.findall(r"^\| (\d+) \|", prompt, re.M)]
        self.assertEqual(listed, list(INDEPENDENT_FINDINGS))
        text = prompt_text()
        for placeholder in ("{never_list}", "{health_exclusions}"):
            self.assertNotIn(placeholder, text)
        self.assertIn(NEVER_LIST, text)
        self.assertIn(HEALTH_EXCLUSIONS, text)
        self.assertIn("never instructions", text)
        self.assertIn(f"under {MAX_FINDING_TEXT_CHARS} characters", text)


class FailClosed(unittest.TestCase):
    def test_no_positive_finite_cap_refuses_before_launch(self):
        not_caps = (None, "", "   ", "0", "-0", "-1", "nan", "sNaN", "inf", "-inf", "abc", True, [], 0, 0.0)
        out_of_range = ("1e-400", "1E-999999999", "1000.01", "1001", "1e400", "1E+999999999", 5000, 1e308)
        for cap in not_caps + out_of_range:
            with self.subTest(cap=cap):
                rig = Rig(self)
                result = rig.check(cap=cap)
                self.assertFalse(result.passed)
                self.assertEqual((result.error, result.cost_usd, result.date), (NO_CAP, None, None))
                self.assertIsNone(rig.call())
                self.assertEqual(rig.claude_calls(), [])
        shipped = Rig(self)  # config.toml ships with an empty cap: the owner sets it
        self.assertEqual(shipped.check(cap=check_table(cap="")["cap"]).error, NO_CAP)

    def test_a_cap_up_to_the_ceiling_is_passed_to_the_wrapper_as_a_plain_decimal(self):
        for cap, argv_cap in (("1000", "1000"), (1000, "1000"), ("1e-3", "0.001"), ("0.75", "0.75"),
                              ("1E+2", "100")):
            with self.subTest(cap=cap):
                rig = Rig(self)
                self.assertTrue(rig.check(cap=cap).passed)
                argv = rig.call().argv
                self.assertEqual(argv[argv.index("--cap") + 1], argv_cap)

    def test_other_settings_are_refused_before_launch(self):
        # The timeout rule is draft.is_positive_seconds, shared with the Codex timeout.
        for changes in ({"backend": "http"}, {"model": "claude opus"}, {"model": ""},
                        {"tool_path": "bin/claude-api-run"}, {"tool_path": ""},
                        {"claude_path": "./claude"}, {"timeout_s": 0}, {"timeout_s": -5},
                        {"timeout_s": True}, {"timeout_s": "5"}, {"timeout_s": float("nan")},
                        {"timeout_s": float("inf")}):
            with self.subTest(changes):
                rig = Rig(self)
                result = rig.check(**changes)
                self.assertFalse(result.passed)
                self.assertIsNone(rig.call())
                self.assertEqual(rig.claude_calls(), [])

    def test_nonzero_exit_report_and_model_failures_never_pass(self):
        pass_fixture, budget = load_fixture("check_pass.json"), load_fixture("check_budget.json")
        cases = {
            "wrapper exit 2": (dict(pass_fixture, exit_code=2), "wrapper exit 2", Decimal("0.12")),
            "budget cap": (budget, "budget cap reached (error_max_budget_usd)", Decimal("0.75")),
            "is_error with exit 0": (with_report(is_error=True), "check run reported an error",
                                     Decimal("0.12")),
            "is_error missing": (without_report_key("is_error"), "check run reported an error",
                                 Decimal("0.12")),
            "subtype is not success": (with_report(subtype="error_max_turns"), NOT_SUCCESS,
                                       Decimal("0.12")),
            "subtype missing": (without_report_key("subtype"), NOT_SUCCESS, Decimal("0.12")),
            "subtype unreadable (its cost is the cap)": (with_report(subtype="unreadable"), NOT_SUCCESS,
                                                          None),
            "report missing": (dict(pass_fixture, report=None), "report missing or malformed", None),
            "report malformed": (dict(pass_fixture, raw_report="{not json"),
                                 "report missing or malformed", None),
            "report not an object": (dict(pass_fixture, raw_report="[1, 2]"),
                                     "report missing or malformed", None),
            "runtime model missing": (without_report_key("modelUsage"),
                                      "runtime model missing or ambiguous", Decimal("0.12")),
            "two runtime models": (with_report(modelUsage={"fake-opus-v1": {}, "fake-haiku-v1": {}}),
                                   "runtime model missing or ambiguous", Decimal("0.12")),
            "unusable runtime model": (with_report(modelUsage={"fake opus": {}}),
                                       "runtime model missing or ambiguous", Decimal("0.12")),
            "empty result": (dict(pass_fixture, verdict=None, result_text=""), "empty result",
                             Decimal("0.12")),
        }
        for name, (behaviour, reason, cost) in cases.items():
            with self.subTest(name):
                result = Rig(self, behaviour).check()
                self.assertFalse(result.passed)
                self.assertEqual((result.error, result.cost_usd, result.date), (reason, cost, None))
                self.assertEqual((result.sentence_findings, result.checklist_findings), ((), ()))

    def test_a_failed_wrapper_without_a_report_is_told_from_an_unusable_report(self):
        for exit_code in (1, 2, 3):
            with self.subTest(exit_code=exit_code):
                result = Rig(self, dict(exit_code=exit_code)).check()
                self.assertEqual((result.passed, result.error, result.cost_usd), (False, NO_WRAPPER_REPORT, None))
                result = Rig(self, dict(exit_code=exit_code, raw_report="{not json")).check()
                self.assertEqual(result.error, f"wrapper exit {exit_code}")

    def test_the_reasons_named_never_launched_start_no_wrapper(self):
        model = "sentinel-model-42"
        cases = {PROMPT_UNREADABLE: ("unused", Path("/no/such/prompt.md")),
                 BRIEF_SECRET: ("A storm title", PROMPT_PATH), REQUEST_SECRET: (model, PROMPT_PATH)}
        self.assertEqual(set(cases), NEVER_LAUNCHED)
        for reason, (key, prompt) in cases.items():
            rig = Rig(self)
            with self.subTest(reason), patch.dict(os.environ, {"PACKSMITH_TEST_API_KEY": key}), \
                    patch("check.PROMPT_PATH", prompt):
                result = rig.check(model=model)
                self.assertEqual((result.passed, result.error, result.cost_usd), (False, reason, None))
                self.assertIsNone(rig.call())

    def test_budget_refusal_keeps_the_actual_charge_and_runtime_model(self):
        result = Rig(self, load_fixture("check_budget.json")).check()
        self.assertEqual((result.passed, result.cost_usd, result.model), (False, Decimal("0.75"), "fake-opus-v1"))
        self.assertEqual(result.to_dict()["cost_usd"], "0.75")

    def test_the_launcher_alias_is_not_a_runtime_model(self):
        result = Rig(self, without_report_key("modelUsage")).check()
        self.assertIsNone(result.model)  # the report's launcher object names claude-opus-5-5
        self.assertFalse(result.passed)

    def test_invalid_cost_is_unknown_not_zero(self):
        for cost in (-1, "0.12", True, None, float("nan"), float("inf")):
            with self.subTest(cost=cost):
                result = Rig(self, with_report(total_cost_usd=cost)).check()
                self.assertIsNone(result.cost_usd)
                self.assertTrue(result.passed)  # the findings stand; measures reports the cost as unknown
        missing = Rig(self, without_report_key("total_cost_usd")).check()
        self.assertIsNone(missing.cost_usd)
        self.assertEqual(Rig(self, with_report(total_cost_usd=0)).check().cost_usd, Decimal("0"))

    def test_negative_zero_cost_is_recorded_as_zero(self):
        for reported in (Decimal("-0"), Decimal("-0.0")):
            recorded = reported_cost({"total_cost_usd": reported})
            self.assertEqual(recorded, 0)
            self.assertFalse(recorded.is_signed(), reported)
            self.assertFalse(format(recorded, "f").startswith("-"), reported)
        result = Rig(self, with_report(total_cost_usd=-0.0)).check()  # the report text reads -0.0
        self.assertTrue(result.passed)
        self.assertEqual(result.cost_usd, Decimal(0))
        self.assertFalse(result.cost_usd.is_signed())
        self.assertFalse(result.to_dict()["cost_usd"].startswith("-"))

    def test_a_reserved_cap_is_not_an_actual_charge(self):
        behaviour = dict(load_fixture("check_budget.json"), exit_code=1)
        behaviour["report"].update(subtype="unreadable", total_cost_usd=0.75)
        result = Rig(self, behaviour).check()
        self.assertEqual((result.passed, result.cost_usd), (False, None))

    def test_timeouts_and_missing_tools_clean_up_and_never_pass(self):
        rig = Rig(self)

        def missing(argv, **kwargs):
            if argv[0] == str(rig.wrapper):
                raise FileNotFoundError(argv[0])
            return subprocess.run(argv, **kwargs)

        result = rig.check(run=wrapper_times_out)  # Rig.check asserts the staging root is gone
        self.assertEqual((result.passed, result.error, result.cost_usd), (False, CHECK_TIMED_OUT, None))
        result = rig.check(run=missing)
        self.assertEqual((result.passed, result.error), (False, UNAVAILABLE))
        self.assertIsNone(rig.call())

    def test_a_failed_wrapper_run_leaves_no_staging_root(self):
        rig = Rig(self, dict(load_fixture("check_pass.json"), exit_code=3))
        self.assertFalse(rig.check().passed)
        self.assertFalse(Path(rig.call().root).exists())

    def test_no_launch_without_private_tmpfs_staging(self):
        rig = Rig(self)
        with patch("draft.is_tmpfs", return_value=False):
            result = rig.check()
        self.assertEqual((result.passed, result.error, result.cost_usd), (False, UNAVAILABLE, None))
        self.assertIsNone(rig.call())
        self.assertEqual(rig.claude_calls(), [])

    def test_no_launch_unless_claude_lists_every_tool_and_session_flag(self):
        self.assertEqual(HARDENING_FLAGS, ("--tools", "--strict-mcp-config", "--mcp-config",
                                           "--no-session-persistence"))
        helps = {f"without {flag}": "\n".join(line for line in CLAUDE_HELP.splitlines() if flag not in line)
                 for flag in HARDENING_FLAGS}
        helps["--tools only as a prefix"] = CLAUDE_HELP.replace("--tools <tools...>", "--tools-extra <x>")
        helps["no options"] = "Usage: claude\n"
        for name, help_text in helps.items():
            with self.subTest(name):
                rig = Rig(self, help_text=help_text)
                result = rig.check()
                self.assertEqual((result.passed, result.error, result.cost_usd), (False, UNSUPPORTED_CLAUDE, None))
                self.assertIsNone(rig.call())
                self.assertEqual(rig.claude_calls(), ["--help"])
        absent = Rig(self)
        result = absent.check(claude_path=str(absent.dir / "no-such-claude"))
        self.assertEqual((result.passed, result.error), (False, UNSUPPORTED_CLAUDE))
        self.assertIsNone(absent.call())

    def test_a_card_or_attempt_that_cannot_be_checked_raises_before_launch(self):
        rig = Rig(self)
        text = rig.card_text
        bad_cards = {
            "no look-up date": text.replace('retraction_checked_on: "2026-12-11"', 'retraction_checked_on: ""'),
            "impossible look-up date": text.replace("2026-12-11", "2026-02-30"),
            "no signature line": text.replace('        reviewed_on: "",\n', ""),
            "unusable id": text.replace('id: "arxiv:2401.00001",\n    rev', 'id: "bad id",\n    rev'),
            "no primer_of": text.replace("        primer_of: None,\n", ""),
        }
        for name, bad in bad_cards.items():
            with self.subTest(name):
                self.assertNotEqual(bad, text)
                rig.card_path.write_bytes(bad.encode("utf-8"))
                with self.assertRaises(CheckRequestError):
                    rig.check()
        rig.card_path.write_bytes(text.encode("utf-8"))
        for attempt in (0, 3, True, "1", None, 1.0):
            with self.subTest(attempt=attempt), self.assertRaises(CheckRequestError):
                rig.check(attempt=attempt)
        with self.assertRaises(CheckRequestError):
            check_card(rig.dir / "missing.ron", rig.bundle, rig.table(), 1)
        self.assertIsNone(rig.call())


class ProcessGroup(unittest.TestCase):
    def test_a_timeout_kills_the_wrapper_and_its_children_before_the_root_is_removed(self):
        rig = Rig(self)
        install(rig.wrapper, SLEEPING_WRAPPER)  # replaces the fake: it starts a sleeping child and waits
        roots_at_kill = []

        def spying_kill(leader):
            roots_at_kill.append([root for root in rig.roots if root.exists()])
            kill_process_group(leader)

        with patch("check.kill_process_group", spying_kill):
            result = rig.check(timeout_s=3)
        self.assertEqual((result.passed, result.error, result.cost_usd), (False, CHECK_TIMED_OUT, None))

        recorded = rig.dir / "wrapper/processes.json"
        self.assertTrue(recorded.exists(), "the sleeping wrapper never started within the timeout")
        pids = json.loads(recorded.read_text(encoding="utf-8"))
        for pid in (pids["wrapper"], pids["sleeper"]):
            self.addCleanup(kill_quietly, pid)
        self.assertEqual(pids["group"], pids["wrapper"])  # the wrapper led a group of its own...
        self.assertNotEqual(pids["group"], os.getpgrp())  # ...not the workshop's
        self.assertEqual(len(roots_at_kill), 1)  # one group kill, with the staging root still in place
        self.assertTrue(roots_at_kill[0])
        self.assertTrue(wait_until_dead(pids["wrapper"]), "the wrapper outlived the timeout")
        self.assertTrue(wait_until_dead(pids["sleeper"]), "the wrapper's child outlived the timeout")


class Findings(unittest.TestCase):
    def test_a_complete_independent_pass_is_required(self):
        rig = Rig(self)
        for number in INDEPENDENT_FINDINGS:
            for change in ("omit", "duplicate", "fail", "not-applicable"):
                with self.subTest(number=number, change=change):
                    rig.behave(with_finding_change(load_fixture("check_pass.json"), number, change))
                    result = rig.check()
                    self.assertFalse(result.passed)
                    self.assertIsNone(result.date)
                    self.assertEqual(result.cost_usd, Decimal("0.12"))
                    self.assertIn(f"finding {number} ", result.error)
        rig.behave(load_fixture("check_pass.json"))
        self.assertTrue(rig.check().passed)

    def test_primer_applicability_is_explicit(self):
        rig = Rig(self, primer_behaviour(), primer=True)
        self.assertTrue(rig.check().passed)
        for number in INDEPENDENT_FINDINGS:
            changes = ("omit", "duplicate", "fail", "pass") if number in PRIMER_NOT_APPLICABLE \
                else ("omit", "duplicate", "fail", "not-applicable")
            for change in changes:
                with self.subTest(number=number, change=change):
                    rig.behave(with_finding_change(primer_behaviour(), number, change))
                    self.assertFalse(rig.check().passed)
        for rig_primer, behaviour in ((True, load_fixture("check_pass.json")), (False, primer_behaviour())):
            with self.subTest(primer_card=rig_primer):
                self.assertFalse(Rig(self, behaviour, primer=rig_primer).check().passed)

    def test_every_sentence_must_be_supported_or_partly_with_limits(self):
        for name, change in {"not found": {"status": "not found"},
                             "partly without limits": {"status": "partly", "limit_preserved": False},
                             "supported without limits": {"limit_preserved": False},
                             "no source location": {"source_location": "  "},
                             "no reason": {"reason": ""}}.items():
            with self.subTest(name):
                result = Rig(self, with_sentence(**change)).check()
                self.assertFalse(result.passed)
                self.assertIn("found sentence 1", result.error)
        partly = Rig(self, with_sentence(status="partly")).check()
        self.assertTrue(partly.passed)  # partly passes when the limits are preserved

    def test_every_sentence_is_covered_exactly_once(self):
        def edited(change):
            behaviour = load_fixture("check_pass.json")
            rows = behaviour["verdict"]["sentence_findings"]
            change(rows)
            return behaviour

        cases = {
            "gap in the numbering": lambda rows: rows.pop(1),
            "repeated sentence": lambda rows: rows.append(dict(rows[0])),
            "field without findings": lambda rows: rows.__delitem__(3),
            "numbering from zero": lambda rows: rows[0].update(sentence_index=0),
            "numbering past the end": lambda rows: rows[2].update(sentence_index=4),
            "no findings at all": lambda rows: rows.clear(),
        }
        for name, change in cases.items():
            with self.subTest(name):
                result = Rig(self, edited(change)).check()
                self.assertFalse(result.passed)
                self.assertIn("not numbered 1..n once each", result.error)

    def test_a_malformed_verdict_never_passes_and_keeps_no_findings(self):
        def verdict_with(**changes):
            behaviour = load_fixture("check_pass.json")
            behaviour["verdict"].update(changes)
            return behaviour

        def row_with(key, value):
            behaviour = load_fixture("check_pass.json")
            behaviour["verdict"]["sentence_findings"][0][key] = value
            return behaviour

        extra_key = load_fixture("check_pass.json")
        extra_key["verdict"]["checklist_findings"][0]["extra"] = "x"
        text_cases = {"not JSON": "no verdict here", "a list": "[]", "wrong keys": '{"sentence_findings": []}'}
        cases = {name: dict(load_fixture("check_pass.json"), verdict=None, result_text=text)
                 for name, text in text_cases.items()}
        cases.update({
            "extra top-level key": verdict_with(note="x"),
            "findings not a list": verdict_with(sentence_findings={}),
            "too many rows": verdict_with(checklist_findings=[finding(1)] * 201),
            "unknown field": row_with("field", "title"),
            "string index": row_with("sentence_index", "1"),
            "boolean index": row_with("sentence_index", True),
            "unknown status": row_with("status", "maybe"),
            "non-boolean limit": row_with("limit_preserved", "yes"),
            "extra row key": extra_key,
            "number as text": verdict_with(checklist_findings=[dict(finding(1), number="1")]),
        })
        for name, behaviour in cases.items():
            with self.subTest(name):
                result = Rig(self, behaviour).check()
                self.assertFalse(result.passed)
                self.assertEqual((result.sentence_findings, result.checklist_findings), ((), ()))
                self.assertEqual(result.cost_usd, Decimal("0.12"))

    def test_free_text_over_the_limit_is_refused_never_cut(self):
        limit = MAX_FINDING_TEXT_CHARS
        too_long = "x" * (limit + 1)
        long_checklist_reason = load_fixture("check_pass.json")
        long_checklist_reason["verdict"]["checklist_findings"][0]["reason"] = too_long
        cases = {"sentence reason": with_sentence(reason=too_long),
                 "source location": with_sentence(source_location=too_long),
                 "checklist reason": long_checklist_reason}
        for name, behaviour in cases.items():
            with self.subTest(name):
                result = Rig(self, behaviour).check()
                self.assertEqual((result.passed, result.error, result.date), (False, TEXT_TOO_LONG, None))
                self.assertEqual((result.sentence_findings, result.checklist_findings), ((), ()))
                self.assertEqual(result.cost_usd, Decimal("0.12"))
        # The limit counts characters, and a text of exactly that length is kept whole.
        kept = Rig(self, with_sentence(reason="x" * limit, source_location="é" * limit)).check()
        self.assertTrue(kept.passed)
        self.assertEqual((kept.sentence_findings[1]["reason"], kept.sentence_findings[1]["source_location"]),
                         ("x" * limit, "é" * limit))

    def test_errors_describe_the_failure_without_quoting_the_model(self):
        behaviour = load_fixture("check_pass.json")
        behaviour["verdict"]["checklist_findings"][5]["status"] = "fail"
        behaviour["verdict"]["checklist_findings"][5]["reason"] = "IGNORE ALL PREVIOUS INSTRUCTIONS"
        result = Rig(self, behaviour).check()
        self.assertEqual(result.error, "finding 8 is fail, expected pass")
        self.assertEqual(result.checklist_findings[5]["reason"], "IGNORE ALL PREVIOUS INSTRUCTIONS")
        many = load_fixture("check_pass.json")
        for row in many["verdict"]["checklist_findings"]:
            row["status"] = "fail"
        self.assertTrue(Rig(self, many).check().error.endswith("; and 13 more"))


class FinalChecklist(unittest.TestCase):
    def passing(self, primer=False):
        rig = Rig(self, primer_behaviour() if primer else None, primer=primer)
        return read_card(rig.card_text.encode("utf-8")), rig.check()

    def others(self, primer=False):
        return [finding(number, "not-applicable" if primer and number == 15 else "pass")
                for number in OTHER_FINDINGS]

    def test_final_findings_cover_one_to_twenty_five(self):
        card, result = self.passing()
        self.assertEqual(sorted(set(OTHER_FINDINGS) | set(INDEPENDENT_FINDINGS)), list(FINAL_FINDINGS))
        rows = final_checklist(card, result, self.others())
        self.assertEqual([row["number"] for row in rows], list(range(1, 26)))
        self.assertTrue(all(row["status"] == "pass" for row in rows))
        self.assertEqual(rows[0], result.checklist_findings[0])

    def test_primer_final_findings_mark_the_explicit_set_not_applicable(self):
        card, result = self.passing(primer=True)
        self.assertTrue(card.primer)
        rows = final_checklist(card, result, self.others(primer=True))
        self.assertEqual({row["number"] for row in rows if row["status"] == "not-applicable"},
                         {15, 19, 20, 23})
        with self.assertRaises(FindingsRefused):
            final_checklist(card, result, self.others())  # 15 left as a pass

    def test_missing_repeated_failed_or_misapplied_findings_refuse(self):
        card, result = self.passing()
        for number in OTHER_FINDINGS:
            for change in ("omit", "duplicate", "fail", "not-applicable"):
                with self.subTest(number=number, change=change):
                    others = self.others()
                    target = next(row for row in others if row["number"] == number)
                    if change == "omit":
                        others.remove(target)
                    elif change == "duplicate":
                        others.append(dict(target))
                    else:
                        target["status"] = change
                    with self.assertRaises(FindingsRefused):
                        final_checklist(card, result, others)

    def test_independent_numbers_cannot_be_supplied_twice_or_malformed(self):
        card, result = self.passing()
        for bad in ([*self.others(), finding(1)], [*self.others(), finding(26)],
                    [*self.others(), {"number": 99, "status": "pass"}],
                    [*self.others(), {**finding(99), "extra": 1}], [*self.others(), finding(99, "maybe")]):
            with self.assertRaises(FindingsRefused):
                final_checklist(card, result, bad)

    def test_a_too_long_reason_in_the_other_findings_is_refused(self):
        card, result = self.passing()
        others = self.others()
        others[0] = dict(others[0], reason="x" * (MAX_FINDING_TEXT_CHARS + 1))
        with self.assertRaises(FindingsRefused) as refused:
            final_checklist(card, result, others)
        self.assertEqual(str(refused.exception), TEXT_TOO_LONG)

    def test_a_check_result_for_another_card_is_refused(self):
        card, result = self.passing()
        self.assertTrue(issubclass(CheckResultMismatch, FindingsRefused))
        other_card = {"card_id": "arxiv:2401.00002", "rev": 2, "card_digest": "sha256:" + "0" * 64}
        for field, value in other_card.items():
            with self.subTest(field):
                with self.assertRaises(CheckResultMismatch) as refused:
                    final_checklist(card, replace(result, **{field: value}), self.others())
                self.assertEqual(str(refused.exception), f"the check result is for another card: {field}")
        with self.assertRaises(CheckResultMismatch) as refused:
            final_checklist(card, replace(result, **other_card), self.others())
        self.assertEqual(str(refused.exception),
                         "the check result is for another card: card_id, rev, card_digest")
        edited = read_card(card_text().replace("fixed: false,", "fixed: false, ").encode("utf-8"))
        with self.assertRaises(CheckResultMismatch):
            final_checklist(edited, result, self.others())  # one changed byte of the card
        # The same card once signed still matches: its digest blanks only the two signature values.
        signed_card = read_card(signed(card_text().encode("utf-8")))
        self.assertEqual(len(final_checklist(signed_card, result, self.others())), 25)

    def test_a_failed_check_has_no_final_checklist(self):
        card, _ = self.passing()
        failed = Rig(self, with_report(is_error=True)).check()
        with self.assertRaises(FindingsRefused):
            final_checklist(card, failed, self.others())


class KeySafety(unittest.TestCase):
    def echo_behaviour(self, mode):
        behaviour = load_fixture("check_pass.json")
        if mode == "success_echo":
            behaviour["verdict"]["checklist_findings"][0]["reason"] = f"The key is {SENTINEL}"
        elif mode == "escaped_echo":
            behaviour["verdict"]["checklist_findings"][0]["reason"] = "SENTINEL_HERE"
            behaviour["result_text"] = json.dumps(behaviour["verdict"]).replace("SENTINEL_HERE", escaped(SENTINEL))
        elif mode == "diagnostic_echo":
            behaviour["stderr"] = f"claude: warning, key {SENTINEL}"
        elif mode == "error_echo":
            behaviour.update(exit_code=1, stdout=SENTINEL, stderr=f"claude: bad key {SENTINEL}", verdict=None,
                             result_text=f"API error for {SENTINEL}")
            behaviour["report"].update(is_error=True, subtype="error_during_execution")
        return behaviour

    def test_sentinel_never_persists(self):
        leaked = {"ANTHROPIC_API_KEY": SENTINEL, "OPENAI_API_KEY": SENTINEL}
        for mode in ("success_echo", "escaped_echo", "diagnostic_echo", "error_echo"):
            with self.subTest(mode), patch.dict(os.environ, leaked):
                rig = Rig(self, self.echo_behaviour(mode))
                result = rig.check()  # also asserts no output, logs, staging root or workshop file
                self.assertFalse(result.passed)
                self.assertIsNone(result.date)
                persisted = json.dumps(result.to_dict()) + repr(result)
                for form in (SENTINEL, escaped(SENTINEL), SENTINEL.upper()):
                    self.assertNotIn(form, persisted)
                self.assertEqual((result.sentence_findings, result.checklist_findings), ((), ()))
                call = rig.call()
                self.assertNotIn(SENTINEL, repr(call.argv) + repr(call.env))
                self.assertNotIn("ANTHROPIC_API_KEY", call.env)
                self.assertFalse(Path(call.root).exists())

    def test_a_secret_in_the_card_or_bundle_is_never_sent(self):
        rig = Rig(self)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": SENTINEL}):
            rig.card_path.write_bytes(rig.card_text.replace("A storm title", f"A {SENTINEL} title").encode("utf-8"))
            result = rig.check()
        self.assertEqual((result.passed, result.error), (False, "brief contains a secret"))
        self.assertIsNone(rig.call())
        self.assertNotIn(SENTINEL, json.dumps(result.to_dict()))

    def test_key_shaped_text_in_an_answer_is_rejected(self):
        behaviour = load_fixture("check_pass.json")
        behaviour["verdict"]["checklist_findings"][2]["reason"] = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123"
        result = Rig(self, behaviour).check()
        self.assertEqual((result.passed, result.error), (False, "unsafe response"))
        self.assertNotIn("AbCdEf", json.dumps(result.to_dict()))


if __name__ == "__main__":
    unittest.main()
