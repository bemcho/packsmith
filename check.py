"""Independent capped model check of one unsigned card, and the digests that bind its approval.

An imported helper: `check_card` returns a `CheckResult` and prints nothing; the calling script
(curate.py, Task 13) reports. The check runs through `claude-api-run`, which holds the API key
and passes it only to its Claude child; the workshop never reads that key, never puts text in
argv and keeps every raw reply inside one private tmpfs staging root that is removed at exit.
"""

from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess

from attempts import card_stem
from budget import Budget, Exhausted
from draft import (
    MODEL_ID, contains_secret, decode_answer, is_positive_seconds, secrets, unsafe_response,
    volatile_staging,
)
from retraction import is_date
from shortlist import HEALTH_EXCLUSIONS, NEVER_LIST
from sources import lookup_date


PROMPT_PATH = Path(__file__).resolve().parent / "prompts/check_v1.md"
BACKEND = "claude-api-run"
DEFAULT_TIMEOUT_S = 900
PROBE_TIMEOUT_S = 30
MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_FINDING_ROWS = 200
MAX_REPORTED_PROBLEMS = 5
# A sanity ceiling on `cap`: far above one check's real cost, so it
# catches a slipped decimal point (a cap of 5000), not a budget. The wrapper's monthly ledger
# remains the budget.
MAX_CAP_USD = Decimal(1000)
# The longest `reason` or `source_location` kept, in characters. check_v1.md asks for "one short
# sentence" and a place name; no plan contract fixes a number, so this is the workshop's own bound,
# about five times the longest fixture reason. A longer text is refused, never cut; raise it here if
# real checks are refused for length.
MAX_FINDING_TEXT_CHARS = 500

# Task 7 contract: the findings an independent check owes, and the full 1-25 checklist.
INDEPENDENT_FINDINGS = (1, 2, 3, 4, 7, 8, 9, 10, 11, 12, 13, 17, 18, 19, 20, 21, 22, 23)
FINAL_FINDINGS = tuple(range(1, 26))
PRIMER_INDEPENDENT_NOT_APPLICABLE = frozenset({19, 20, 23})
PRIMER_FINAL_NOT_APPLICABLE = frozenset({15, 19, 20, 23})
SENTENCE_FIELDS = ("known", "found", "matters")
SENTENCE_STATUSES = ("supported", "partly", "not found")
FINDING_STATUSES = ("pass", "fail", "not-applicable")
SENTENCE_ROW_KEYS = ("field", "sentence_index", "source_location", "status", "reason",
                     "limit_preserved")
CHECKLIST_ROW_KEYS = ("number", "status", "reason")
SENTENCE_TEXT_KEYS = ("source_location", "reason")  # the model's free text in a sentence row
CHECKLIST_TEXT_KEYS = ("reason",)
VERDICT_KEYS = frozenset({"sentence_findings", "checklist_findings"})

# The flags that switch off every tool (MCP included) and session files. The same tuple is the
# passthrough after `--` and the list the installed CLI must show in `claude --help`.
CLAUDE_HARDENING_ARGS = ("--tools", "", "--strict-mcp-config", "--mcp-config",
                         '{"mcpServers":{}}', "--no-session-persistence")
HARDENING_FLAGS = tuple(arg for arg in CLAUDE_HARDENING_ARGS if arg.startswith("--"))
PERMISSION_MODE = "plan"
PASSED_VARIABLES = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
                    "CLAUDE_API_KEY_FILE", "CLAUDE_API_LEDGER", "CLAUDE_API_MONTHLY_USD")
SUCCESS_SUBTYPE = "success"
BUDGET_SUBTYPE = "error_max_budget_usd"
UNREADABLE_SUBTYPE = "unreadable"  # the wrapper then reports its reserved cap, not a charge
CLAUDE_CONFIG_NAME = "claude-config"  # Claude's own state directory, inside the staging root

