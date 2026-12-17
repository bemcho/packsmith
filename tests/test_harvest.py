import contextlib
import csv
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
import http.client
import io
from pathlib import Path
import tempfile
import tomllib
import unittest
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from harvest import (
    MAX_BUSY_RETRIES, MAX_RETRY_AFTER_S, created_in_range, date_windows, harvest, keep, main,
    matches, parse_args, parse_page, tags_for,
)

ROOT = Path(__file__).resolve().parents[1]
PAGE1, PAGE2 = [
    (ROOT / "tests" / "fixtures" / f"listrecords_page{n}.xml").read_bytes()
    for n in (1, 2)
]
NO_RECORDS = (b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
              b'<error code="noRecordsMatch"/></OAI-PMH>')
# For the configured start, 2015-01-01, and the --until of these tests, 2026-12-20.
ONE_WINDOW = ("--window-months", "144")
TWO_WINDOWS = ("--window-months", "72")  # the second starts at 2021-01-01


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


def run_with_fake_fetch(responses, sets=("physics:astro-ph:EP",), flags=ONE_WINDOW):
    config = test_config(list(sets))
    calls, sleeps = [], []
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "pla.tsv"
        args = parse_args(["--until", "2026-12-20", "--out", str(path), *flags], config)
        rows = harvest(config, args, fake_fetch(responses, calls), sleeps.append)
        with path.open(newline="") as stream:
            assert list(csv.DictReader(stream, delimiter="\t")) == rows
    return calls, sleeps, rows


def run_until_stopped(responses, flags=ONE_WINDOW):
    """(requests, waits, message, finished output exists) of a harvest that stops with an error."""
    config = test_config(["physics:astro-ph:EP"])
    calls, sleeps = [], []
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "pla.tsv"
        args = parse_args(["--until", "2026-12-20", "--out", str(path), *flags], config)
        try:
            harvest(config, args, fake_fetch(responses, calls), sleeps.append)
        except ValueError as stopped:
            return calls, sleeps, str(stopped), path.exists()
    raise AssertionError("the harvest did not stop")


def busy_answer(status, headers):
    return HTTPError("https://oaipmh.arxiv.org/oai?verb=ListRecords", status, "busy", headers, None)


def http_date(from_now):
    return format_datetime(datetime.now(timezone.utc) + from_now, usegmt=True)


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

    def test_the_licence_is_whitespace_normalised(self):
        padded = PAGE1.replace(b"<license>http://creativecommons.org/licenses/by/4.0/</license>",
                               b"<license>\n  http://creativecommons.org/licenses/by/4.0/\n</license>")
        self.assertNotEqual(padded, PAGE1)
        _, _, rows = run_with_fake_fetch([padded, PAGE2])
        self.assertEqual(by_id(rows, "2401.00001")["licence"],
                         "http://creativecommons.org/licenses/by/4.0/")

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
        self.assertEqual(parse_page(NO_RECORDS), ([], None))

    def test_bad_oai_page_is_refused(self):
        for page in (b"<broken", b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
                     b'<error code="badResumptionToken"/></OAI-PMH>'):
            with self.assertRaises(ValueError):
                parse_page(page)


