import contextlib
import csv
import io
from pathlib import Path
import tempfile
import tomllib
import unittest
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from harvest import (
    created_in_range, harvest, keep, main, matches, parse_args, parse_page, tags_for,
)

ROOT = Path(__file__).resolve().parents[1]
PAGE1, PAGE2 = [
    (ROOT / "tests" / "fixtures" / f"listrecords_page{n}.xml").read_bytes()
    for n in (1, 2)
]


def test_config(sets=None):
    config = tomllib.loads((ROOT / "config.toml").read_text())["harvest"]
    config["contact"] = "workshop@example.test"
    config["sets"] = sets or config["sets"]
    return config


def fake_fetch(responses, calls):
    responses = iter(responses)

    def fetch(url):
        calls.append(parse_qs(urlsplit(url).query))
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    return fetch


def run_with_fake_fetch(responses, sets=("physics:astro-ph:EP",)):
    config = test_config(list(sets))
    calls, sleeps = [], []
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "pla.tsv"
        args = parse_args(["--until", "2026-12-20", "--out", str(path)], config)
        rows = harvest(config, args, fake_fetch(responses, calls), sleeps.append)
        with path.open(newline="") as stream:
            assert list(csv.DictReader(stream, delimiter="\t")) == rows
    return calls, sleeps, rows


def by_id(rows, id_suffix):
    return next((row for row in rows if row["id"] == "arxiv:" + id_suffix), None)


class Keywords(unittest.TestCase):
    def test_whole_words_case_and_plural(self):
        for text, word in (("Storms grew", "storm"), ("The Jet Streams shifted", "jet stream"),
                           ("thin clouds", "cloud"), ("the gases", "gas")):
            self.assertTrue(matches(text, word))
        self.assertFalse(matches("a brainstorming session", "storm"))
        self.assertFalse(matches("a cloudy night", "cloud"))

    def test_tags_come_from_title_and_abstract(self):
        keywords = [("weather", "cyclone"), ("giant-planets", "Jupiter")]
        self.assertEqual(tags_for("Cyclones", "on Jupiter", keywords),
                         [("giant-planets", "Jupiter"), ("weather", "cyclone")])
        self.assertEqual(tags_for("jet", "stream", [("weather", "jet stream")]), [])


class Records(unittest.TestCase):
    def test_parse_page_reads_the_arxiv_format_and_the_token(self):
        records, token = parse_page(PAGE1)
        self.assertEqual(token, "page2token")
        row = records[0]
        self.assertEqual((row["source_id"], row["primary"]), ("2401.00001", "astro-ph.EP"))
        self.assertEqual(row["authors"], ["Ada Example", "Ben Sample", "Cy Test", "Dee Four"])
        self.assertEqual(row["abstract"], "Storms on Jupiter. Wind moved.")
        _, _, rows = run_with_fake_fetch([PAGE1, PAGE2])
        first = by_id(rows, "2401.00001")
        self.assertEqual(first["datestamp"], "2024-02-01")
        self.assertEqual(first["licence"], "http://creativecommons.org/licenses/by/4.0/")
        self.assertEqual(first["doi"], "10.1234/planet.1")
        self.assertEqual(first["authors"], "Ada Example; Ben Sample; Cy Test; Dee Four")
        self.assertEqual(first["author_count"], "4")
        self.assertEqual(first["licensed_version"], "")
        second = by_id(rows, "2401.00002")
        self.assertEqual((second["licence"], second["licensed_version"]), ("", ""))

    def test_keep_by_any_listed_category(self):
        categories = ["astro-ph.EP", "physics.ao-ph"]
        self.assertTrue(keep({"categories": ["astro-ph.SR", "astro-ph.EP"]}, categories))
        self.assertFalse(keep({"categories": ["astro-ph.SR"]}, categories))

    def test_a_cross_list_has_no_field_and_an_arxiv_doi_is_dropped(self):
        _, _, rows = run_with_fake_fetch([PAGE1, PAGE2])
        self.assertEqual(by_id(rows, "2401.00003")["fields"], "")
        self.assertEqual(by_id(rows, "2401.00002")["doi"], "")

    def test_withdrawn_is_read_from_the_comments(self):
        _, _, rows = run_with_fake_fetch([PAGE1, PAGE2])
        self.assertEqual(by_id(rows, "2401.00004")["withdrawn"], "yes")
        self.assertEqual(by_id(rows, "2401.00001")["withdrawn"], "no")

    def test_a_record_created_before_2015_is_dropped(self):
        self.assertFalse(created_in_range({"created": "2014-05-02"}, "2015-01-01", "2026-12-20"))
        self.assertTrue(created_in_range({"created": "2015-01-01"}, "2015-01-01", "2026-12-20"))
        _, _, rows = run_with_fake_fetch([PAGE1, PAGE2])
        self.assertIsNone(by_id(rows, "2401.00005"))

    def test_oai_no_records_is_an_empty_page(self):
        self.assertEqual(parse_page(b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
                                    b'<error code="noRecordsMatch"/></OAI-PMH>'), ([], None))

    def test_bad_oai_page_is_refused(self):
        for page in (b"<broken", b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
                     b'<error code="badResumptionToken"/></OAI-PMH>'):
            with self.assertRaises(ValueError):
                parse_page(page)