# Safe, fixed reasons: nothing the model or a tool printed is copied into an error.
NO_CAP = f"[check] cap must be a positive finite USD amount of at most {MAX_CAP_USD}"
UNSUPPORTED_CLAUDE = "the installed Claude CLI cannot disable tools and session persistence"
UNAVAILABLE = "check tool or private staging unavailable"
MALFORMED_ROW = "a finding row has missing, extra or mistyped keys"
TEXT_TOO_LONG = f"a finding reason or source location is longer than {MAX_FINDING_TEXT_CHARS} characters"
NOT_SUCCESS = "check run did not report success"
BUDGET_EXHAUSTED = "Packsmith budget exhausted, ask the owner before continuing"
BUDGET_UNAVAILABLE = "Packsmith budget unavailable"
CHECK_TIMED_OUT = ("the independent check timed out and any Packsmith budget keeps its full cap held; "
                   "raise [check].timeout_s before running again")
NO_WRAPPER_REPORT = "the check wrapper failed without a report; see its key file and monthly budget"
PROMPT_UNREADABLE = "check prompt unreadable"
BRIEF_SECRET = "brief contains a secret"
REQUEST_SECRET = "request contains a secret"
# The workshop, not the card, is at fault: such a result says nothing about the card.
WORKSHOP_FAULTS = frozenset({NO_CAP, UNSUPPORTED_CLAUDE, UNAVAILABLE, BUDGET_EXHAUSTED,
                             BUDGET_UNAVAILABLE, NO_WRAPPER_REPORT, CHECK_TIMED_OUT})
# A result that counts against the card although no check was launched, so nothing was charged.
NEVER_LAUNCHED = frozenset({PROMPT_UNREADABLE, BRIEF_SECRET, REQUEST_SECRET})

LOG = logging.getLogger(__name__)

SIGNATURE_KEYS = ("reviewed_by", "reviewed_on")
# <indent>reviewed_by: "<printable ASCII without quote or backslash>",<LF>
SIGNATURE_LINES = {key: re.compile(rb'%s: "([ !#-\[\]-~]*)",\n' % key.encode("ascii"))
                   for key in SIGNATURE_KEYS}
CARD_ID_LINE = re.compile(r'^[ \t]*id: "([^"\\\n]*)",$', re.M)
REV_LINE = re.compile(r"^[ \t]*rev: ([0-9]+),$", re.M)
PRIMER_LINE = re.compile(r'^[ \t]*primer_of: (None|Some\("[^"\\\n]*"\)),$', re.M)
RETRACTION_LINE = re.compile(r'^[ \t]*retraction_checked_on: "([^"\\\n]*)",?$', re.M)
CARD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._/-]{0,127}")


class CheckRequestError(ValueError):
    """The card or attempt cannot be checked at all; the message is the safe reason."""


class CheckFailed(Exception):
    """The check cannot pass. `reason` is safe to persist; `receipt` is what the run proved."""

    def __init__(self, reason, receipt=None):
        super().__init__(reason)
        self.reason = reason
        self.receipt = Receipt() if receipt is None else receipt


class VerdictInvalid(ValueError):
    """The model's answer is not the agreed verdict shape; the message is a fixed reason."""


class FindingsRefused(ValueError):
    """A final checklist is incomplete or holds a failing finding."""


class CheckResultMismatch(FindingsRefused):
    """A check result was made for another card (id, revision or digest); the message names which.

    A `FindingsRefused`, so one handler covers every reason a final checklist cannot be made.
    """


@dataclass(frozen=True)
class Receipt:
    """What the wrapper's report proves about the run; None means unknown or unusable."""
    model: str | None = None
    cost: Decimal | None = None


@dataclass(frozen=True)
class Verdict:
    sentence_findings: tuple[dict, ...] = ()
    checklist_findings: tuple[dict, ...] = ()


@dataclass(frozen=True)
class CheckResult:
    card_id: str
    rev: int
    attempt: int
    card_digest: str
    bundle_digest: str
    model: str | None
    date: str | None
    passed: bool
    sentence_findings: tuple[dict, ...]
    checklist_findings: tuple[dict, ...]
    cost_usd: Decimal | None
    error: str | None

    def to_dict(self):
        """The Task 7 CheckResult object, ready for `json.dumps`."""
        cost = None if self.cost_usd is None else format(self.cost_usd, "f")
        return {"card_id": self.card_id, "rev": self.rev, "attempt": self.attempt,
                "card_digest": self.card_digest, "bundle_digest": self.bundle_digest,
                "model": self.model, "date": self.date, "passed": self.passed,
                "sentence_findings": [dict(row) for row in self.sentence_findings],
                "checklist_findings": [dict(row) for row in self.checklist_findings],
                "cost_usd": cost, "error": self.error}