class DateWindows(unittest.TestCase):
    def test_twelve_months_from_january_are_calendar_years_up_to_until(self):
        self.assertEqual(date_windows("2015-01-01", "2026-12-17", 12),
                         [(f"{year}-01-01", f"{year}-12-31") for year in range(2015, 2026)]
                         + [("2026-01-01", "2026-12-17")])

    def test_a_start_inside_a_month_shortens_only_the_first_window(self):
        self.assertEqual(date_windows("2015-03-15", "2016-06-10", 12),
                         [("2015-03-15", "2016-02-29"), ("2016-03-01", "2016-06-10")])

    def test_a_range_shorter_than_one_window_is_one_window(self):
        for start, until, months in (("2026-03-05", "2026-04-02", 12), ("2026-03-05", "2026-03-05", 1),
                                     ("2015-01-01", "2026-12-17", 10**9)):
            with self.subTest(start=start, until=until, months=months):
                self.assertEqual(date_windows(start, until, months), [(start, until)])

    def test_the_last_window_may_be_one_day(self):
        self.assertEqual(date_windows("2025-01-01", "2026-01-01", 12),
                         [("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-01-01")])

    def test_every_day_is_in_exactly_one_window(self):
        first, last = date(2015, 1, 31), date(2017, 3, 1)
        every_day = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        for months in (1, 5, 12):
            with self.subTest(months=months):
                covered = []
                for window in date_windows(first.isoformat(), last.isoformat(), months):
                    start, end = map(date.fromisoformat, window)
                    covered += [start + timedelta(days=n) for n in range((end - start).days + 1)]
                self.assertEqual(covered, every_day)

    def test_the_length_is_a_positive_whole_number_of_months_and_twelve_by_default(self):
        flags = ["--until", "2026-12-20", "--out", "x.tsv"]
        self.assertEqual(parse_args(flags, test_config()).window_months, 12)
        self.assertEqual(parse_args([*flags, "--window-months", "3"], test_config()).window_months, 3)
        for refused in ("0", "-1", "1.5", "year", ""):
            with (self.subTest(refused=refused), self.assertRaises(SystemExit),
                  contextlib.redirect_stderr(io.StringIO()) as err):
                parse_args([*flags, f"--window-months={refused}"], test_config())
            self.assertIn("positive whole number", err.getvalue())


