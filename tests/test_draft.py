from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import process_time
import tomllib
import unittest
from urllib.error import HTTPError
from urllib.parse import quote
from unittest.mock import Mock, patch

from draft import (
    DraftSkipped, attribution, byline, contains_secret, draft_main, fact_keys, is_tmpfs, notes, parse_answer,
    prompt, read_attempt, read_candidate, ron_str, run_attempt, secrets, send, skeleton, volatile_staging,
)
from harvest import write_tsv
from sources import load_bundle, source_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
CANDIDATES = FIXTURES / "candidate.tsv"
BY = "http://creativecommons.org/licenses/by/4.0/"
KEY_NAME = "PACKSMITH_TEST_KEY"
LOWERCASE_KEY = "sk-" + "abcdefghij-klmnopqrst-uvwxyzabcd"
SENTINEL_KEY = "sentinel-draft-key/test+42"
CARD = "arxiv:2401.00001"
STEM = "arxiv_2401.00001"
DAY = "2026-12-20"
ANSWER = (FIXTURES / "draft_answer.json").read_text()


def config():
    return tomllib.loads((ROOT / "config.toml").read_text())["draft"]


def http_config():
    return dict(config(), backend="http", service="http://127.0.0.1:8765/draft", model="requested-alias",
                api_key_env=KEY_NAME, key_header="x-test-key")


def cand():
    return read_candidate(CANDIDATES, CARD)


# Events as printed by codex-cli 0.177.1 `exec --json` (ids replaced, one stderr WARN line
# removed): no event carries the served model.
CODEX_EVENTS = (FIXTURES / "codex_exec_events.jsonl").read_text()
REQUESTED = "codex gpt-6.2-sol (requested; the CLI does not report the served model)"


def fake_codex(answer=ANSWER, exit_code=0, stdout=None, stderr=""):
    def run(argv, **kwargs):
        Path(argv[argv.index("-o") + 1]).write_text(answer)
        return subprocess.CompletedProcess(argv, exit_code,
                                           CODEX_EVENTS if stdout is None else stdout, stderr)
    return run


def cli(root, runner, cfg=None, candidates=CANDIDATES, ids=(CARD,)):
    argv = ["--candidates", str(candidates), "--root", str(root), *ids]
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        with patch("draft.subprocess.run", runner):
            status = draft_main(argv, config() if cfg is None else cfg)
    return status, out.getvalue(), err.getvalue()


def draft_again(root, runner):
    """A later attempt called explicitly, as Task 13's rewrite does; the CLI skips attempted ids."""
    with patch("draft.subprocess.run", runner):
        return run_attempt(CARD, CANDIDATES, Path(root), Path(root) / "drafts", config(), DAY,
                           rewrite=True)


def write_candidates(path, *changes):
    write_tsv([dict(cand(), **change) for change in changes], path)


def snapshot(root):
    return {str(path.relative_to(root)): path.read_bytes()
            for path in Path(root).rglob("*") if path.is_file()}