@dataclass(frozen=True)
class CardFacts:
    card_id: str
    rev: int
    primer: bool
    retraction_checked_on: str
    digest: str
    text: str


@dataclass(frozen=True)
class CheckSettings:
    tool_path: str
    claude_path: str
    model: str
    cap: Decimal
    timeout_s: float
    budget: Budget | None = None


@dataclass(frozen=True)
class Stage:
    cwd: Path
    brief: Path
    report_base: Path
    temporary: Path
    claude_config: Path

    @property
    def report_json(self):
        return Path(f"{self.report_base}.json")


@dataclass(frozen=True)
class Outcome:
    exit_status: int
    unsafe_diagnostics: bool
    report: dict | None


# --- Digests: the Rust byte rules of af_packsmith build.rs `card_digest` and `signed_card_digest`.

def sha256_label(data):
    return "sha256:" + sha256(data).hexdigest()


def split_lines(data):
    """Lines of `data` with their LF, like Rust `split_inclusive('\\n')`."""
    start = 0
    while start < len(data):
        end = data.find(b"\n", start)
        end = len(data) if end < 0 else end + 1
        yield data[start:end]
        start = end


def require_utf8_lf(data):
    data.decode("utf-8")
    if b"\r" in data:
        raise ValueError("card must use LF line endings")


def signature_value_span(line, key):
    """Where the value sits in `line` when it is this signature field; None for other lines."""
    code = line.lstrip(b" \t")
    name = key.encode("ascii")
    if not code.startswith(name):
        return None
    following = code[len(name):len(name) + 1]
    if following.isalnum() or following == b"_":
        return None  # a longer field name such as reviewed_by_note
    match = SIGNATURE_LINES[key].fullmatch(code)
    if match is None:
        raise ValueError(f"malformed {key} signature line")
    shift = len(line) - len(code)
    return shift + match.start(1), shift + match.end(1)


def signature_spans(data):
    """The byte span of each signature value, in file order; refuses a missing, repeated or bad line."""
    require_utf8_lf(data)
    spans, offset = {}, 0
    for line in split_lines(data):
        for key in SIGNATURE_KEYS:
            span = signature_value_span(line, key)
            if span is None:
                continue
            if key in spans:
                raise ValueError(f"duplicate {key} signature line")
            spans[key] = (offset + span[0], offset + span[1])
        offset += len(line)
    if len(spans) != len(SIGNATURE_KEYS):
        raise ValueError("card requires one reviewed_by and one reviewed_on signature line")
    return sorted(spans.values())


def card_digest(data):
    """SHA-256 of the card bytes with only the two signature values blanked."""
    pieces, position = [], 0
    for start, end in signature_spans(data):
        pieces.append(data[position:start])
        position = end
    pieces.append(data[position:])
    return sha256_label(b"".join(pieces))


def signed_card_digest(data):
    """SHA-256 of the card bytes exactly as signed."""
    return sha256_label(data)


# --- The card under check.

def single_line_value(pattern, text, what):
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise CheckRequestError(f"card needs exactly one {what} line")
    return matches[0]


def read_card(data):
    """The facts of an unsigned card's exact bytes that bind and shape its check."""
    try:
        digest = card_digest(data)
    except ValueError as error:
        raise CheckRequestError(str(error)) from error
    text = data.decode("utf-8")
    found = CARD_ID_LINE.search(text)
    if found is None or not CARD_ID.fullmatch(found[1]):
        raise CheckRequestError("card needs a usable id line")
    checked_on = single_line_value(RETRACTION_LINE, text, "retraction_checked_on")
    if not is_date(checked_on):
        raise CheckRequestError("card needs its clean retraction look-up date before the check")
    primer = single_line_value(PRIMER_LINE, text, "primer_of") != "None"
    return CardFacts(found[1], int(single_line_value(REV_LINE, text, "rev")), primer, checked_on,
                     digest, text)


