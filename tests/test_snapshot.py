import contextlib
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import harvest
import snapshot
from tests.test_harvest import NO_RECORDS, ONE_WINDOW, PAGE1, PAGE2, by_id, fake_fetch, test_config

SUBMITTER = "Sam Submitter"
REPORT_NO = "REPORT-77"
LISTED_ON = (2026, 12, 13, 4, 5, 6)
CC_BY = "http://creativecommons.org/licenses/by/4.0/"


def paper(source_id="2401.00001", **changes):
    """An invented line of the file, with every key the real one has."""
    return {
        "id": source_id, "submitter": SUBMITTER, "authors": "Ada Example", "title": "A storm title",
        "comments": None, "journal-ref": None, "doi": None, "report-no": REPORT_NO,
        "categories": "astro-ph.EP", "license": CC_BY, "abstract": "Storms on Jupiter.",
        "versions": first_version("Wed, 3 Jan 2024 19:18:42 GMT"), "update_date": "2024-02-01",
        "authors_parsed": [["Example", "Ada", ""]], **changes,
    }


def first_version(created):
    return [{"version": "v1", "created": created}]


def without(key):
    return {name: value for name, value in paper().items() if name != key}


# The five papers of the two OAI fixture pages, as the file would list them.
FIXTURE_PAPERS = [
    paper(abstract="  Storms on Jupiter.\n  Wind moved.\n", doi="10.1234/planet.1",
          authors_parsed=[["Example", "Ada", ""], ["Sample", "Ben", ""], ["Test", "Cy", ""],
                          ["Four", "Dee", ""]]),
    paper("2401.00002", title="An aerosol title", categories="physics.ao-ph", license=None,
          doi="10.48550/arXiv.2401.00002", abstract="Aerosols.", update_date="2024-02-02",
          versions=first_version("Tue, 9 Jan 2024 08:00:00 GMT"),
          **{"journal-ref": "Atmosphere Letters 3 (2024)"}),
    paper("2401.00003", title="A cross-list", categories="astro-ph.SR astro-ph.EP", license=None,
          abstract="An exoplanet.", update_date="2024-02-03",
          versions=first_version("Tue, 9 Jan 2024 08:00:00 GMT")),
    paper("2401.00004", title="A withdrawn paper", license=None, abstract="A cyclone.",
          comments="This paper has been withdrawn by the authors.", update_date="2024-02-04",
          versions=first_version("Wed, 10 Jan 2024 08:00:00 GMT")),
    paper("2401.00005", title="An old paper", license=None, abstract="Clouds.",
          update_date="2021-08-03", versions=first_version("Fri, 2 May 2014 08:00:00 GMT")),
]


def as_line(entry):
    return entry if isinstance(entry, bytes) else json.dumps(entry).encode() + b"\n"


def write_zip(path, papers, member=snapshot.MEMBER):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zipfile.ZipInfo(member, LISTED_ON), b"".join(map(as_line, papers)))


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = Path(folder.name) / "archive.zip"
        self.out = Path(folder.name) / "pla.tsv"
        self.tmp = Path(folder.name) / "pla.tsv.tmp"

    def run_main(self, flags=(), config=None):
        """(exit code, standard output, standard error) of the script."""
        argv = ["--archive", str(self.archive), "--until", "2026-12-20", "--out", str(self.out), *flags]
        with (contextlib.redirect_stdout(io.StringIO()) as out,
              contextlib.redirect_stderr(io.StringIO()) as err):
            status = snapshot.main(argv, config or dict(test_config(), contact=""))
        return status, out.getvalue(), err.getvalue()

    def rows_of(self, *papers):
        write_zip(self.archive, papers)
        status, _, message = self.run_main()
        self.assertEqual((status, message), (0, ""))
        with self.out.open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream, delimiter="\t"))

    def assert_refused(self, *expected):
        """The run stops with exit code 2, one line that says why, and no output."""
        status, printed, message = self.run_main()
        self.assertEqual((status, printed, message.count("\n")), (2, "", 1))
        for part in ("snapshot: ", *expected):
            self.assertIn(part, message)
        self.assertFalse(self.out.exists())
        return message


