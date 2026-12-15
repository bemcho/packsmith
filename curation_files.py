"""What curation keeps on disk for a card: its files by folder, notes, check log rows and evidence.

An imported helper: it prints nothing. Every write is atomic, and repeating one changes no byte.
"""

import csv
import glob
import io
import json

from approval import stored_retraction
from attempts import card_stem
import measures
from sources import atomic_write


PASS, REWRITE, DISCARD, SURPLUS = "pass", "rewrite", "discard", "surplus"


class CardFilesError(ValueError):
    """The card folders contradict each other; the message is safe to print."""


def read_text(path):
    return path.read_bytes().decode("utf-8")


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def write_table(path, columns, rows):
    """Replace a TSV table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, columns, delimiter="\t", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    atomic_write(path, buffer.getvalue())


class Shelf:
    """One field's card folders. `packsmith build` reads only the active one."""

    ACTIVE, PENDING, REJECTED = "", "pending", "rejected"

    def __init__(self, cards_src, field):
        self.base = cards_src / field

    def path(self, card_id, folder, suffix):
        return self.base / folder / (card_stem(card_id) + suffix)

    def files(self, card_id, folder):
        """The card's files, the card itself last."""
        found = (self.base / folder).glob(glob.escape(card_stem(card_id)) + ".*")
        return sorted(found, key=lambda path: (path.suffix == ".ron", path.name))

    def gather(self, card_id, target):
        """Move every file of the card to `target`.

        The card moves last, so a card in the active folder always has its proof beside it and an
        interrupted move is finished by the next call.
        """
        destination = self.base / target
        destination.mkdir(parents=True, exist_ok=True)
        for folder in (self.ACTIVE, self.PENDING, self.REJECTED):
            if folder == target:
                continue
            for path in self.files(card_id, folder):
                if (destination / path.name).exists():
                    raise CardFilesError(f"{path.name} exists in two card folders")
                path.replace(destination / path.name)

    def holds_approval(self, card_id):
        return all(self.path(card_id, self.ACTIVE, suffix).exists() for suffix in (".ron", ".approval.json"))


class Notes:
    """A card's notes file: the state on its first line, then dated entries."""

    def __init__(self, path):
        self.path = path

    def lines(self):
        return read_text(self.path).split("\n") if self.path.exists() else [""]

    def set_state(self, state):
        self._write([f"state: {state}", *self.lines()[1:]])

    def add_once(self, heading, day, entries):
        """Append an entry, unless one with this heading is already there."""
        lines = self.lines()
        if any(line.startswith(f"## {heading} ") for line in lines):
            return
        # One line per entry: a finding cannot start a heading of its own.
        bullets = [f"- {' '.join(entry.split())}" for entry in entries]
        self._write([*lines, f"## {heading} {day}", "", *bullets, ""])

    def _write(self, lines):
        text = "\n".join(lines)
        if not self.path.exists() or read_text(self.path) != text:
            atomic_write(self.path, text)


class CheckLog:
    """`reports/checks.tsv`: one row per attempt, replaced and never repeated."""

    def __init__(self, path):
        self.path = path

    def rows(self):
        if not self.path.exists():
            return []
        measures.check_entries(self.path)  # refuses a malformed or inconsistent log
        return list(measures.rows(self.path, *measures.CHECK_COLUMNS))

    def record(self, row):
        key = (row["card"], row["attempt"])
        rows = self.rows()
        kept = [dict(row) if (old["card"], old["attempt"]) == key else old for old in rows]
        if row not in kept:
            kept.append(row)
        if kept != rows:
            write_table(self.path, measures.CHECK_COLUMNS, kept)

    def final_row(self, card_id):
        """The card's last row once its outcome is settled, else None."""
        rows = [row for row in self.rows() if row["card"] == card_id]
        return rows[-1] if rows and rows[-1]["outcome"] != REWRITE else None


class Dossier:
    """A card's recorded look-up and reviews, kept beside it so that nothing is asked twice."""

    def __init__(self, path, card_id):
        self.path = path
        self.data = (json.loads(path.read_bytes()) if path.exists()
                     else {"card_id": card_id, "retraction": None, "reviews": []})

    def lookup(self):
        recorded = self.data["retraction"]
        return None if recorded is None else stored_retraction(recorded)

    def review(self, number):
        return next((review for review in self.data["reviews"] if review["attempt"] == number), None)

    def add(self, review, lookup):
        number = review.attempt.attempt
        if self.review(number) is not None:
            return
        self.data["retraction"] = None if lookup is None else lookup.to_dict()
        self.data["reviews"].append({
            "attempt": number, "outcome": review.outcome, "findings": list(review.findings),
            "mechanical_pass": review.mechanical_pass,
            "check_result": None if review.check is None else review.check.to_dict()})
        write_json(self.path, self.data)