def read_card_file(card_path):
    try:
        return read_card(Path(card_path).read_bytes())
    except OSError as error:
        raise CheckRequestError("card file unreadable") from error


def require_attempt(attempt):
    if type(attempt) is not int or attempt not in (1, 2):
        raise CheckRequestError("attempt must be 1 or 2")


# --- Settings: refuse before launch rather than guess.

def executable_reference(value, setting):
    if (not isinstance(value, str) or not value or value != value.strip() or "\0" in value
            or ("/" in value and not os.path.isabs(value))):
        raise CheckFailed(f"[check] {setting} must be a command name or an absolute path")
    return value


def model_identifier(value):
    if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
        raise CheckFailed("[check] model must be a plain model identifier")
    return value


def is_usable_cap(cap):
    """A finite amount in (0, MAX_CAP_USD] that the wrapper's own `float()` also reads as above zero.

    The last test refuses a tiny value such as 1e-400, which the wrapper would read as 0.0.
    """
    return cap.is_finite() and 0 < cap <= MAX_CAP_USD and float(cap) > 0


def positive_cap(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise CheckFailed(NO_CAP)
    try:
        cap = Decimal(str(value).strip())
    except InvalidOperation as error:
        raise CheckFailed(NO_CAP) from error
    if not is_usable_cap(cap):
        raise CheckFailed(NO_CAP)
    return cap


def positive_seconds(value):
    if not is_positive_seconds(value):
        raise CheckFailed("[check] timeout_s must be a positive number of seconds")
    return value


def check_settings(config):
    if config.get("backend", BACKEND) != BACKEND:
        raise CheckFailed("unknown check backend")
    budget = None
    if "budget_usd" in config or "ledger" in config:
        path = config.get("ledger")
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise CheckFailed("[check] budget needs an absolute ledger path")
        budget = Budget(Path(path), positive_cap(config.get("budget_usd")))
    return CheckSettings(
        tool_path=executable_reference(config.get("tool_path"), "tool_path"),
        claude_path=executable_reference(config.get("claude_path", "claude"), "claude_path"),
        model=model_identifier(config.get("model")),
        cap=positive_cap(config.get("cap")),
        timeout_s=positive_seconds(config.get("timeout_s", DEFAULT_TIMEOUT_S)),
        budget=budget)


# --- The staged, capped run.

def prompt_text():
    """The check prompt; the never list and health exclusions come from the shortlist's one copy."""
    return (PROMPT_PATH.read_text(encoding="utf-8").replace("{never_list}", NEVER_LIST)
            .replace("{health_exclusions}", HEALTH_EXCLUSIONS))


def compose_brief(card_text, bundle):
    return (prompt_text() + "\n### Card (exact file text)\n\n" + card_text
            + "\n### Source bundle (exact saved bundle)\n\n" + bundle.canonical_json() + "\n")


def checked_brief(card, bundle, sensitive):
    try:
        brief = compose_brief(card.text, bundle)
    except (OSError, UnicodeError) as error:
        raise CheckFailed(PROMPT_UNREADABLE) from error
    if contains_secret(brief, sensitive):
        raise CheckFailed(BRIEF_SECRET)
    return brief


def run_name(card, attempt):
    return f"check-{card_stem(card.card_id)}-{attempt}"


def write_private(path, text):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)


def stage_run(root, brief):
    """Empty cwd, brief, report, temp and Claude state folders as separate places under one root."""
    cwd, inputs, reports, temporary, claude_config = (
        root / name for name in ("run", "input", "report", "tmp", CLAUDE_CONFIG_NAME))
    for directory in (cwd, inputs, reports, temporary, claude_config):
        directory.mkdir(mode=0o700)
    brief_path = inputs / "brief.md"
    write_private(brief_path, brief)
    return Stage(cwd, brief_path, reports / "result", temporary, claude_config)


