"""A shared Packsmith spend limit. Unsettled runs count at their full caps."""

from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
import sqlite3


MICRO = 1_000_000


class Exhausted(Exception):
    pass


def unsettled_holds(ledger):
    """(number of runs, USD held) without a settled charge; the ledger does not say why. Read only."""
    with closing(sqlite3.connect(ledger.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        runs, held = db.execute(
            "SELECT count(*), coalesce(sum(reserved), 0) FROM runs WHERE charged IS NULL").fetchone()
    return runs, Decimal(held) / MICRO


@dataclass(frozen=True)
class Budget:
    ledger: Path
    limit: Decimal

    def initialize(self):
        """Create once, explicitly. A missing ledger must never reset a live budget."""
        self.ledger.touch(mode=0o600, exist_ok=False)
        with closing(self.connect()) as db:
            db.execute("""CREATE TABLE runs (
                id INTEGER PRIMARY KEY, reserved INTEGER NOT NULL, charged INTEGER
            )""")

    def connect(self):
        return sqlite3.connect(self.ledger.as_uri() + "?mode=rw", uri=True)

    def _remaining(self, db):
        used, = db.execute("SELECT coalesce(sum(coalesce(charged, reserved)), 0) FROM runs").fetchone()
        return int(self.limit * MICRO) - used

    def remaining(self):
        with closing(self.connect()) as db:
            return Decimal(self._remaining(db)) / MICRO

    def reserve(self, cap):
        """Serialize concurrent checks, committing the hold before starting the wrapper."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            amount = min(int(cap * MICRO), self._remaining(db))
            if amount <= 0:
                raise Exhausted
            row = db.execute("INSERT INTO runs (reserved) VALUES (?)", (amount,))
            return row.lastrowid, Decimal(amount) / MICRO

    def settle(self, run_id, cost):
        # Round charges up to avoid accumulating small unaccounted fractions.
        amount = int((cost * MICRO).to_integral_value(rounding=ROUND_CEILING))
        with closing(self.connect()) as db, db:
            result = db.execute("UPDATE runs SET charged=? WHERE id=? AND charged IS NULL",
                                (amount, run_id))
            if result.rowcount != 1:
                raise sqlite3.DatabaseError("unknown or settled reservation")
