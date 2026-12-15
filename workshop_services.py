"""The live services of a curation command, and the options and configuration they need.

An imported helper: it prints nothing, and nothing here runs until a command opens its services.
"""

from collections.abc import Callable
import csv
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
import tomllib

from check import CheckFailed, check_card, check_settings
from curation_run import Services, config_table
from draft import RUNTIME_VARS, backend_error, run_attempt, secrets
from one_rewrite import CurationError, MechanicalCheckUnavailable
from retraction import retraction
from sources import SourceClient, lookup_date, request_delay, urlopen_fetch


ROOT = Path(__file__).resolve().parent
MECHANICAL_TIMEOUT_S = 1800  # `cargo run` may first have to build the checker
CARGO_VARS = ("CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "CARGO_TARGET_DIR", "TMPDIR")
RUN_STOPPED = (CurationError, CheckFailed, OSError, ValueError, KeyError, csv.Error)  # safe to print


def add_workshop_options(parser):
    parser.add_argument("--game", type=Path, default=default_game(),
                        help="Aetherfall checkout (default: $PACKSMITH_GAME or ../aetherfall)")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--root", type=Path, default=Path("."))


@dataclass(frozen=True)
class PacksmithCheck:
    """The game's own `packsmith check`, run on a copy of one card.

    It runs inside the game checkout, whose `rust-toolchain.toml` rustup finds from there, so every
    path it is given is absolute.
    """
    game: Path
    field: str
    candidates: Path
    tables: Path
    run: Callable = subprocess.run

    def __call__(self, card_path):
        with TemporaryDirectory() as directory:
            cards = Path(directory) / "cards-src" / self.field
            cards.mkdir(parents=True)
            shutil.copyfile(card_path, cards / card_path.name)
            return self.findings(cards.parent)

    def argv(self, cards_src):
        game, candidates, tables = (path.absolute() for path in (self.game, self.candidates, self.tables))
        return ["cargo", "run", "--quiet", "--locked", "--message-format=short",
                "--manifest-path", str(game / "Cargo.toml"), "-p", "af_packsmith", "--",
                "check", str(cards_src.absolute()), "--candidates", str(candidates),
                "--tables", str(tables), "--data", str(game / "data")]

    def findings(self, cards_src):
        env = {name: os.environ[name] for name in (*RUNTIME_VARS, *CARGO_VARS) if name in os.environ}
        try:
            completed = self.run(self.argv(cards_src), cwd=self.game, env=env, text=True,
                                 capture_output=True, timeout=MECHANICAL_TIMEOUT_S)
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as error:
            raise MechanicalCheckUnavailable("packsmith check could not run") from error
        *lines, total = completed.stdout.splitlines() or [""]
        if (completed.returncode, total, lines) == (0, "checked 1 cards: 1 pass, 0 fail", []):
            return ()
        if (completed.returncode, total) == (1, "checked 1 cards: 0 pass, 1 fail") and lines:
            return tuple(lines)
        raise MechanicalCheckUnavailable(
            f"packsmith check gave no verdict (exit {completed.returncode}); run it by hand")


def default_game():
    return Path(os.environ.get("PACKSMITH_GAME") or ROOT.parent / "aetherfall")


def read_config(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


@dataclass(frozen=True)
class LiveSettings:
    draft: dict
    check: dict
    client: SourceClient


def live_settings(game, config):
    """The configured drafter, checkers and look-up, refused before any work when one is not usable."""
    draft_config, check_config, harvest_config = (
        config_table(config, name) for name in ("draft", "check", "harvest"))
    if error := backend_error(draft_config, secrets(draft_config)):
        raise CurationError(error)
    check_settings(check_config)
    if not (game / "Cargo.toml").is_file():
        raise CurationError("--game names no Aetherfall checkout")
    client = SourceClient(urlopen_fetch(harvest_config), time.sleep, request_delay(harvest_config))
    return LiveSettings(draft_config, check_config, client)


def card_services(args, field, form, settings):
    """The four live services for the cards of `args.candidates`, all of them of one form."""
    def rewrite(card_id, findings):
        run_attempt(card_id, args.candidates, args.root, args.root / "drafts", settings.draft, lookup_date(),
                    rewrite=True, findings=findings, form=form)

    return Services(
        rewrite=rewrite,
        packsmith_check=PacksmithCheck(args.game, field, args.candidates, args.root / "tables"),
        check_card=lambda card_path, bundle, attempt: check_card(card_path, bundle, settings.check, attempt),
        look_up=lambda candidate: retraction(candidate, settings.client.get, lookup_date()))