class Harvest(unittest.TestCase):
    def test_each_window_is_its_own_request_with_its_own_tokens(self):
        calls, _, _ = run_with_fake_fetch([PAGE1, PAGE2, PAGE1, PAGE2], flags=TWO_WINDOWS)
        window = {"verb": ["ListRecords"], "metadataPrefix": ["arXiv"], "set": ["physics:astro-ph:EP"]}
        next_page = {"verb": ["ListRecords"], "resumptionToken": ["page2token"]}
        self.assertEqual(calls, [
            {**window, "from": ["2015-01-01"], "until": ["2020-12-31"]}, next_page,
            {**window, "from": ["2021-01-01"], "until": ["2026-12-20"]}, next_page,
        ])

    def test_the_delay_stands_between_pages_windows_and_sets(self):
        calls, sleeps, _ = run_with_fake_fetch([PAGE1, PAGE2, NO_RECORDS, NO_RECORDS, NO_RECORDS],
                                               ["physics:astro-ph:EP", "physics:physics:ao-ph"], TWO_WINDOWS)
        self.assertEqual([call.get("set") for call in calls],
                         [["physics:astro-ph:EP"], None, ["physics:astro-ph:EP"],
                          ["physics:physics:ao-ph"], ["physics:physics:ao-ph"]])
        self.assertEqual(sleeps, [3, 3, 3, 3])

    def test_a_record_in_two_windows_is_kept_once(self):
        changed_page = PAGE1.replace(b"A storm title", b"A later copy")
        calls, _, rows = run_with_fake_fetch([PAGE1, PAGE2, changed_page, PAGE2], flags=TWO_WINDOWS)
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(rows), 4)
        self.assertEqual(by_id(rows, "2401.00001")["title"], "A storm title")

    def test_a_stop_names_the_set_the_window_and_the_token(self):
        refused = b"<broken"
        for answers, token in (([NO_RECORDS, refused], "initial"), ([NO_RECORDS, PAGE1, refused], "page2token"),
                               ([NO_RECORDS, PAGE1, PAGE1], "page2token")):
            with self.subTest(answers=len(answers), token=token):
                _, _, message, published = run_until_stopped(answers, TWO_WINDOWS)
                self.assertRegex(message, f"physics:astro-ph:EP.*2021-01-01.*2026-12-20.*{token}")
                self.assertFalse(published)

    def test_the_page_cap_counts_all_windows_of_a_set(self):
        with patch("harvest.MAX_PAGES", 3):
            calls, _, message, _ = run_until_stopped([PAGE1, PAGE2, PAGE1], TWO_WINDOWS)
        self.assertEqual(len(calls), 3)
        self.assertRegex(message, "2021-01-01.*page2token.*more than 3 pages")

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

    def test_429_waits_like_503(self):
        busy = HTTPError("", 429, "", {"Retry-After": "20"}, None)
        _, sleeps, _ = run_with_fake_fetch([busy, PAGE1, PAGE2])
        self.assertEqual(sleeps, [20, 3])

    def test_a_busy_answer_that_names_no_wait_is_waited_out_at_the_full_length(self):
        for status in (429, 503):
            for headers in ({}, {"Retry-After": "soon"}, {"Retry-After": "0"},
                            {"Retry-After": http_date(timedelta(hours=-1))}):
                with self.subTest(status=status, headers=headers):
                    calls, sleeps, _ = run_with_fake_fetch([busy_answer(status, headers), PAGE1, PAGE2])
                    self.assertEqual(sleeps, [MAX_RETRY_AFTER_S, 3])
                    self.assertEqual(calls[0], calls[1])

    def test_busy_answers_that_name_no_wait_count_as_busy(self):
        for status in (429, 503):
            with self.subTest(status=status):
                calls, sleeps, message, _ = run_until_stopped([busy_answer(status, {})] * 50)
                self.assertEqual(len(calls), MAX_BUSY_RETRIES + 1)
                self.assertEqual(sleeps, [MAX_RETRY_AFTER_S] * MAX_BUSY_RETRIES)
                self.assertRegex(message, "physics:astro-ph:EP.*initial.*oaipmh.arxiv.org is still busy "
                                          f".HTTP {status}.*run again later")

    def test_a_retry_after_longer_than_the_limit_stops_the_run_and_is_named(self):
        tomorrow = http_date(timedelta(days=1))
        for status in (429, 503):
            for asked, named in (("601", "601 s"), ("9" * 30, "9" * 30), (tomorrow, tomorrow)):
                with self.subTest(status=status, asked=asked):
                    calls, sleeps, message, published = run_until_stopped(
                        [PAGE1, busy_answer(status, {"Retry-After": asked})])
                    self.assertEqual((len(calls), sleeps, published), (2, [3], False))
                    self.assertRegex(message, "physics:astro-ph:EP.*page2token.*oaipmh.arxiv.org")
                    self.assertIn(f"HTTP {status}", message)
                    self.assertIn(named, message)

    def test_the_longest_retry_after_within_the_limit_is_waited_out(self):
        for status in (429, 503):
            with self.subTest(status=status):
                busy = busy_answer(status, {"Retry-After": str(MAX_RETRY_AFTER_S)})
                _, sleeps, _ = run_with_fake_fetch([busy, PAGE1, PAGE2])
                self.assertEqual(sleeps, [MAX_RETRY_AFTER_S, 3])

    def test_a_server_that_stays_busy_ends_the_run_with_set_and_token(self):
        calls, sleeps = [], []
        busy = [HTTPError("", 503, "", {"Retry-After": "20"}, None) for _ in range(50)]
        for error in busy:
            self.addCleanup(error.close)  # the harvest closes only those it is given
        with tempfile.TemporaryDirectory() as root:
            config = test_config(["physics:astro-ph:EP"])
            args = parse_args(["--until", "2026-12-20", "--out", f"{root}/x.tsv"], config)
            with self.assertRaisesRegex(ValueError, "physics:astro-ph:EP.*initial"):
                harvest(config, args, fake_fetch(busy, calls), sleeps.append)
        self.assertEqual(len(calls), MAX_BUSY_RETRIES + 1)
        self.assertEqual(sleeps, [20] * MAX_BUSY_RETRIES)

    def test_an_ordinary_error_restarts_the_busy_count(self):
        busy = HTTPError("", 503, "", {"Retry-After": "20"}, None)
        broken = HTTPError("", 500, "", {}, None)
        responses = [busy] * MAX_BUSY_RETRIES + [broken, busy, PAGE1, PAGE2]
        _, sleeps, _ = run_with_fake_fetch(responses)
        self.assertEqual(sleeps, [20] * MAX_BUSY_RETRIES + [3, 20, 3])

    def test_the_configured_delay_stays_the_minimum_wait_on_a_busy_answer(self):
        config = test_config(["physics:astro-ph:EP"])
        for delay, headers, expected in ((900, {"Retry-After": "20"}, 900), (900, {}, 900),
                                         (30, {"Retry-After": "20"}, 30), (30, {}, MAX_RETRY_AFTER_S)):
            with self.subTest(delay=delay, headers=headers):
                config["delay_s"] = delay
                busy = HTTPError("", 503, "", headers, None)
                with tempfile.TemporaryDirectory() as root:
                    args = parse_args(["--until", "2026-12-20", "--out", f"{root}/x.tsv", *ONE_WINDOW],
                                      config)
                    sleeps = []
                    harvest(config, args, fake_fetch([busy, PAGE1, PAGE2], []), sleeps.append)
                self.assertEqual(sleeps, [expected, delay])

    def test_a_dropped_connection_is_retried_like_a_timeout(self):
        for drop in (http.client.IncompleteRead(b"par"), ConnectionResetError("reset"),
                     http.client.RemoteDisconnected("closed")):
            with self.subTest(drop=type(drop).__name__):
                calls, sleeps, rows = run_with_fake_fetch([drop, PAGE1, PAGE2])
                self.assertEqual(sleeps, [3, 3])
                self.assertEqual(len(rows), 4)

    def test_a_connection_that_keeps_dropping_reports_set_and_token(self):
        config = test_config(["physics:astro-ph:EP"])
        with tempfile.TemporaryDirectory() as root:
            args = parse_args(["--until", "2026-12-20", "--out", f"{root}/x.tsv"], config)
            fetch = fake_fetch([PAGE1] + [http.client.IncompleteRead(b"")] * 3, [])
            with self.assertRaisesRegex(ValueError, "physics:astro-ph:EP.*page2token"):
                harvest(config, args, fetch, lambda _: None)

    def test_a_server_with_endless_fresh_tokens_stops_at_the_page_cap(self):
        calls = []

        def endless(url):
            calls.append(url)
            return PAGE1.replace(b"page2token", f"token{len(calls)}".encode())

        config = test_config(["physics:astro-ph:EP"])
        with tempfile.TemporaryDirectory() as root, patch("harvest.MAX_PAGES", 5):
            args = parse_args(["--until", "2026-12-20", "--out", f"{root}/x.tsv"], config)
            with self.assertRaisesRegex(ValueError, "physics:astro-ph:EP.*token5.*page"):
                harvest(config, args, endless, lambda _: None)
        self.assertEqual(len(calls), 5)

    def test_the_page_cap_counts_each_set_on_its_own(self):
        with patch("harvest.MAX_PAGES", 2):
            _, _, rows = run_with_fake_fetch([PAGE1, PAGE2, PAGE1, PAGE2],
                                             ["physics:astro-ph:EP", "physics:physics:ao-ph"])
        self.assertEqual(len(rows), 4)

    def test_the_request_names_client_and_contact_and_allows_a_slow_first_page(self):
        config = test_config(["physics:astro-ph:EP"])
        with (tempfile.TemporaryDirectory() as root, patch("harvest.urlopen") as network,
              contextlib.redirect_stdout(io.StringIO())):
            network.return_value.__enter__.return_value.read.return_value = NO_RECORDS
            status = main(["--until", "2026-12-20", "--out", f"{root}/x.tsv",
                           "--sets", "physics:astro-ph:EP", *ONE_WINDOW], config)
        self.assertEqual(status, 0)
        request = network.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"),
                         "packsmith-harvest/0.1 (workshop@example.test)")
        self.assertGreater(network.call_args.kwargs["timeout"], 30)  # 30 s timed out live, 2026-12-17

    def test_private_profile_supplies_contact_and_defaults(self):
        with tempfile.TemporaryDirectory() as root:
            profile = Path(root) / "private.toml"
            profile.write_text((ROOT / "config.toml").read_text().replace(
                'contact = ""', 'contact = "team@example.test"'))
            args = parse_args(["--config", str(profile), "--until", "2026-12-20",
                               "--out", "x.tsv", "--tags", "weather"])
            self.assertEqual(args.harvest["contact"], "team@example.test")
            self.assertEqual(args.sets, test_config()["sets"])
            self.assertEqual(args.tags, ["weather"])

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