class Rows(SnapshotCase):
    def test_the_same_papers_give_the_same_table_as_through_oai(self):
        write_zip(self.archive, FIXTURE_PAPERS)
        self.assertEqual(self.run_main()[0], 0)
        config = test_config(["physics:astro-ph:EP"])
        harvested = self.out.with_name("harvested.tsv")
        args = harvest.parse_args(["--until", "2026-12-20", "--out", str(harvested), *ONE_WINDOW], config)
        rows = harvest.harvest(config, args, fake_fetch([PAGE1, PAGE2], []), lambda _: None)
        self.assertEqual(len(rows), 4)
        self.assertEqual(self.out.read_bytes(), harvested.read_bytes())

    def test_null_values_stay_empty(self):
        row, = self.rows_of(paper(license=None, abstract=None, authors_parsed=None))
        self.assertEqual([row[key] for key in ("licence", "doi", "journal_ref", "abstract", "authors")],
                         [""] * 5)
        self.assertEqual((row["withdrawn"], row["author_count"]), ("no", "0"))

    def test_a_doi_of_arxiv_itself_is_dropped(self):
        rows = self.rows_of(paper(doi="10.48550/arXiv.2401.00001"), paper("2401.00002", doi="10.1234/x"))
        self.assertEqual([row["doi"] for row in rows], ["", "10.1234/x"])

    def test_an_author_is_first_last_suffix_without_the_affiliation(self):
        row, = self.rows_of(paper(authors_parsed=[
            ["Example", "Ada", ""], ["Sample", "Ben  B.", "Jr"], ["The Team", "", ""],
            ["Test", "Cy", "", "Invented Institute"]]))
        self.assertEqual(row["authors"], "Ada Example; Ben B. Sample Jr; The Team; Cy Test")
        self.assertEqual(row["author_count"], "4")

    def test_line_breaks_become_one_space(self):
        row, = self.rows_of(paper(title="A storm\n  title", abstract="  Jet\n streams.\n",
                                  **{"journal-ref": "Letters\n 3"}))
        self.assertEqual((row["title"], row["abstract"], row["journal_ref"]),
                         ("A storm title", "Jet streams.", "Letters 3"))
        self.assertEqual(row["tags"], "weather")

    def test_a_withdrawn_paper_is_marked(self):
        row, = self.rows_of(paper(comments="This paper has been withdrawn\n by the authors."))
        self.assertEqual(row["withdrawn"], "yes")

    def test_only_the_wanted_categories_are_kept_primary_or_not(self):
        rows = self.rows_of(paper("2401.00001", categories="hep-ph"),
                            paper("2401.00002", categories="astro-ph.SR astro-ph.EP"))
        self.assertEqual([(row["source_id"], row["primary"]) for row in rows],
                         [("2401.00002", "astro-ph.SR")])

    def test_both_ends_of_the_date_range_are_kept_and_nothing_outside(self):
        days = {"1": "Wed, 31 Dec 2014 23:59:59 GMT", "2": "Thu, 1 Jan 2015 00:00:00 GMT",
                "3": "Sun, 20 Dec 2026 23:59:59 GMT", "4": "Mon, 21 Dec 2026 00:00:00 GMT"}
        rows = self.rows_of(*(paper(source_id, versions=first_version(day))
                              for source_id, day in days.items()))
        self.assertEqual([row["created"] for row in rows], ["2015-01-01", "2026-12-20"])

    def test_created_is_the_day_of_the_first_version_in_utc(self):
        row, = self.rows_of(paper(versions=[
            {"version": "v2", "created": "Fri, 1 Mar 2024 08:00:00 GMT"},
            {"version": "v1", "created": "Wed, 3 Jan 2024 22:00:00 -0500"}]))
        self.assertEqual((row["created"], row["year"], row["datestamp"]),
                         ("2024-01-04", "2024", "2024-02-01"))

    def test_a_paper_listed_twice_is_kept_once_as_first_listed(self):
        row, = self.rows_of(paper(), paper(title="A later copy"))
        self.assertEqual(row["title"], "A storm title")


class Run(SnapshotCase):
    def test_the_closing_line_is_the_harvests_with_the_date_of_the_list(self):
        write_zip(self.archive, FIXTURE_PAPERS)
        _, printed, _ = self.run_main()
        with (patch("harvest.urlopen") as network, patch("harvest.time.sleep"),
              contextlib.redirect_stdout(io.StringIO()) as harvested):
            network.return_value.__enter__.return_value.read.side_effect = [PAGE1, PAGE2, NO_RECORDS]
            harvest.main(["--until", "2026-12-20", "--out", f"{self.out}.2", "--sets", "a", *ONE_WINDOW],
                         test_config())
        self.assertEqual(printed, harvested.getvalue().replace("harvest:", "snapshot:")
                         .replace(f"{self.out}.2\n", f"{self.out} (list of 2026-12-13)\n"))
        self.assertIn("5 records seen, 4 kept", printed)

    def test_it_makes_no_request(self):
        write_zip(self.archive, [paper()])
        with patch("socket.socket", side_effect=AssertionError("a request")):
            self.assertEqual(self.run_main()[0], 0)

    def test_categories_and_tags_can_be_named(self):
        write_zip(self.archive, [paper(), paper("2401.00002", categories="cs.RO")])
        _, printed, _ = self.run_main(["--categories", "cs.RO", "--tags", "weather"])
        self.assertIn("2 records seen, 1 kept (weather 1), 0 marked", printed)

    def test_the_profile_is_read_from_the_config_file(self):
        write_zip(self.archive, [paper()])
        with contextlib.redirect_stdout(io.StringIO()):
            status = snapshot.main(["--config", str(Path(harvest.ROOT) / "config.toml"), "--archive",
                                    str(self.archive), "--until", "2026-12-20", "--out", str(self.out)])
        self.assertEqual(status, 0)

    def test_the_submitter_and_the_report_number_appear_nowhere(self):
        write_zip(self.archive, [paper()])
        _, printed, _ = self.run_main()
        written = self.out.read_text(encoding="utf-8")
        self.out.unlink()
        write_zip(self.archive, [paper(), paper(versions=[])])
        message = self.assert_refused("line 2")
        for private in (SUBMITTER, REPORT_NO):
            for text in (printed, written, message, self.tmp.read_text(encoding="utf-8")):
                self.assertNotIn(private, text)

    def test_each_row_is_written_before_the_next_line_is_read(self):
        written = []

        class Writer:
            writerow = staticmethod(lambda row: written.append(row["source_id"]))

        def lines():
            for number in range(1, 4):
                yield as_line(paper(str(number)))
                self.assertEqual(len(written), number)

        args = snapshot.parse_args(["--archive", "a.zip", "--until", "2026-12-20", "--out", "x.tsv"],
                                   test_config())
        rows, seen = snapshot.write_rows(lines(), args, Writer)
        self.assertEqual((list(rows), seen), (["1", "2", "3"], 3))

    def test_the_member_is_unpacked_only_as_far_as_it_is_read(self):
        # Damage far behind a bad second line: whoever unpacks the whole member meets it first.
        write_zip(self.archive, [paper(), b"not JSON\n", *[paper()] * 200, b"THE END"])
        self.damage(b"THE END")
        self.assert_refused("line 2")

    def damage(self, text):
        self.archive.write_bytes(self.archive.read_bytes().replace(text, text.lower()))


