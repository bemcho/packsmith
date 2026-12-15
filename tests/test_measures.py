from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from budget import Budget
from measures import checks_report, main, shortlist_report

FIXTURES = Path(__file__).parent / "fixtures"


def checks_output(*options):
    argv = ["measures.py", "checks", str(FIXTURES / "checks.tsv"), *map(str, options)]
    with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as out:
        main()
    return out.getvalue()


class Measures(unittest.TestCase):
    def test_pass_share_and_means(self):
        out = checks_report(FIXTURES / "checks.tsv")
        for line in (
            "cards attempted: 5; pre-check rejects: 1; first-check passes: 2; pass share 2/4 = 50%",
            "rewrites: 2; discards: 2; passes after rewrite: 1",
            "check cost USD: 0.60; per approved card: 0.30",
            "draft runs: 6; per approved card: 3.00",
        ):
            self.assertIn(line, out)
        self.assertIn("check cost USD: unknown; per approved card: unknown",
                      checks_report(FIXTURES / "checks_unknown.tsv"))

    def test_candidates_filter_cost_counts_and_denominators(self):
        with TemporaryDirectory() as root:
            candidates = Path(root) / "slice.tsv"
            candidates.write_text("id\nB\n")
            out = checks_report(FIXTURES / "checks_unknown.tsv", candidates)
            self.assertIn("pass share 1/1 = 100%", out)
            self.assertIn("check cost USD: 0.10; per approved card: n/a", out)
            self.assertIn("draft runs: 1; per approved card: n/a", out)
            candidates.write_text("id\nE\n")
            self.assertIn("pass share 0/0 = n/a", checks_report(FIXTURES / "checks.tsv", candidates))

    def test_invalid_missing_and_duplicate_entries_are_errors(self):
        log = (FIXTURES / "checks.tsv").read_text()
        with TemporaryDirectory() as root:
            file = Path(root) / "log.tsv"
            for bad in (log + log.splitlines()[1] + "\n", log.replace("0.10", "NaN"),
                        log.replace("D\t1\t", "D\t3\t"), log.rsplit("\t", 1)[0],
                        log.replace("C\t2\tpass", "C\t2\trewrite")):
                file.write_text(bad)
                with self.assertRaises(ValueError):
                    checks_report(file)

    def test_the_ledger_shows_the_holds_that_no_row_of_the_log_explains(self):
        with TemporaryDirectory() as root:
            ledger = Path(root) / "budget.sqlite"
            budget = Budget(ledger, Decimal("15"))
            budget.initialize()
            self.assertIn("\nunsettled checks: 0, holding 0.00 USD", checks_output("--ledger", ledger))
            for _ in range(2):  # two timed-out checks
                budget.reserve(Decimal("5"))
            charged, _ = budget.reserve(Decimal("5"))
            budget.settle(charged, Decimal("0.12"))
            self.assertIn("\nunsettled checks: 2, holding 10.00 USD", checks_output("--ledger", ledger))
        self.assertNotIn("unsettled", checks_output())

    def test_a_missing_ledger_is_an_error_and_is_not_created(self):
        with TemporaryDirectory() as root:
            ledger = Path(root) / "budget.sqlite"
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                checks_output("--ledger", ledger)
            self.assertIn("unable to open database file", err.getvalue())
            self.assertFalse(ledger.exists())

    def test_shortlist_counts_by_tag(self):
        self.assertEqual(shortlist_report(FIXTURES / "shortlist.tsv"),
                         "shortlisted 12: weather 4, climate 4, giant-planets 4")