def child_env(settings, stage):
    """Only named runtime and wrapper-setting variables; no model API key reaches any child.

    Claude's state and transcripts go to a private directory in the volatile staging root, not
    under HOME: the owner's own settings, hooks and CLAUDE.md do not apply to the check either.
    """
    env = {name: os.environ[name] for name in PASSED_VARIABLES if name in os.environ}
    env["CLAUDE_BIN"] = settings.claude_path
    env["CLAUDE_CONFIG_DIR"] = str(stage.claude_config)
    env.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(stage.temporary)))
    return env


def lists_flag(help_text, flag):
    return re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", help_text) is not None


def require_hardened_claude(settings, stage, env, run):
    """Fail closed unless the CLI the wrapper will start lists every tool and session flag."""
    probe = [settings.claude_path, "--help"]
    try:
        completed = run(probe, cwd=stage.cwd, env=env, text=True, capture_output=True,
                        timeout=PROBE_TIMEOUT_S)
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired) as error:
        raise CheckFailed(UNSUPPORTED_CLAUDE) from error
    help_text = completed.stdout or ""
    if completed.returncode != 0 or not all(lists_flag(help_text, flag) for flag in HARDENING_FLAGS):
        raise CheckFailed(UNSUPPORTED_CLAUDE)


def wrapper_argv(settings, name, stage):
    return [settings.tool_path, "run", "--name", name, "--brief", str(stage.brief),
            "--cap", format(settings.cap, "f"), "--model", settings.model,
            "--cwd", str(stage.cwd), "--permission-mode", PERMISSION_MODE,
            "--report", str(stage.report_base), "--", *CLAUDE_HARDENING_ARGS]


def read_report(path):
    """The wrapper's JSON report, or None when it is missing, oversized, unreadable or no object."""
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > MAX_REPORT_BYTES:
            return None
        report = json.loads(path.read_bytes().decode("utf-8"), parse_float=Decimal)
    except (OSError, ValueError, RecursionError):
        return None
    return report if isinstance(report, dict) else None


def kill_process_group(leader):
    """SIGKILL the process group that `leader` (a Popen) heads, then reap the leader."""
    with suppress(ProcessLookupError):  # no process of the group is left to kill
        os.killpg(leader.pid, signal.SIGKILL)
    leader.wait()


def run_in_own_group(argv, *, timeout=None, capture_output=False, **options):
    """`subprocess.run` for a child that leads its own process group, killed whole on any early exit.

    The wrapper starts Claude as its own child. A plain timeout kill reaches only the wrapper, and
    the Claude process could outlive the staging root; killing the group removes both. A timeout,
    Ctrl-C or SIGTERM (which volatile_staging turns into SystemExit) kills the group, then the
    exception goes on. `capture_output`, `timeout` and Popen options such as `cwd`, `env` and `text`
    mean what they mean for `subprocess.run`.
    """
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if capture_output else {}
    with subprocess.Popen(argv, start_new_session=True, **pipes, **options) as leader:
        try:
            stdout, stderr = leader.communicate(timeout=timeout)
        except BaseException:  # TimeoutExpired, KeyboardInterrupt or SystemExit: always re-raised
            kill_process_group(leader)
            raise
        return subprocess.CompletedProcess(leader.args, leader.returncode, stdout, stderr)


def refused_to_start(completed):
    """True for the wrapper's own refusals, which come before it starts Claude.

    Its monthly limit exits 2 and its key file checks exit 1 with an `error:` line. Any other
    failure, such as a traceback or a signal, may have come after a paid run.
    """
    return completed.returncode == 2 or (completed.returncode == 1
                                         and completed.stderr.startswith("error: "))


def settle_hold(budget, reservation, cost):
    """Settle the hold at `cost`. A ledger failure keeps the full hold and the paid verdict."""
    try:
        budget.settle(reservation, cost)
    except (sqlite3.Error, ArithmeticError):
        LOG.warning("Packsmith budget: run %d was not settled; its full cap stays held", reservation)