class Refusals(SnapshotCase):
    def test_a_file_that_is_no_zip(self):
        self.archive.write_text("not a zip")
        self.assert_refused("zip", str(self.archive))
        self.assertFalse(self.tmp.exists())

    def test_a_missing_archive(self):
        self.assert_refused(str(self.archive))

    def test_a_zip_without_exactly_the_one_member(self):
        for members in ((), ("other.json",), (snapshot.MEMBER, "other.json")):
            with self.subTest(members=members):
                with zipfile.ZipFile(self.archive, "w") as archive:
                    for member in members:
                        archive.writestr(member, as_line(paper()))
                self.assert_refused(snapshot.MEMBER)
                self.assertFalse(self.tmp.exists())

    def test_a_damaged_member(self):
        write_zip(self.archive, [paper(title="Undamaged")])
        self.archive.write_bytes(self.archive.read_bytes().replace(b"Undamaged", b"Is broken"))
        self.assert_refused("damaged", str(self.archive))

    def test_a_line_that_is_no_complete_paper_is_named_by_number_only(self):
        secret = "SECRET"
        lines = {
            "not JSON": b'{"id": "SECRET\n',
            "not UTF-8": b'{"id": "SECRET\xff"}\n',
            "blank": b"\n",
            "a list": b'["SECRET"]\n',
            **{f"no {key}": without(key) | {"title": secret}
               for key in ("id", "categories", "versions", "update_date")},
            **{f"null {key}": paper(title=secret, **{key: None})
               for key in ("id", "categories", "versions", "update_date")},
            "no id in another category": without("id") | {"categories": "hep-ph", "title": secret},
            "blank categories": paper(title=secret, categories=" "),
            "categories of another type": paper(title=secret, categories=[secret]),
            "versions of another type": paper(title=secret, versions=secret),
            "versions without v1": paper(versions=[{"version": secret, "created": secret}]),
            "v1 without a day": paper(versions=[{"version": "v1"}]),
            "v1 on no day": paper(versions=first_version(secret)),
            "v1 without a time zone": paper(versions=first_version("Wed, 3 Jan 2024 19:18:42")),
            "update_date of another form": paper(update_date=secret),
            "a title of another type": paper(title=[secret]),
            "a title that is no Unicode text": paper("2401.00003", title=f"{secret} \ud800"),
            "an author of another form": paper(authors_parsed=[[secret]]),
            "authors of another type": paper(authors_parsed=secret),
        }
        for name, line in lines.items():
            with self.subTest(name):
                write_zip(self.archive, [paper(), line, paper("2401.00002")])
                self.assertNotIn(secret, self.assert_refused("line 2: "))
                self.tmp.unlink()

    def test_an_existing_output_is_not_overwritten(self):
        write_zip(self.archive, [paper()])
        self.out.write_text("original")
        status, _, message = self.run_main()
        self.assertEqual((status, self.out.read_text()), (2, "original"))
        self.assertIn("output already exists", message)

    def test_an_incomplete_output_of_an_earlier_run_is_not_overwritten(self):
        write_zip(self.archive, [paper()])
        self.tmp.write_text("incomplete")
        self.assert_refused(str(self.tmp))
        self.assertEqual(self.tmp.read_text(), "incomplete")

    def test_an_until_before_the_configured_start(self):
        write_zip(self.archive, [paper()])
        status, _, message = self.run_main(["--until", "2014-12-31"])
        self.assertEqual(status, 2)
        self.assertIn("--until precedes", message)

    def test_an_unusable_configuration(self):
        write_zip(self.archive, [paper()])
        for missing in ("from", "categories"):
            with self.subTest(missing=missing):
                config = test_config()
                del config[missing]
                status, _, message = self.run_main(config=config)
                self.assertEqual((status, message),
                                 (2, "snapshot: invalid or unavailable configuration\n"))
