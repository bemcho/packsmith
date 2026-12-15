"""Summarize slice shortlist and independent-check evidence."""

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3

from budget import unsettled_holds


SLICE_TAGS = ("weather", "climate", "giant-planets")
CHECK_COLUMNS = ("card", "attempt", "outcome", "check_called", "cost_usd", "draft_runs")


def rows(path, *columns):
    with open(path, encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t", strict=True)
        if not reader.fieldnames or not set(columns).issubset(reader.fieldnames):
            raise ValueError(f"{path}: missing required TSV columns")
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"{path}: duplicate TSV column")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{path}:{reader.line_num}: wrong number of TSV fields")
            yield row


def shortlist_report(path):
    counts = Counter(row["shortlist"] for row in rows(path, "shortlist") if row["shortlist"])
    tags = (*SLICE_TAGS, *sorted(counts.keys() - set(SLICE_TAGS)))
    return f"shortlisted {counts.total()}: " + ", ".join(f"{tag} {counts[tag]}" for tag in tags)


@dataclass(frozen=True)
class Check:
    outcome: str
    called: bool
    cost: Decimal | None
    draft_runs: int


def check_entries(path):
    entries = defaultdict(dict)
    for index, row in enumerate(rows(path, *CHECK_COLUMNS), 2):
        card = row["card"]
        attempt = row["attempt"]
        outcome = row["outcome"]
        called = row["check_called"]
        runs = row["draft_runs"]
        try:
            cost_text = row["cost_usd"]
            cost = None if cost_text in ("", "unknown") else Decimal(cost_text)
            if (not card.strip() or attempt not in ("1", "2") or called not in ("yes", "no")
                    or runs not in ("0", "1") or outcome not in ("pass", "rewrite", "discard", "surplus")
                    or attempt in entries[card] or (attempt == "2" and outcome == "rewrite")
                    or (called == "no" and outcome in ("pass", "surplus"))
                    or (cost is not None and (not cost.is_finite() or cost < 0))):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError(f"{path}:{index}: invalid check entry") from None
        entries[card][attempt] = Check(outcome, called == "yes", cost, int(runs))

    for attempts in entries.values():
        if "1" not in attempts or ("2" in attempts and attempts["1"].outcome != "rewrite"):
            raise ValueError(f"{path}: inconsistent attempt history")
    return entries


def checks_report(path, candidates=None):
    entries = check_entries(path)
    if candidates is not None:
        ids = {row["id"] for row in rows(candidates, "id")}
        entries = {card: attempts for card, attempts in entries.items() if card in ids}

    initial = [attempts["1"] for attempts in entries.values()]
    all_attempts = [entry for attempts in entries.values() for entry in attempts.values()]
    calls = sum(entry.called for entry in initial)
    passes = sum(entry.called and entry.outcome in ("pass", "surplus") for entry in initial)
    share = f"{Decimal(passes) * 100 / calls:.2f}".rstrip("0").rstrip(".") + "%" if calls else "n/a"
    rewrites = sum(entry.outcome == "rewrite" for entry in initial)
    discards = sum(entry.outcome == "discard" for entry in all_attempts)
    kept = sum(entry.outcome == "pass" for entry in all_attempts)
    after_rewrite = sum("2" in attempts and attempts["2"].outcome in ("pass", "surplus")
                        for attempts in entries.values())
    costs = [entry.cost for entry in all_attempts]
    runs = sum(entry.draft_runs for entry in all_attempts)
    per_card = "n/a"
    if None in costs:
        cost = "unknown"
        if kept:
            per_card = "unknown"
    else:
        total = sum(costs, Decimal(0))
        cost = f"{total:.2f}"
        if kept:
            per_card = f"{total / kept:.2f}"
    runs_per_card = f"{Decimal(runs) / kept:.2f}" if kept else "n/a"
    return "\n".join((
        f"cards attempted: {len(initial)}; pre-check rejects: {len(initial) - calls}; "
        f"first-check passes: {passes}; pass share {passes}/{calls} = {share}",
        f"rewrites: {rewrites}; discards: {discards}; passes after rewrite: {after_rewrite}",
        f"check cost USD: {cost}; per approved card: {per_card}",
        f"draft runs: {runs}; per approved card: {runs_per_card}",
    ))


def holds_report(ledger):
    runs, held = unsettled_holds(ledger)
    return (f"unsettled checks: {runs}, holding {held:.2f} USD in the ledger "
            "(timed out, crashed, still running or without a reported charge)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    shortlist = commands.add_parser("shortlist")
    shortlist.add_argument("path", type=Path)
    checks = commands.add_parser("checks")
    checks.add_argument("path", type=Path)
    checks.add_argument("--candidates", type=Path)
    checks.add_argument("--ledger", type=Path, help="also report the budget this ledger holds for unsettled checks")
    args = parser.parse_args()
    try:
        if args.command == "shortlist":
            report = shortlist_report(args.path)
        else:
            report = checks_report(args.path, args.candidates)
            if args.ledger:
                report += "\n" + holds_report(args.ledger)
    except (OSError, ValueError, csv.Error, sqlite3.Error) as error:
        parser.error(str(error))
    print(report)


if __name__ == "__main__":
    main()