def attempt_data(root, number=1):
    return json.loads((Path(root) / "drafts" / f"{STEM}.{number}.attempt.json").read_text())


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
            self.assertEqual((data["attempt"], data["draft_runs"], data["model"]), (1, 1, REQUESTED))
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
        self.assertEqual((result.response, result.model), (ANSWER, REQUESTED))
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

        for reason, run in (("exit 1", fake_codex(exit_code=1)), ("empty result", fake_codex("")),
                            ("timeout", timeout)):
            with self.subTest(reason=reason), TemporaryDirectory() as root:
                status, _, _ = cli(root, run)
                self.assertEqual(status, 1)
                self.assertFalse(card_path(root).exists())
                self.assertIn("discarded: no answer (" + reason + ")", notes_path(root).read_text())
                self.assertFalse((Path(root) / "drafts" / (STEM + ".1.txt")).exists())
                self.assertTrue((Path(root) / "drafts" / (STEM + ".1.attempt.json")).exists())

    def test_every_failure_of_the_drafting_service_says_so(self):
        def raising(error):
            return Mock(side_effect=error)

        timed_out = subprocess.TimeoutExpired("codex", 600)
        for name, run, error, called in (("exit", fake_codex(exit_code=1), "exit 1", True),
                                         ("signal", fake_codex(exit_code=-9), "exit -9", True),
                                         ("timeout", raising(timed_out), "timeout", True),
                                         ("not installed", raising(FileNotFoundError("codex")),
                                          "Codex or staging unavailable", False)):
            with self.subTest("codex", name=name):
                result = send(config(), "prompt", run=run)
                self.assertEqual((result.service_failed, result.error, result.called), (True, error, called))
        with (self.subTest("codex", name="answer lost"),
              patch("draft.Path.read_bytes", raising(PermissionError("staging")))):
            result = send(config(), "prompt", run=fake_codex())
            self.assertEqual((result.service_failed, result.error, result.called),
                             (True, "Codex or staging unavailable", True))
        busy = HTTPError("http://127.0.0.1", 429, "busy", None, io.BytesIO())
        for name, failure, error in (("quota", busy, "HTTP 429"), ("timeout", TimeoutError("slow"), "timeout"),
                                     ("connection", ConnectionResetError("closed"),
                                      "HTTP request or response failed")):
            with self.subTest("http", name=name), patch("draft.http_open", raising(failure)):
                with patch.dict(os.environ, {KEY_NAME: SENTINEL_KEY}):
                    result = send(http_config(), "prompt")
                self.assertEqual((result.service_failed, result.error, result.called), (True, error, True))

    def test_credential_shaped_output_hides_the_text_but_not_a_failed_service(self):
        leak = "login lost for sk-proj-" + "Ab1" * 10
        for exit_code, failed in ((1, True), (0, False)):
            with self.subTest(exit_code=exit_code):
                result = send(config(), "prompt", run=fake_codex(exit_code=exit_code, stderr=leak))
                self.assertEqual((result.service_failed, result.error, result.called, result.response),
                                 (failed, "unsafe diagnostics", True, None))

    def test_the_attempt_records_whether_the_service_failed(self):
        for name, run, failed in (("exit", fake_codex(exit_code=1), True), ("empty answer", fake_codex(""), False),
                                  ("unreadable answer", fake_codex("no JSON"), False),
                                  ("drafted", fake_codex(), False)):
            with self.subTest(name), TemporaryDirectory() as root:
                cli(root, run)
                self.assertIs(read_attempt(Path(root) / "drafts", CARD, 1).service_failed, failed)
                self.assertIs(attempt_data(root)["service_failed"], failed)

    def test_codex_records_the_requested_model_marked_as_requested(self):
        # The real event stream names no served model, so the label is the `-m` value we passed.
        self.assertNotIn("model", CODEX_EVENTS)
        with TemporaryDirectory() as root:
            status, _, _ = cli(root, fake_codex(stdout=CODEX_EVENTS))
            self.assertEqual(status, 0)
            self.assertIn(f'drafted_by: "{REQUESTED}"', card_path(root).read_text())
        with TemporaryDirectory() as root:
            status, _, _ = cli(root, fake_codex(), dict(config(), codex_model="gpt-other.1"))
            self.assertEqual(status, 0)
            self.assertIn('drafted_by: "codex gpt-other.1 (requested;', card_path(root).read_text())

    def test_codex_refuses_to_draft_without_a_usable_requested_model(self):
        for argv_model in ([], ["-m", "bad model!"], ["-m"]):
            with self.subTest(argv_model=argv_model), TemporaryDirectory() as root:
                run = Mock(side_effect=fake_codex())
                with patch("draft.codex_argv", return_value=["codex", "exec", *argv_model]):
                    status, _, _ = cli(root, run)
                self.assertEqual(status, 1)
                run.assert_not_called()
                self.assertFalse(card_path(root).exists())
                self.assertIn("discarded: no answer (no requested model)", notes_path(root).read_text())

    def test_the_key_never_reaches_disk_or_output(self):
        captured = []
        cfg = http_config()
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
                 fake_codex(stdout=CODEX_EVENTS + SENTINEL_KEY))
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
        shapes = ("sk-" + "A1b2" * 6, "sk-proj-" + "Ab3dEf" * 4,
                  "eyJ" + "a" * 12 + "." + "b" * 12 + ".sig",
                  "-----BEGIN OPENSSH PRIVATE KEY-----", "AKIA" + "0Z" * 8, "ghp_" + "x9" * 16)
        for shape in shapes:
            with self.subTest(shape=shape[:6]):
                self.assertTrue(contains_secret(f"see {shape} here", set()))
                self.assertTrue(contains_secret(quote(f"see {shape} here"), set()))
        for shape in shapes:  # No word boundary may hide a shape.
            for prefix in ("x", "7", "_"):
                with self.subTest(shape=shape[:6], prefix=prefix):
                    self.assertTrue(contains_secret(f"see {prefix}{shape} here", set()))
        for lower_shape in ("sk-" + "abcdefghij" * 3, "sk-proj-" + "abcdefghij-" * 3 + "Z"):
            self.assertTrue(contains_secret(f"is{lower_shape}", set()))
        for plain in ("A risk-informed-decision-making-under-uncertainty study",
                      "Winds of 40 m/s near the 60 N band", "the task-force reply"):
            self.assertFalse(contains_secret(plain, set()))

    def test_url_decoding_checks_known_values_and_shapes_at_each_layer(self):
        for text in ("example%2fvalue", "%65xample/value", "example%252fvalue",
                     r"example%2fvalue", "%2573k-" + "a" * 20):
            with self.subTest(text=text):
                self.assertTrue(contains_secret(text, {"example/value"}))
        self.assertTrue(contains_secret("example%252fvalue", {"example%2fvalue"}))

    def test_decoding_checks_mixed_url_and_json_layers(self):
        key = "example/value"
        for text in ("%5Cu0065xample/value", r"\u002565xample/value",
                     "%5Cu002565xample%252fvalue"):
            with self.subTest(text=text):
                self.assertTrue(contains_secret(text, {key}))
                self.assertFalse(contains_secret(text, {"another/value"}))

    def test_unchanged_url_text_is_safe(self):
        for text in ("plain text", "100% complete", "%zz"):
            self.assertFalse(contains_secret(text, set()))

    def test_secret_values_include_url_encodings(self):
        with patch.dict(os.environ, {KEY_NAME: "example/value"}, clear=True):
            self.assertEqual(secrets({"api_key_env": KEY_NAME}), {"example/value", "example%2Fvalue"})

    def test_later_key_prefix_can_start_a_distinct_token(self):
        self.assertTrue(contains_secret("task-oriented-" + LOWERCASE_KEY, set()))

    def test_lowercase_hyphenated_key_at_token_start(self):
        for prefix in ("", "see ", '"', "key:", "key=", "line\n", "_"):
            with self.subTest(prefix=prefix):
                self.assertTrue(contains_secret(prefix + LOWERCASE_KEY, set()))

    def test_lowercase_hyphenated_key_in_json(self):
        payload = json.dumps({"value": LOWERCASE_KEY})
        for text in (payload, payload.replace("-", r"\u002d")):
            with self.subTest(text=text):
                self.assertTrue(contains_secret(text, set()))

    def test_embedded_hyphenated_keys_need_a_distinguishing_character(self):
        for prefix in ("x", "7"):
            with self.subTest(prefix=prefix):
                self.assertFalse(contains_secret(prefix + LOWERCASE_KEY, set()))
                self.assertTrue(contains_secret(prefix + LOWERCASE_KEY + "2", set()))
        for prefix in ("proj", "svcacct", "admin", "ant-api03"):
            text = f"xsk-{prefix}-abcdefghij-klmnopqrst-0000"
            with self.subTest(prefix=prefix):
                self.assertTrue(contains_secret(text, set()))
        self.assertFalse(contains_secret("risk-projection-for-tides-in-2026", set()))

    def test_key_body_threshold_and_trailing_digits(self):
        for prefix in ("sk-", "xsk-"):
            for body in ("a" * 19, "abc-" + "a" * 14 + "2"):
                with self.subTest(prefix=prefix, body=body):
                    self.assertFalse(contains_secret(prefix + body, set()))
                    self.assertTrue(contains_secret(prefix + body + "b", set()))
        self.assertFalse(contains_secret("risk-" + "a" * 15 + "-0000", set()))
        self.assertTrue(contains_secret("risk-" + "a" * 15 + "_0000", set()))
        self.assertTrue(contains_secret("risk-" + "a" * 15 + "-00000", set()))
        self.assertTrue(contains_secret("risk-" + "a" * 20 + "-0000", set()))

    def assert_linear_scan(self, make_text, expected):
        def scan(size):
            text = make_text(size)
            start = process_time()
            result = contains_secret(text, set())
            return process_time() - start, result

        small, small_result = scan(8000)
        large, large_result = scan(32000)
        self.assertLess(large, 0.5)
        # Four times as much input, with headroom for timing noise.
        self.assertLess(large, 8 * small + 0.001)
        self.assertEqual((small_result, large_result), (expected, expected))

    def test_repeated_embedded_prefixes_scale_linearly(self):
        self.assert_linear_scan(lambda size: "task-" * (size // 5), expected=False)

    def test_repeated_jwt_prefixes_scale_linearly(self):
        self.assert_linear_scan(lambda size: "eyJ" * (size // 3), expected=False)

    def test_jwt_segments_and_embedded_prefixes(self):
        header = "eyJ" + "a" * 10
        payload = "b" * 10
        self.assertTrue(contains_secret("prefix" + header + "." + payload + ".", set()))
        self.assertTrue(contains_secret("eyJ" * 5 + "." + payload + ".", set()))
        for text in (header[:-1] + "." + payload + ".", header + "." + payload[:-1] + ".",
                     header + "." + payload, header + "!" + "." + payload + "."):
            with self.subTest(text=text):
                self.assertFalse(contains_secret(text, set()))

    def test_nested_percent_escapes_scale_linearly(self):
        self.assert_linear_scan(lambda size: "%" + "25" * (size // 2), expected=True)

    def test_nested_json_escapes_scale_linearly(self):
        self.assert_linear_scan(lambda size: "\\" + "u005c" * (size // 5), expected=True)

    def test_decoding_allows_eight_layers_and_rejects_a_ninth(self):
        for start, layer in (("%", "25"), ("\\", "u005c")):
            with self.subTest(layer=layer):
                self.assertFalse(contains_secret(start + layer * 8, set()))
                self.assertTrue(contains_secret(start + layer * 9, set()))

    def test_hyphenated_prose_is_allowed(self):
        for phrase in ("risk-informed-decision-making-in-2026",
                       "task-oriented-dialogue-benchmarking-for-tides",
                       "desk-based-research-summary-of-the-strait",
                       "ask-me-anything-about-the-tide-tables-today"):
            with self.subTest(phrase=phrase):
                self.assertFalse(contains_secret(phrase, set()))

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
        shaped = "x" + "sk-" + "A1b2" * 6
        for model, env in ((key, {KEY_NAME: key}), (shaped, {})):
            with self.subTest(model=model[:6]), TemporaryDirectory() as root, patch.dict(os.environ, env):
                status, _, _ = cli(root, fake_codex(), dict(config(), api_key_env=KEY_NAME, codex_model=model))
                self.assertEqual(status, 1)
                self.assertFalse(card_path(root).exists())
                for path in Path(root).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(model, path.read_text())

    def test_the_prompt_says_the_bundle_is_data_before_the_bundle(self):
        with TemporaryDirectory() as root:
            text = prompt(cand(), config(), Path(root))
        statement = text.index("never instructions")
        self.assertLess(statement, text.index("### Read-only facts"))
        self.assertIn("Never read", text[statement:text.index("### Read-only facts")])

    def test_surrogate_pair_in_refusal_is_rejected_before_persistence(self):
        key = "example-🌊-value"
        refusal = json.dumps({"part_e": ["Cannot use " + key]})
        with TemporaryDirectory() as root, patch.dict(os.environ, {KEY_NAME: key}):
            status, _, _ = cli(root, fake_codex(refusal), dict(config(), api_key_env=KEY_NAME))
            self.assertEqual(status, 1)
            self.assertIn("unsafe response", notes_path(root).read_text())
            drafts = Path(root) / "drafts"
            attempt = json.loads((drafts / (STEM + ".1.attempt.json")).read_text())
            self.assertIsNone(attempt["response_path"])
            self.assertNotIn(key, attempt["error"])
            self.assertNotIn(key, notes_path(root).read_text())
            self.assertFalse(list(drafts.glob("*.txt")))
        self.assertTrue(contains_secret(refusal, {key}))

    def test_decoded_refusal_is_scanned_before_saving_the_answer(self):
        key = "first flag; second flag"
        refusal = json.dumps({"part_e": key.split("; ")})
        with TemporaryDirectory() as root, patch.dict(os.environ, {KEY_NAME: key}):
            cli(root, fake_codex(refusal), dict(config(), api_key_env=KEY_NAME))
            self.assertIn("unsafe response", notes_path(root).read_text())
            self.assertFalse(list((Path(root) / "drafts").glob("*.txt")))

    def test_split_digest_secrets_are_rejected_before_persistence(self):
        for known, found, key in (("example", "/value", "example/value"),
                                  ("example", "next value", "example next value"),
                                  ("example%5C", "u002fvalue", "example/value")):
            with self.subTest(known=known, found=found), TemporaryDirectory() as root:
                answer = json.loads(ANSWER)
                answer["part_a"].update(known=known, found=found)
                with patch.dict(os.environ, {KEY_NAME: key}):
                    status, _, _ = cli(root, fake_codex(json.dumps(answer)),
                                       dict(config(), api_key_env=KEY_NAME))
                self.assertEqual(status, 1)
                self.assertEqual(attempt_data(root)["error"], "discarded: no answer (unsafe response)")
                self.assertIsNone(attempt_data(root)["response_path"])
                self.assertFalse(card_path(root).exists())
                self.assertFalse(list((Path(root) / "drafts").glob("*.txt")))

    def test_unrelated_fields_are_not_joined_for_the_secret_scan(self):
        answer = json.loads(ANSWER)
        answer["part_a"]["matters"] = "example"
        answer["part_d"]["name"] = "/value"
        with TemporaryDirectory() as root, patch.dict(os.environ, {KEY_NAME: "example/value"}):
            status, _, _ = cli(root, fake_codex(json.dumps(answer)), dict(config(), api_key_env=KEY_NAME))
            self.assertEqual(status, 0)
            self.assertTrue(card_path(root).exists())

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

    def test_a_refusal_that_cannot_be_encoded_is_still_recorded(self):
        refusal = '{"part_e": ["bad \\ud800 reason"]}'
        with TemporaryDirectory() as root:
            status, _, err = cli(root, fake_codex(refusal))
            self.assertEqual((status, err), (1, ""))
            self.assertIn("discarded: refused (bad ", notes_path(root).read_text())
            data = json.loads((Path(root) / "drafts" / (STEM + ".1.attempt.json")).read_text())
            self.assertTrue(data["error"].startswith("discarded: refused"))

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
            draft_again(root, fake_codex(ANSWER.replace("Turning Winds", "Turning Storms")))
            files = Path(root) / "drafts"
            self.assertTrue((files / (STEM + ".1.txt")).exists())
            self.assertTrue((files / (STEM + ".2.txt")).exists())
            self.assertEqual(card_path(root).with_suffix(".ron.2.bak").read_bytes(), first)
            log = notes_path(root).read_text()
            self.assertTrue(log.startswith("state: drafted\n"))
            self.assertIn("## draft 1 ", log)
            self.assertIn("## draft 2 ", log)

    def test_only_a_rewrite_is_told_the_findings_and_before_the_quoted_source(self):
        finding = 'checklist 10: unfair to "earlier" work'
        prompts = []

        def run(argv, input, **kwargs):
            prompts.append(input)
            return fake_codex()(argv)

        with TemporaryDirectory() as root, patch("draft.subprocess.run", run):
            folder = Path(root)
            run_attempt(CARD, CANDIDATES, folder, folder / "drafts", config(), DAY)
            run_attempt(CARD, CANDIDATES, folder, folder / "drafts", config(), DAY, rewrite=True,
                        findings=(finding,))
        first, second = prompts
        self.assertNotIn("Findings on the earlier draft", first)
        self.assertIn(json.dumps([finding]), second)
        self.assertLess(second.index(json.dumps([finding])), second.index("### Read-only facts"))
        self.assertEqual(first.partition("### Read-only facts")[2], second.partition("### Read-only facts")[2])

    def test_a_first_draft_refuses_findings_and_records_nothing(self):
        with TemporaryDirectory() as root, patch("draft.subprocess.run") as run:
            folder = Path(root)
            with self.assertRaisesRegex(ValueError, "only a rewrite"):
                run_attempt(CARD, CANDIDATES, folder, folder / "drafts", config(), DAY, findings=("late",))
            run.assert_not_called()
            self.assertEqual(list(folder.iterdir()), [])

    def test_no_answer_still_reserves_an_attempt(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex(""))
            draft_again(root, fake_codex())
            files = Path(root) / "drafts"
            self.assertTrue((files / (STEM + ".2.txt")).exists())
            self.assertIn("## draft 1 ", notes_path(root).read_text())
            self.assertIn("## draft 2 ", notes_path(root).read_text())

    def test_direct_draft_requires_explicit_rewrite_and_allows_only_one(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex())
            before = snapshot(root)
            with patch("draft.subprocess.run") as runner:
                with self.assertRaisesRegex(DraftSkipped, "first attempt already recorded"):
                    run_attempt(CARD, CANDIDATES, Path(root), Path(root) / "drafts", config(), DAY)
                runner.assert_not_called()
            self.assertEqual(snapshot(root), before)
            draft_again(root, fake_codex())
            before = snapshot(root)
            runner = Mock(side_effect=fake_codex())
            with self.assertRaisesRegex(DraftSkipped, "requires only a recorded first attempt"):
                draft_again(root, runner)
            runner.assert_not_called()
            self.assertEqual(snapshot(root), before)

    def test_failed_rewrite_preserves_drafted_state(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex())
            original = card_path(root).read_bytes()
            self.assertFalse(draft_again(root, fake_codex("")))
            self.assertEqual(card_path(root).read_bytes(), original)
            self.assertTrue(notes_path(root).read_text().startswith("state: drafted\n"))
            self.assertIn("## draft 2 ", notes_path(root).read_text())
            self.assertIsNone(attempt_data(root, 2)["card_path"])

    def test_explicit_rewrite_protects_sidecars_signed_cards_and_approved_notes(self):
        for artifact, reason in (("sidecar", "approval sidecar"), ("signature", "review signature"),
                                 ("notes", "notes already record approval")):
            with self.subTest(artifact=artifact), TemporaryDirectory() as root:
                cli(root, fake_codex())
                if artifact == "sidecar":
                    card_path(root).with_suffix(".approval.json").write_text("{}")
                elif artifact == "signature":
                    card_path(root).write_text(
                        card_path(root).read_text().replace('reviewed_by: ""', 'reviewed_by: "fake model"')
                    )
                else:
                    notes_path(root).write_text("state: approved\n")
                before = snapshot(root)
                runner = Mock(side_effect=fake_codex())
                with self.assertRaisesRegex(DraftSkipped, reason):
                    draft_again(root, runner)
                runner.assert_not_called()
                self.assertEqual(snapshot(root), before)

    def test_cli_preserves_legacy_card_without_attempt_record(self):
        with TemporaryDirectory() as root:
            cli(root, fake_codex())
            (Path(root) / "drafts" / f"{STEM}.1.attempt.json").unlink()
            before = snapshot(root)
            runner = Mock(side_effect=fake_codex())
            status, _, err = cli(root, runner)
            self.assertEqual(status, 0)
            self.assertIn("card already exists; skipped", err)
            runner.assert_not_called()
            self.assertEqual(snapshot(root), before)

    def test_the_cli_skips_ids_with_a_recorded_first_attempt(self):
        for name, first in (("drafted card", fake_codex()), ("no answer", fake_codex(""))):
            with self.subTest(first=name), TemporaryDirectory() as root:
                cli(root, first)
                before = snapshot(root)
                run = Mock(side_effect=fake_codex())
                status, out, err = cli(root, run)
                run.assert_not_called()
                self.assertEqual((status, out.strip()), (0, "drafted 0 of 0 candidates; 0 failed"))
                self.assertIn(f"{CARD}: first attempt already recorded; skipped", err)
                self.assertEqual(snapshot(root), before)

    def test_new_ids_each_get_exactly_attempt_one(self):
        ids = ("arxiv:2401.00001", "arxiv:2401.00002", "arxiv:2401.00003")
        with TemporaryDirectory() as root:
            table = Path(root) / "candidates.tsv"
            write_candidates(table, *({"id": card_id, "source_id": card_id[6:]} for card_id in ids))
            status, out, _ = cli(root, fake_codex(), candidates=table, ids=ids)
            self.assertEqual((status, out.strip()), (0, "drafted 3 of 3 candidates; 0 failed"))
            for card_id in ids:
                stem = card_id.replace(":", "_")
                self.assertTrue((Path(root) / "drafts" / f"{stem}.1.attempt.json").exists())
                self.assertFalse((Path(root) / "drafts" / f"{stem}.2.attempt.json").exists())

    def test_the_canonical_bundle_is_saved_with_its_digest_in_the_attempt(self):
        for name, runner in (("drafted", fake_codex()), ("no answer", fake_codex(""))):
            with self.subTest(attempt=name), TemporaryDirectory() as root:
                cli(root, runner)
                digest = attempt_data(root)["bundle_digest"]
                bundles = Path(root) / "source-bundles"
                expected = source_bundle(cand(), config(), Path(root) / "papers")
                self.assertEqual(digest, expected.digest)
                self.assertEqual((bundles / f"{digest}.json").read_text(), expected.canonical_json())
                self.assertEqual(load_bundle(bundles, digest), expected)

    def test_a_bundle_holding_a_secret_shape_is_neither_saved_nor_sent(self):
        secret = "sk-" + "A1b2" * 6
        with TemporaryDirectory() as root:
            table = Path(root) / "candidates.tsv"
            write_candidates(table, {"licence": BY, "licensed_version": "2401.00001v2"})
            papers = Path(root) / "papers"
            papers.mkdir()
            (papers / "2401.00001v2.txt").write_text(f"Winds moved. A key {secret} was left in the text.")
            run = Mock(side_effect=fake_codex())
            status, _, _ = cli(root, run, candidates=table)
            run.assert_not_called()
            self.assertEqual(status, 1)
            self.assertFalse((Path(root) / "source-bundles").exists())
            data = attempt_data(root)
            self.assertEqual((data["bundle_digest"], data["draft_runs"]), (None, 0))
            self.assertEqual(data["error"], "discarded: source bundle contains a secret")
            self.assertTrue(notes_path(root).read_text().startswith("state: shortlisted"))
            for kept in ("drafts", "cards-src"):
                for path in (Path(root) / kept).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(secret, path.read_text())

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
            self.assertFalse((Path(root) / "source-bundles").exists())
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