class Harvest(unittest.TestCase):
    def test_follows_the_token_and_sends_only_the_token(self):
        calls, sleeps, _ = run_with_fake_fetch([PAGE1, PAGE2])
        self.assertEqual(calls, [
            {"verb": ["ListRecords"], "metadataPrefix": ["arXiv"], "set": ["physics:astro-ph:EP"],
             "from": ["2015-01-01"], "until": ["2026-12-20"]},
            {"verb": ["ListRecords"], "resumptionToken": ["page2token"]},
        ])
        self.assertEqual(sleeps, [3])

    def test_a_record_in_two_sets_is_kept_once(self):
        changed_page = PAGE1.replace(b"A storm title", b"A later copy")
        calls, _, rows = run_with_fake_fetch([PAGE1, PAGE2, changed_page, PAGE2],
                                            ["physics:astro-ph:EP", "physics:physics:ao-ph"])
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(rows), len({row["source_id"] for row in rows}))
        self.assertEqual(len(rows), 4)
        self.assertEqual(by_id(rows, "2401.00001")["title"], "A storm title")

    def test_503_retry_after_is_honoured(self):
        busy = HTTPError("", 503, "", {"Retry-After": "20"}, None)
        calls, sleeps, _ = run_with_fake_fetch([busy, PAGE1, PAGE2])
        self.assertEqual(sleeps, [20, 3])
        self.assertEqual(calls[0], calls[1])

    def test_the_list_flags_default_to_the_config(self):
        flags = ["--until", "2026-12-20", "--out", "x.tsv"]
        config = test_config()
        args = parse_args(flags, config)
        self.assertEqual((args.sets, args.categories, args.tags),
                         (config["sets"], config["categories"], config["tags"]))
        args = parse_args(flags + ["--sets", "cs:cs:RO,cs:cs:AI", "--categories", "cs.RO",
                                   "--tags", "testing"], config)
        self.assertEqual((args.sets, args.categories, args.tags),
                         (["cs:cs:RO", "cs:cs:AI"], ["cs.RO"], ["testing"]))

    def test_refuses_to_run_without_a_contact(self):
        config = dict(test_config(), contact="")
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stderr(io.StringIO()) as err:
            with patch("harvest.urlopen") as network:
                self.assertEqual(main(["--until", "2026-12-20", "--out", f"{root}/x.tsv"], config), 2)
            network.assert_not_called()
            self.assertIn("contact", err.getvalue())
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_the_tsv_is_written_whole_or_not_at_all(self):
        config = test_config(["physics:astro-ph:EP"])
        calls, sleeps = [], []
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pla.tsv"
            args = parse_args(["--until", "2026-12-20", "--out", str(path)], config)
            fetch = fake_fetch([PAGE1] + [URLError("fake timeout")] * 3, calls)
            with self.assertRaisesRegex(ValueError, "physics:astro-ph:EP.*page2token"):
                harvest(config, args, fetch, sleeps.append)
            self.assertFalse(path.exists())
            self.assertTrue(path.with_suffix(".tsv.tmp").exists())
            self.assertEqual(sleeps, [3, 3, 3])

    def test_an_existing_out_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stderr(io.StringIO()) as err:
            path = Path(root) / "pla.tsv"
            path.write_text("original")
            with patch("harvest.urlopen") as network:
                self.assertEqual(main(["--until", "2026-12-20", "--out", str(path)], test_config()), 2)
            network.assert_not_called()
            self.assertEqual(path.read_text(), "original")
            self.assertIn("exists", err.getvalue())
