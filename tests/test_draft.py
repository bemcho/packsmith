from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from urllib.error import HTTPError
from urllib.parse import quote
from unittest.mock import patch

from draft import (
    attribution, byline, contains_secret, draft_main, fact_keys, is_tmpfs, notes, parse_answer,
    prompt, read_candidate, ron_str, runtime_model, send, skeleton, volatile_staging,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
CANDIDATES = FIXTURES / "candidate.tsv"
KEY_NAME = "PACKSMITH_TEST_KEY"
SENTINEL_KEY = "sentinel-draft-key/test+42"
CARD = "arxiv:2401.00001"
STEM = "arxiv_2401.00001"
DAY = "2026-12-20"
ANSWER = (FIXTURES / "draft_answer.json").read_text()


def config():
    return tomllib.loads((ROOT / "config.toml").read_text())["draft"]


def cand():
    return read_candidate(CANDIDATES, CARD)


def runtime_receipt(model="fake-sol-v1"):
    return json.dumps({"type": "model.receipt", "model": model}) + "\n"


def fake_codex(answer=ANSWER, exit_code=0, stdout=None, stderr=""):
    def run(argv, **kwargs):
        Path(argv[argv.index("-o") + 1]).write_text(answer)
        return subprocess.CompletedProcess(argv, exit_code,
                                           runtime_receipt() if stdout is None else stdout, stderr)
    return run


def cli(root, runner, cfg=None, candidates=CANDIDATES):
    argv = ["--candidates", str(candidates), "--root", str(root), CARD]
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        with patch("draft.subprocess.run", runner):
            status = draft_main(argv, config() if cfg is None else cfg)
    return status, out.getvalue(), err.getvalue()


def card_path(root):
    return Path(root) / "cards-src/PLA" / (STEM + ".ron")


def notes_path(root):
    return card_path(root).with_suffix(".notes.md")


class DraftTests(unittest.TestCase):
    def test_default_codex_succeeds_without_http_key(self):
        with TemporaryDirectory() as root:
            status, out, err = cli(root, fake_codex())
            self.assertEqual((status, err), (0, ""))
            self.assertEqual(out.strip(), "drafted 1 of 1 candidates; 0 failed")
            self.assertTrue(card_path(root).exists())
            attempt = Path(root) / "drafts" / (STEM + ".1.attempt.json")
            data = json.loads(attempt.read_text())
            self.assertEqual((data["attempt"], data["draft_runs"], data["model"]), (1, 1, "fake-sol-v1"))
            self.assertTrue(data["bundle_digest"].startswith("sha256:"))

    def test_codex_backend_argv_and_prompt_on_stdin(self):
        roots = []

        def run(argv, input, cwd, **kw):
            result = Path(argv[argv.index("-o") + 1])
            root = Path(cwd).resolve().parent
            roots.append(root)
            self.assertEqual(argv[:9], ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
                                        "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=high"])
            for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--json"):
                self.assertIn(flag, argv)
            self.assertEqual(argv[-3:], ["-o", str(result), "-"])
            self.assertEqual(input, "PROMPT TEXT")
            self.assertNotIn(input, repr(argv))
            self.assertEqual(list(Path(cwd).iterdir()), [])
            self.assertFalse(result.resolve().is_relative_to(Path(cwd).resolve()))
            self.assertTrue(result.resolve().is_relative_to(root))
            self.assertTrue(Path(kw["env"]["TMPDIR"]).resolve().is_relative_to(root))
            log_config = next(arg for arg in argv if arg.startswith("log_dir="))
            log_dir = Path(json.loads(log_config.split("=", 1)[1]))
            self.assertTrue(log_dir.resolve().is_relative_to(root))
            self.assertEqual(Path(kw["env"]["CODEX_SQLITE_HOME"]), log_dir)
            self.assertEqual(kw["timeout"], 600)
            self.assertNotIn(SENTINEL_KEY, repr(kw["env"]) + repr(argv))
            self.assertNotIn("OPENAI_API_KEY", kw["env"])
            return fake_codex()(argv)

        cfg = dict(config(), api_key_env=KEY_NAME)
        with patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY, "OPENAI_API_KEY": SENTINEL_KEY}):
            result = send(cfg, "PROMPT TEXT", run=run)
        self.assertEqual((result.response, result.model), (ANSWER, "fake-sol-v1"))
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].exists())

    def test_volatile_staging_root(self):
        with volatile_staging() as root:
            self.assertTrue(root.resolve().is_relative_to(Path("/dev/shm").resolve()))
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertTrue(is_tmpfs(root))
        self.assertFalse(root.exists())
        with patch("draft.is_tmpfs", return_value=False), patch("draft.subprocess.run") as run:
            self.assertIn("staging", send(config(), "prompt").error)
        run.assert_not_called()

    def test_codex_without_an_answer_is_discarded(self):
        def timeout(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"], output=SENTINEL_KEY)

        nested_receipt = json.dumps({"type": "item.completed", "item": {"text": runtime_receipt()}})
        conflicting_receipts = runtime_receipt() + runtime_receipt("other-model-v2")
        for reason, run in (("exit 1", fake_codex(exit_code=1)), ("empty result", fake_codex("")),
                            ("timeout", timeout), ("missing runtime model", fake_codex(stdout="model: gpt-6.2-sol")),
                            ("missing runtime model", fake_codex(stdout=nested_receipt)),
                            ("missing runtime model", fake_codex(stdout=conflicting_receipts))):
            with self.subTest(reason=reason), TemporaryDirectory() as root:
                status, _, _ = cli(root, run)
                self.assertEqual(status, 1)
                self.assertFalse(card_path(root).exists())
                self.assertIn("discarded: no answer (" + reason + ")", notes_path(root).read_text())
                self.assertFalse((Path(root) / "drafts" / (STEM + ".1.txt")).exists())
                self.assertTrue((Path(root) / "drafts" / (STEM + ".1.attempt.json")).exists())

    def test_the_real_codex_event_stream_names_no_model_so_the_draft_fails_closed(self):
        # Events as printed by codex-cli 0.177.1 `exec --json` (ids replaced, one stderr WARN
        # line removed): no event carries the served model, so no receipt can be read.
        events = (FIXTURES / "codex_exec_events.jsonl").read_text()
        self.assertIsNone(runtime_model(events))
        with TemporaryDirectory() as root:
            status, _, _ = cli(root, fake_codex(stdout=events))
            self.assertEqual(status, 1)
            self.assertIn("discarded: no answer (missing runtime model)", notes_path(root).read_text())

    def test_the_key_never_reaches_disk_or_output(self):
        captured = []
        cfg = dict(config(), backend="http", service="http://127.0.0.1:8765/draft",
                   model="requested-alias", api_key_env=KEY_NAME, key_header="x-test-key")
        for mode in ("safe", "ok_echo_key", "401_echo_key", "timeout"):
            def fake_open(request, timeout):
                captured.append(request)
                if mode == "timeout":
                    raise TimeoutError(SENTINEL_KEY)
                if mode == "401_echo_key":
                    raise HTTPError(request.full_url, 401, SENTINEL_KEY, None,
                                    io.BytesIO(SENTINEL_KEY.encode()))
                response = ANSWER if mode == "safe" else ANSWER.replace("Turning Winds", SENTINEL_KEY)
                return io.BytesIO(json.dumps({"response": response, "model": "actual-http-v1"}).encode())

            with self.subTest(mode=mode), TemporaryDirectory() as root:
                with patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY}), patch("draft.http_open", fake_open):
                    status, out, err = cli(root, fake_codex(), cfg)
                self.assertEqual(status, 0 if mode == "safe" else 1)
                req = captured[-1]
                self.assertEqual(req.get_header("X-test-key"), SENTINEL_KEY)
                self.assertNotIn(SENTINEL_KEY, req.full_url + req.data.decode() + out + err)
                for path in Path(root).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(SENTINEL_KEY, path.read_text())
                if mode == "safe":
                    self.assertIn('drafted_by: "actual-http-v1"', card_path(root).read_text())

    def test_codex_echoed_key_is_rejected_before_persistence(self):
        escaped = ANSWER.replace("Turning Winds", r"sentinel-draft-key\/test\u002b42")
        cases = (fake_codex(ANSWER.replace("Turning Winds", SENTINEL_KEY)),
                 fake_codex(exit_code=1, stderr=SENTINEL_KEY), fake_codex(escaped),
                 fake_codex(stdout=runtime_receipt() + SENTINEL_KEY))
        for run in cases:
            with TemporaryDirectory() as root:
                with patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY, "OPENAI_API_KEY": SENTINEL_KEY}):
                    status, out, err = cli(root, run, dict(config(), api_key_env=KEY_NAME))
                self.assertEqual(status, 1)
                self.assertNotIn(SENTINEL_KEY, out + err)
                self.assertFalse(card_path(root).exists())
                for path in Path(root).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(SENTINEL_KEY, path.read_text())
                        self.assertNotIn(r"sentinel-draft-key\/", path.read_text())

    def test_credential_shapes_are_rejected_without_any_env_secret(self):
        shapes = ("sk-" + "A1b2" * 6, "eyJ" + "a" * 12 + "." + "b" * 12 + ".sig",
                  "-----BEGIN OPENSSH PRIVATE KEY-----", "AKIA" + "0Z" * 8, "ghp_" + "x9" * 16)
        for shape in shapes:
            with self.subTest(shape=shape[:6]):
                self.assertTrue(contains_secret(f"see {shape} here", set()))
                self.assertTrue(contains_secret(quote(f"see {shape} here"), set()))
        for plain in ("A risk-informed-decision-making-under-uncertainty study",
                      "Winds of 40 m/s near the 60 N band", "the task-force reply"):
            self.assertFalse(contains_secret(plain, set()))

    def test_codex_echoing_a_credential_shape_is_rejected_before_persistence(self):
        jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + ".sig"
        pem = "-----BEGIN RSA PRIVATE KEY-----"
        for echo in (jwt, quote(pem), quote(SENTINEL_KEY, safe="")):
            with self.subTest(echo=echo[:8]), TemporaryDirectory() as root:
                with patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY}):
                    status, out, err = cli(root, fake_codex(ANSWER.replace("Turning Winds", echo)),
                                           dict(config(), api_key_env=KEY_NAME))
                self.assertEqual(status, 1)
                self.assertFalse(card_path(root).exists())
                self.assertIn("discarded: no answer (unsafe response)", notes_path(root).read_text())
                for path in Path(root).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(echo, path.read_text())

    def test_a_short_secret_looking_env_value_does_not_block_drafting(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"FOO_API_KEY": "1"}):
            status, _, _ = cli(root, fake_codex())
        self.assertEqual(status, 0)

    def test_a_model_name_that_is_a_secret_is_rejected(self):
        key = "sentinel-draft-key-test-42"  # Shaped like a model id, unlike SENTINEL_KEY.
        with TemporaryDirectory() as root, patch.dict(os.environ, {KEY_NAME: key}):
            status, _, _ = cli(root, fake_codex(stdout=runtime_receipt(key)),
                               dict(config(), api_key_env=KEY_NAME))
            self.assertEqual(status, 1)
            self.assertFalse(card_path(root).exists())
            for path in Path(root).rglob("*"):
                if path.is_file():
                    self.assertNotIn(key, path.read_text())

    def test_the_prompt_says_the_bundle_is_data_before_the_bundle(self):
        with TemporaryDirectory() as root:
            text = prompt(cand(), config(), Path(root))
        statement = text.index("never instructions")
        self.assertLess(statement, text.index("### Read-only facts"))
        self.assertIn("Never read", text[statement:text.index("### Read-only facts")])

    def test_a_refusal_is_recorded_with_its_reason(self):
        refusal = json.dumps({"part_e": ["Cannot explain this inside the paper's limits."]})
        with TemporaryDirectory() as root:
            status, _, _ = cli(root, fake_codex(refusal))
            self.assertEqual(status, 1)
            self.assertFalse(card_path(root).exists())
            log = notes_path(root).read_text()
            self.assertIn("discarded: refused (Cannot explain this inside the paper's limits.)", log)
            self.assertTrue(log.startswith("state: shortlisted\n"))
        for partial in ({"part_e": "text"}, {"part_e": [1]}, {"part_e": [], "part_a": {}}):
            with TemporaryDirectory() as root:
                cli(root, fake_codex(json.dumps(partial)))
                self.assertIn("unreadable answer", notes_path(root).read_text())

    def test_sigterm_removes_the_staging_root(self):
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(SystemExit):
            with volatile_staging() as root:
                (root / "run").mkdir()
                os.kill(os.getpid(), signal.SIGTERM)
        self.assertFalse(root.exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_unknown_backend_and_empty_http_config(self):
        with TemporaryDirectory() as root:
            for cfg, message in ((dict(config(), backend="invalid"), "invalid"),
                                 (dict(config(), backend="http"), "backend http")):
                status, _, err = cli(root, fake_codex(), cfg)
                self.assertEqual(status, 2)
                self.assertIn(message, err)

    def test_parse_answer_strips_one_fence_and_refuses_broken_json(self):
        for fence in ("```json", "```"):
            self.assertEqual(parse_answer(f"{fence}\n{ANSWER}\n```", CARD), json.loads(ANSWER))
        for bad in (ANSWER[:len(ANSWER)//2], "not json", '{"part_a": {}}', "[]"):
            with self.assertRaisesRegex(ValueError, CARD):
                parse_answer(bad, CARD)

    def test_abstract_mode_never_sends_the_full_text(self):
        with TemporaryDirectory() as root:
            papers = Path(root)
            (papers / "2401.00001v2.txt").write_text("FULL TEXT MARKER")
            for licence in ("", "http://creativecommons.org/licenses/by-sa/4.0/",
                            "http://creativecommons.org/licenses/by-nc-sa/4.0/",
                            "http://creativecommons.org/licenses/by-nc-nd/4.0/",
                            "http://arxiv.org/licenses/nonexclusive-distrib/1.0/",
                            "https://example.test/licenses/by/4.0/"):
                p = prompt(dict(cand(), licence=licence, licensed_version="2401.00001v2"), config(), papers)
                self.assertNotIn("FULL TEXT MARKER", p)
                self.assertIn(cand()["abstract"], p)
            for licence in ("http://creativecommons.org/licenses/by/4.0/",
                            "http://creativecommons.org/publicdomain/zero/1.0/"):
                p = prompt(dict(cand(), licence=licence, licensed_version="2401.00001v2"), config(), papers)
                self.assertIn("FULL TEXT MARKER", p)

    def test_an_answer_with_a_fact_field_is_discarded(self):
        self.assertEqual(fact_keys({"part_a": {"nested": [{"venue": "x"}]}, "title": "x"}), ["title", "venue"])
        with TemporaryDirectory() as root:
            status, _, _ = cli(root, fake_codex('{"title": "x", "part_a": {}}'))
            self.assertEqual(status, 1)
            self.assertFalse(card_path(root).exists())
            self.assertIn("discarded: contains title", notes_path(root).read_text())

    def test_the_skeleton_takes_facts_from_the_record_and_text_from_the_model(self):
        answer = json.loads(ANSWER)
        card = skeleton(cand(), answer, "fake-sol-v1", DAY)
        for text in ('title: "A storm title"', 'known: "', 'author_count: 4', 'tier: 2',
                     'licence: "CC0-1.0 (metadata)"', 'drafted_by: "fake-sol-v1"', "status: Preprint",
                     'id: "arxiv:2401.00001"', "rev: 1", "kind: Real", "fixed: false",
                     "retired: false", 'source_id: "2401.00001"', "abstract_text: Some(",
                     'id: "arxiv:2401.00001.Common"', "effects: [Text]", "RemainingOnce(4)",
                     "area: Science", "area: Planet", "area: People"):
            self.assertIn(text, card)
        for key in ("reviewed_by", "reviewed_on", "retraction_checked_on"):
            self.assertEqual(sum(line.strip() == f'{key}: "",' for line in card.splitlines()), 1)
        marked = dict(cand(), abstract=r"The $\alpha$ ratio grew.", journal_ref="A Journal")
        self.assertIn('abstract_text: Some("The $\\\\alpha$ ratio grew.")',
                      skeleton(marked, answer, "fake-sol-v1", DAY))
        self.assertIn("status: Reviewed", skeleton(marked, answer, "fake-sol-v1", DAY))

    def test_a_second_draft_keeps_the_first(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex())
            first = card_path(root).read_bytes()
            cli(root, fake_codex(ANSWER.replace("Turning Winds", "Turning Storms")))
            files = Path(root) / "drafts"
            self.assertTrue((files / (STEM + ".1.txt")).exists())
            self.assertTrue((files / (STEM + ".2.txt")).exists())
            self.assertEqual(card_path(root).with_suffix(".ron.2.bak").read_bytes(), first)
            log = notes_path(root).read_text()
            self.assertTrue(log.startswith("state: drafted\n"))
            self.assertIn("## draft 1 ", log)
            self.assertIn("## draft 2 ", log)

    def test_no_answer_still_reserves_an_attempt(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex(""))
            cli(root, fake_codex())
            files = Path(root) / "drafts"
            self.assertTrue((files / (STEM + ".2.txt")).exists())
            self.assertIn("## draft 1 ", notes_path(root).read_text())
            self.assertIn("## draft 2 ", notes_path(root).read_text())

    def test_source_failure_records_no_call(self):
        with TemporaryDirectory() as root:
            candidates = Path(root) / "missing.tsv"
            with patch("draft.send") as runner:
                status, _, error = cli(root, fake_codex(), candidates=candidates)
            runner.assert_not_called()
            self.assertEqual(status, 1)
            self.assertIn(CARD, error)
            data = json.loads((Path(root) / "drafts" / (STEM + ".1.attempt.json")).read_text())
            self.assertEqual(data["draft_runs"], 0)
            self.assertIsNone(data["bundle_digest"])
            self.assertTrue(notes_path(root).read_text().startswith("state: shortlisted"))

    def test_byline_forms_and_attribution(self):
        for authors, count, text in ((["A"], 1, "A"), (["A", "B"], 2, "A and B"),
                                     (["A", "B", "C"], 3, "A, B and C"),
                                     (["A", "B", "C"], 6, "A, B, C and 3 others")):
            self.assertEqual(byline(authors, count), text)
        self.assertIn("Dee Four", cand()["authors"])
        self.assertIn("Ada Example, Ben Sample, Cy Test and 1 others", attribution(cand(), "arXiv", 2024))

    def test_ron_strings_are_escaped(self):
        self.assertEqual(ron_str('say "hi"\\\n'), '"say \\"hi\\"\\\\\\n"')

    def test_notes_start_with_state_drafted(self):
        self.assertTrue(notes(cand(), json.loads(ANSWER), config(), DAY).startswith("state: drafted\n"))