def launch(settings, name, brief, sensitive, run):
    """Run the wrapper once under volatile staging; only the parsed report leaves the root.

    `run` is `subprocess.run`-compatible; `run_in_own_group` is the production one, so the group
    kill on a timeout happens inside the `with` block, before the staging root is removed.
    """
    try:
        with volatile_staging() as root:
            stage = stage_run(root, brief)
            env = child_env(settings, stage)
            require_hardened_claude(settings, stage, env, run)
            argv = wrapper_argv(settings, name, stage)
            if any(contains_secret(arg, sensitive) for arg in argv):
                raise CheckFailed(REQUEST_SECRET)
            if settings.budget:
                reservation, cap = settings.budget.reserve(settings.cap)
                argv = wrapper_argv(replace(settings, cap=cap), name, stage)
            completed = run(argv, cwd=stage.cwd, env=env, text=True, capture_output=True,
                            timeout=settings.timeout_s)
            unsafe = any(contains_secret(text, sensitive)
                         for text in (completed.stdout, completed.stderr))
            if completed.returncode != 0 and not os.path.lexists(stage.report_json):
                if settings.budget and refused_to_start(completed):
                    settle_hold(settings.budget, reservation, Decimal(0))
                raise CheckFailed(NO_WRAPPER_REPORT)
            report = read_report(stage.report_json)
            cost = None if report is None else reported_cost(report)
            if settings.budget and cost is not None:
                settle_hold(settings.budget, reservation, cost)
            return Outcome(completed.returncode, unsafe, report)
    except Exhausted as error:
        raise CheckFailed(BUDGET_EXHAUSTED) from error
    except (sqlite3.Error, ArithmeticError) as error:
        raise CheckFailed(BUDGET_UNAVAILABLE) from error
    except subprocess.TimeoutExpired as error:
        raise CheckFailed(CHECK_TIMED_OUT) from error
    except UnicodeError as error:
        raise CheckFailed("unreadable output") from error
    except (OSError, ValueError) as error:
        raise CheckFailed(UNAVAILABLE) from error


# --- Reading the report: only validated values leave the staging root.

def runtime_model(report, sensitive):
    """The one model the run actually used (from modelUsage), not the launcher's requested alias."""
    usage = report.get("modelUsage")
    if not isinstance(usage, dict) or len(usage) != 1:
        return None
    (model,) = usage
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model) or contains_secret(model, sensitive):
        return None
    return model


