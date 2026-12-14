"""Check local Packsmith prerequisites without sending material or running a model."""

import argparse
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tomllib

from check import (CheckFailed, check_settings, child_env, require_hardened_claude,
                   run_in_own_group, stage_run)
from draft import backend_error, volatile_staging


def verify(config, initialize=False):
    contact = config["harvest"]["contact"]
    if not isinstance(contact, str) or "@" not in contact or len(contact.split()) != 1:
        raise CheckFailed("set a team contact")
    draft = config["draft"]
    if draft.get("openai_data_use") != "licensed-material":
        raise CheckFailed("record owner approval for eligible material")
    if draft.get("backend") != "codex" or backend_error(draft, ()):
        raise CheckFailed("invalid Codex configuration")
    settings = check_settings(config["check"])
    if not settings.budget:
        raise CheckFailed("set budget_usd and ledger")
    if not shutil.which(settings.tool_path):
        raise CheckFailed("check wrapper unavailable")
    login = subprocess.run(["codex", "login", "status"], capture_output=True, timeout=15)
    if login.returncode:
        raise CheckFailed("Codex login unavailable")
    with volatile_staging() as root:
        stage = stage_run(root, "Offline readiness probe")
        require_hardened_claude(settings, stage, child_env(settings, stage), run_in_own_group)
    if initialize:
        settings.budget.initialize()
    remaining = settings.budget.remaining()
    if remaining <= 0:
        raise CheckFailed("budget exhausted, ask the owner before continuing")
    return remaining


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--init-ledger", action="store_true", help="create a new ledger once")
    args = parser.parse_args(argv)
    try:
        with args.config.open("rb") as stream:
            config = tomllib.load(stream)
        remaining = verify(config, args.init_ledger)
    except CheckFailed as error:
        print(f"preflight: {error.reason}", file=sys.stderr)
        return 2
    except FileExistsError:
        print("preflight: existing ledger preserved, omit --init-ledger", file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
        print("preflight: check configuration, CLI access and ledger", file=sys.stderr)
        return 2
    print(f"Offline checks passed. Packsmith check budget remaining ${remaining:.6f}.")
    print("No model invoked. Live model receipts and session isolation still need verification.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
