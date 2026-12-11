from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from measures import checks_report, shortlist_report

FIXTURES = Path(__file__).parent / "fixtures"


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

    def test_shortlist_counts_by_tag(self):
        self.assertEqual(shortlist_report(FIXTURES / "shortlist.tsv"),
                         "shortlisted 12: weather 4, climate 4, giant-planets 4")