def reported_cost(report):
    """The actual charge, or None when absent, invalid or only the wrapper's reserved cap."""
    if report.get("subtype") == UNREADABLE_SUBTYPE:
        return None
    value = report.get("total_cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return None
    cost = Decimal(value)
    if not cost.is_finite() or cost < 0:
        return None
    return cost.copy_abs()  # a negative zero passes `< 0`; dropping the sign keeps "-0" out of sidecars


def receipt_of(outcome, sensitive):
    if outcome.report is None:
        return Receipt()
    return Receipt(runtime_model(outcome.report, sensitive), reported_cost(outcome.report))


def run_failure(outcome, receipt):
    """Why the run cannot count as a clean success, or None."""
    report = outcome.report
    if outcome.unsafe_diagnostics:
        return "unsafe diagnostics"
    if outcome.exit_status != 0:
        if report is not None and report.get("subtype") == BUDGET_SUBTYPE:
            return f"budget cap reached ({BUDGET_SUBTYPE})"
        return f"wrapper exit {outcome.exit_status}"
    if report is None:
        return "report missing or malformed"
    if report.get("is_error") is not False:
        return "check run reported an error"
    if report.get("subtype") != SUCCESS_SUBTYPE:
        return NOT_SUCCESS
    if receipt.model is None:
        return "runtime model missing or ambiguous"
    return None


def answer_text(outcome, receipt, sensitive):
    """The model's answer, once the run succeeded and the text is shown secret-free."""
    if (reason := run_failure(outcome, receipt)) is not None:
        raise CheckFailed(reason, receipt)
    text = outcome.report.get("result")
    if not isinstance(text, str) or not text.strip():
        raise CheckFailed("empty result", receipt)
    if unsafe_response(text, sensitive):
        raise CheckFailed("unsafe response", receipt)
    return text


# --- The verdict: structure first, then what makes it a pass.

def is_int(value):
    return type(value) is int


def require_keys(row, keys):
    if not isinstance(row, dict) or set(row) != set(keys):
        raise VerdictInvalid(MALFORMED_ROW)


def require_short_text(row, keys):
    """Free text the model wrote reaches public sidecars: refuse a long one, never cut it."""
    if any(len(row[key]) > MAX_FINDING_TEXT_CHARS for key in keys):
        raise VerdictInvalid(TEXT_TOO_LONG)


def sentence_row(row):
    require_keys(row, SENTENCE_ROW_KEYS)
    if (row["field"] not in SENTENCE_FIELDS or not is_int(row["sentence_index"])
            or not isinstance(row["source_location"], str)
            or row["status"] not in SENTENCE_STATUSES or not isinstance(row["reason"], str)
            or not isinstance(row["limit_preserved"], bool)):
        raise VerdictInvalid(MALFORMED_ROW)
    require_short_text(row, SENTENCE_TEXT_KEYS)
    return {key: row[key] for key in SENTENCE_ROW_KEYS}


def checklist_row(row):
    require_keys(row, CHECKLIST_ROW_KEYS)
    if (not is_int(row["number"]) or row["status"] not in FINDING_STATUSES
            or not isinstance(row["reason"], str)):
        raise VerdictInvalid(MALFORMED_ROW)
    require_short_text(row, CHECKLIST_TEXT_KEYS)
    return {key: row[key] for key in CHECKLIST_ROW_KEYS}


def rows_of(value, make_row):
    if not isinstance(value, list) or len(value) > MAX_FINDING_ROWS:
        raise VerdictInvalid("findings must be a list within the row limit")
    return tuple(make_row(row) for row in value)


def parse_verdict(text):
    try:
        answer = decode_answer(text)
    except (ValueError, RecursionError) as error:
        raise VerdictInvalid("verdict is not readable JSON") from error
    if not isinstance(answer, dict) or set(answer) != VERDICT_KEYS:
        raise VerdictInvalid("verdict must hold exactly sentence_findings and checklist_findings")
    return Verdict(rows_of(answer["sentence_findings"], sentence_row),
                   rows_of(answer["checklist_findings"], checklist_row))


def sentence_row_problems(row):
    where = f"{row['field']} sentence {row['sentence_index']}"
    problems = []
    if row["status"] == "not found":
        problems.append(f"{where} not found in the source")
    if not row["limit_preserved"]:
        problems.append(f"{where} does not preserve the claim limits")
    if not row["source_location"].strip():
        problems.append(f"{where} has no source location")
    if not row["reason"].strip():
        problems.append(f"{where} has no reason")
    return problems


def sentence_problems(rows):
    """Each field numbered 1..n once each (the exact count is the Rust build's `sentences`)."""
    problems = []
    for field in SENTENCE_FIELDS:
        indices = sorted(row["sentence_index"] for row in rows if row["field"] == field)
        if not indices or indices != list(range(1, len(indices) + 1)):
            problems.append(f"{field} sentences are not numbered 1..n once each")
    for row in rows:
        problems.extend(sentence_row_problems(row))
    return problems


def finding_problems(row, not_applicable):
    expected = "not-applicable" if row["number"] in not_applicable else "pass"
    problems = []
    if row["status"] != expected:
        problems.append(f"finding {row['number']} is {row['status']}, expected {expected}")
    if not row["reason"].strip():
        problems.append(f"finding {row['number']} has no reason")
    return problems


def findings_problems(rows, required, not_applicable):
    """What keeps these rows from being exactly one pass (or explicit N/A) for each required number."""
    counts = Counter(row["number"] for row in rows)
    problems = []
    for number in sorted(set(required) | set(counts)):
        if number not in required:
            problems.append(f"finding {number} is not part of this checklist")
        elif counts[number] == 0:
            problems.append(f"finding {number} is missing")
        elif counts[number] > 1:
            problems.append(f"finding {number} is repeated")
    for row in rows:
        if row["number"] in required:
            problems.extend(finding_problems(row, not_applicable))
    return problems


def verdict_problems(verdict, primer):
    not_applicable = PRIMER_INDEPENDENT_NOT_APPLICABLE if primer else frozenset()
    return (sentence_problems(verdict.sentence_findings)
            + findings_problems(verdict.checklist_findings, INDEPENDENT_FINDINGS, not_applicable))


def summary(problems):
    """None for a pass, else a bounded safe description (built only from numbers and fixed words)."""
    if not problems:
        return None
    shown = "; ".join(problems[:MAX_REPORTED_PROBLEMS])
    hidden = len(problems) - MAX_REPORTED_PROBLEMS
    return shown + (f"; and {hidden} more" if hidden > 0 else "")


def judged(outcome, sensitive):
    """The run's receipt and verdict; CheckFailed when the run or its answer is unusable."""
    receipt = receipt_of(outcome, sensitive)
    text = answer_text(outcome, receipt, sensitive)
    try:
        return receipt, parse_verdict(text)
    except VerdictInvalid as invalid:
        raise CheckFailed(str(invalid), receipt) from invalid


# --- The check itself.

def build_result(card, bundle_digest, attempt, receipt, verdict, error, today):
    """The CheckResult; it passes only without an error, and only then does it carry a date."""
    return CheckResult(card.card_id, card.rev, attempt, card.digest, bundle_digest, receipt.model,
                       today() if error is None else None, error is None,
                       verdict.sentence_findings, verdict.checklist_findings, receipt.cost, error)


def check_card(card_path, bundle, config, attempt, run=run_in_own_group, today=lookup_date):
    """Check the exact unsigned card file bytes against `bundle` (a `SourceBundle`) once.

    `config` is config.toml's `[check]` table and `attempt` the check attempt, 1 or 2. A card or
    attempt that cannot be checked raises `CheckRequestError`; every other failure returns a
    CheckResult that has not passed, with any recorded actual cost kept. `run` is a
    `subprocess.run`-compatible callable (tests inject fakes); the default starts each child in
    its own process group and kills the group on a timeout.
    """
    card = read_card_file(card_path)
    require_attempt(attempt)
    try:
        settings = check_settings(config)
        sensitive = secrets(config)
        brief = checked_brief(card, bundle, sensitive)
        outcome = launch(settings, run_name(card, attempt), brief, sensitive, run)
        receipt, verdict = judged(outcome, sensitive)
    except CheckFailed as failure:
        return build_result(card, bundle.digest, attempt, failure.receipt, Verdict(),
                            failure.reason, today)
    error = summary(verdict_problems(verdict, card.primer))
    return build_result(card, bundle.digest, attempt, receipt, verdict, error, today)


def final_not_applicable(card):
    return PRIMER_FINAL_NOT_APPLICABLE if card.primer else frozenset()


def require_check_of(card, check):
    """The check result must be about this very card: same id, revision and unsigned digest."""
    bound = (("card_id", card.card_id, check.card_id), ("rev", card.rev, check.rev),
             ("card_digest", card.digest, check.card_digest))
    differing = [name for name, wanted, found in bound if wanted != found]
    if differing:
        raise CheckResultMismatch("the check result is for another card: " + ", ".join(differing))


def final_checklist(card, check, others):
    """Findings 1-25 for the approval sidecar: the passing independent findings plus `others`.

    `others` are the script and mechanical findings for the numbers the model does not judge
    (5, 6, 14, 15, 16, 24, 25). Nothing is inferred: a result for another card (`CheckResultMismatch`),
    or a missing, repeated or non-pass row, refuses.
    """
    require_check_of(card, check)
    if not check.passed:
        raise FindingsRefused("the independent check did not pass")
    try:
        extra = [checklist_row(row) for row in others]
    except VerdictInvalid as invalid:
        raise FindingsRefused(str(invalid)) from invalid
    rows = [*check.checklist_findings, *extra]
    problems = findings_problems(rows, FINAL_FINDINGS, final_not_applicable(card))
    if problems:
        raise FindingsRefused(summary(problems))
    return sorted(rows, key=lambda row: row["number"])
