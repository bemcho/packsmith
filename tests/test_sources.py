from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import tarfile
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from attempts import attempt_file
from harvest import COLUMNS, MAX_RETRY_AFTER_S, RETRIES, ServerBusy, write_tsv
from retraction import item_retraction, retraction
from sources import (
    BundleError, FullTextUnavailable, NoRedirect, SourceClient, TransportFailed, fetch_sources,
    html_article_text, input_mode, load_bundle, read_candidate_rows, resolve_licensed_version,
    save_bundle, source_bundle, source_config, sources_main, tarball_text, urlopen_fetch,
)
from wikidata import search as wikidata_search
from workshop_services import RUN_STOPPED

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
SOURCE = "2401.00001"
VERSION = SOURCE + "v2"
BY = "http://creativecommons.org/licenses/by/4.0/"
CC0 = "https://creativecommons.org/publicdomain/zero/1.0"
RESTRICTED = (
    "http://creativecommons.org/licenses/by-sa/4.0/",
    "http://creativecommons.org/licenses/by-nc-sa/4.0/",
    "http://creativecommons.org/licenses/by-nc-nd/4.0/",
    "http://arxiv.org/licenses/nonexclusive-distrib/1.0/",
    "https://example.test/licenses/by/4.0/",
    "https://creativecommons.org/licenses/by/9.9/",
    "https://creativecommons.org/licenses/by/4.0/?q=1",
    "",
)
CANDIDATE = {"id": "arxiv:" + SOURCE, "source_id": SOURCE, "title": "Synthetic title",
             "abstract": "The metadata abstract.", "datestamp": "2024-02-01"}
LOOKUP_DATE = "2026-12-20"
LONG_WAIT = {"Retry-After": "7200"}
CURATION_LOOK_UPS = {
    "Crossref": lambda fetch: retraction({"doi": "10.1234/planet.1"}, fetch, LOOKUP_DATE),
    "Wikidata search": lambda fetch: wikidata_search("trade winds", fetch),
    "Primer item, then Crossref": lambda fetch: item_retraction(
        {"source_id": "Q1", "doi": "10.1234/planet.1"}, fetch, LOOKUP_DATE),
}
HTML_URL = "https://arxiv.org/html/{}"
TEX_URL = "https://arxiv.org/e-print/{}"
OAI_ERROR_REPLY = (b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
                   b'<error code="idDoesNotExist"/></OAI-PMH>')
VERSION_BLOCK = re.compile(r"\s*<version version=.*?</version>", re.S)
NOT_FOUND = HTTPError("https://arxiv.org/", 404, "Not Found", {}, io.BytesIO())


def config():
    tables = tomllib.loads((ROOT / "config.toml").read_text())
    return dict(source_config(tables), contact="workshop@example.test")


CONFIG = config()


class FakeTransport:
    """Stands in for the network: replays replies in order and records urls and waits."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.urls = []
        self.delays = []

    def fetch(self, url):
        self.urls.append(url)
        if not self.replies:
            raise AssertionError(f"unexpected request {url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def sleep(self, seconds):
        self.delays.append(seconds)


def fixture_text(name):
    return (FIXTURES / name).read_text()


def make_tarball(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in members.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def tex_tarball():
    """The synthetic TeX archive, built here because a binary fixture cannot be stored."""
    sources = sorted((FIXTURES / "article_tex").glob("*.tex"))
    return make_tarball({path.name: path.read_bytes() for path in sources})


def fixture_bytes(name):
    return tex_tarball() if name == "article.tar.gz" else (FIXTURES / name).read_bytes()


def reply(name):
    return NOT_FOUND if name == "NOT_FOUND" else fixture_bytes(name)


def version_xml(label):
    return (f'<version version="{label}"><date>Thu, 1 Feb 2024 09:00:00 GMT</date>'
            "<size>125kb</size><source_type>D</source_type></version>")


def version_replies(source_id=SOURCE, history=("v1", "v2"), arxiv_datestamp="2024-02-01",
                    arxiv_licence=BY, raw_identifier=None, arxiv_identifier=None):
    """The arXivRaw then arXiv GetRecord fixtures, with the requested variations."""
    header = "<identifier>oai:arXiv.org:2401.00001</identifier>"
    raw = VERSION_BLOCK.sub("", fixture_text("arxivraw_getrecord.xml"))
    raw = raw.replace("<title>", "".join(map(version_xml, history)) + "<title>", 1)
    arxiv = fixture_text("arxiv_getrecord.xml")
    arxiv = arxiv.replace("<datestamp>2024-02-01</datestamp>", f"<datestamp>{arxiv_datestamp}</datestamp>")
    arxiv = arxiv.replace(f"<license>{BY}</license>", f"<license>{arxiv_licence}</license>")
    if raw_identifier:
        raw = raw.replace(header, f"<identifier>{raw_identifier}</identifier>")
    if arxiv_identifier:
        arxiv = arxiv.replace(header, f"<identifier>{arxiv_identifier}</identifier>")
    return [xml.replace(SOURCE, source_id).encode() for xml in (raw, arxiv)]


def licensed_candidate(version="", datestamp="2024-02-01", **extra):
    return dict(CANDIDATE, licence=BY, licensed_version=version, datestamp=datestamp,
                authors="Ada Example; Ben Sample", **extra)


def busy_answer(status, headers):
    return HTTPError("https://busy.example.test/", status, "busy", headers, io.BytesIO())


def stays_busy(status):
    """The answers after which a request is given up; `FakeTransport` refuses any further one."""
    return [busy_answer(status, {}) for _ in range(1 + RETRIES)]


def restricted_licence_candidates():
    return [dict(licensed_candidate(), licence=licence) for licence in RESTRICTED]


def version_lookup_urls(candidate):
    identifier = "oai%3AarXiv.org%3A" + candidate["source_id"]
    return [f"https://oaipmh.arxiv.org/oai?verb=GetRecord&identifier={identifier}&metadataPrefix={prefix}"
            for prefix in ("arXivRaw", "arXiv")]


def resolve(candidate, transport):
    return resolve_licensed_version(candidate, CONFIG, transport.fetch, transport.sleep)


def fetch_in_temp(candidate, transport):
    with TemporaryDirectory() as root:
        return fetch_sources(candidate, CONFIG, Path(root), transport.fetch, transport.sleep)


class SourceTests(unittest.TestCase):
    def test_release_requires_open_licence_and_confirmed_account_permission(self):
        release = {"url": "https://example.test/release", "licence_url": BY, "credit": "Synthetic",
                   "text": "Release marker", "verified_on": "2024-02-01"}
        approved = {"account_data_use_confirmed": True}
        with TemporaryDirectory() as root:
            candidate = dict(CANDIDATE, release=release)
            self.assertIsNone(source_bundle(candidate, {}, Path(root)).release)
            self.assertEqual(source_bundle(candidate, approved, Path(root)).release, release)
            for change in ({"licence_url": RESTRICTED[0]}, {"credit": ""}, {"verified_on": ""},
                           {"url": "file:///papers/release"}):
                candidate["release"] = dict(release, **change)
                self.assertIsNone(source_bundle(candidate, approved, Path(root)).release)

    def test_only_exact_eligible_licences_and_version_open_text(self):
        with TemporaryDirectory() as root:
            papers = Path(root)
            (papers / (VERSION + ".txt")).write_text("FULL TEXT SENTINEL")
            (papers / (SOURCE + "v1.txt")).write_text("WRONG VERSION SENTINEL")
            for licence in (BY, CC0, *RESTRICTED):
                candidate = dict(CANDIDATE, licence=licence, licensed_version=VERSION)
                bundle = source_bundle(candidate, {}, papers)
                eligible = licence in (BY, CC0)
                self.assertEqual(input_mode(candidate, {}), "full-text" if eligible else "abstract-bound")
                self.assertEqual(bundle.mode, "full-text" if eligible else "abstract-bound")
                self.assertIn(CANDIDATE["abstract"], bundle.metadata.values())
                self.assertEqual("FULL TEXT SENTINEL" in bundle.text, eligible)
                self.assertNotIn("WRONG VERSION SENTINEL", bundle.text)
                self.assertRegex(bundle.digest, r"^sha256:[0-9a-f]{64}$")
                self.assertEqual(bundle.digest, source_bundle(candidate, {}, papers).digest)

    def test_missing_wrong_version_or_disabled_text_falls_back_to_abstract(self):
        with TemporaryDirectory() as root:
            papers = Path(root)
            (papers / (SOURCE + "v1.txt")).write_text("WRONG VERSION")
            for version in (VERSION, "", "2401.00002v1", SOURCE + "v0", "../2401.00001v1"):
                candidate = dict(CANDIDATE, licence=BY, licensed_version=version)
                self.assertEqual(source_bundle(candidate, {}, papers).text, CANDIDATE["abstract"])
            candidate = dict(CANDIDATE, licence=BY, licensed_version=SOURCE + "v1")
            config = {"input": {"cc_by": "abstract-and-release"}}
            self.assertEqual(source_bundle(candidate, config, papers).mode, "abstract-bound")

    def test_cache_symlink_cannot_read_outside_papers(self):
        with TemporaryDirectory() as root:
            outside = Path(root) / "outside.txt"
            outside.write_text("NOT PERMITTED")
            papers = Path(root) / "papers"
            papers.mkdir()
            (papers / (VERSION + ".txt")).symlink_to(outside)
            candidate = dict(CANDIDATE, licence=BY, licensed_version=VERSION)
            self.assertEqual(source_bundle(candidate, {}, papers).text, CANDIDATE["abstract"])

    def test_serialized_bundle_identifies_the_source_and_licence(self):
        with TemporaryDirectory() as root:
            bundle = source_bundle(dict(CANDIDATE, licence=BY), {}, Path(root))
        data = json.loads(bundle.canonical_json())
        self.assertEqual(data["source_id"], SOURCE)
        self.assertEqual(data["metadata_licence"], "CC0-1.0 (metadata)")
        self.assertEqual(data["source_licence"], BY)
        self.assertNotIn("digest", data)

    def test_a_verified_version_names_the_bundle_even_when_only_the_abstract_is_used(self):
        with TemporaryDirectory() as root:
            bundle = source_bundle(dict(CANDIDATE, licence=BY, licensed_version=VERSION), {}, Path(root))
        self.assertEqual((bundle.mode, bundle.source_id), ("abstract-bound", VERSION))
        self.assertIn(VERSION, bundle.licence_evidence["fallback"])
        with TemporaryDirectory() as root:
            restricted = source_bundle(dict(CANDIDATE, licence=RESTRICTED[0]), {}, Path(root))
        self.assertEqual(restricted.source_id, SOURCE)
        self.assertIn("does not permit full text", restricted.licence_evidence["fallback"])

    def test_a_saved_bundle_reloads_and_a_missing_or_altered_one_is_refused(self):
        with TemporaryDirectory() as root:
            bundles = Path(root) / "bundles"
            bundle = source_bundle(dict(CANDIDATE, licence=BY), {}, Path(root))
            path = save_bundle(bundles, bundle)
            self.assertEqual(path.name, bundle.digest + ".json")
            self.assertEqual(load_bundle(bundles, bundle.digest), bundle)
            path.write_text(path.read_text().replace("Synthetic", "Altered"))
            for digest in (bundle.digest, "sha256:" + "0" * 64, "../outside", "sha256:xyz"):
                with self.subTest(digest=digest[:12]), self.assertRaises(BundleError):
                    load_bundle(bundles, digest)


class FetchSources(unittest.TestCase):
    def fetch_logged(self, candidate, transport):
        with self.assertLogs("sources", level="INFO") as logs:
            bundle = fetch_in_temp(candidate, transport)
        return bundle, "\n".join(logs.output)

    def test_resolve_latest_version_and_verify_datestamp(self):
        c = licensed_candidate()
        transport = FakeTransport(version_replies())
        self.assertEqual(resolve(c, transport), VERSION)
        self.assertEqual(transport.urls, version_lookup_urls(c))
        self.assertEqual(len(transport.delays), 1)
        self.assertTrue(all(t >= 3 for t in transport.delays))
        # v10 is newer than v2 even when the history is out of order.
        self.assertEqual(resolve(c, FakeTransport(version_replies(history=["v10", "v2"]))), SOURCE + "v10")
        cc0 = dict(c, licence=CC0)
        self.assertEqual(resolve(cc0, FakeTransport(version_replies(arxiv_licence=CC0))), VERSION)

    def test_missing_version_history_stays_abstract_bound(self):
        c = licensed_candidate()
        transport = FakeTransport(version_replies(history=[]))
        bundle, log = self.fetch_logged(c, transport)
        self.assertEqual(bundle.mode, "abstract-bound")
        self.assertEqual(c["licensed_version"], "")
        self.assertEqual(bundle.licence_evidence["licensed_version"], "")
        self.assertIn("version history missing", log)
        self.assertEqual(transport.urls[0], version_lookup_urls(c)[0])
        self.assertTrue(all("verb=GetRecord" in url for url in transport.urls))

    def test_changed_arxiv_datestamp_stays_abstract_bound(self):
        c = licensed_candidate()
        transport = FakeTransport(version_replies(arxiv_datestamp="2024-02-02"))
        bundle, log = self.fetch_logged(c, transport)
        self.assertEqual(bundle.mode, "abstract-bound")
        self.assertEqual(c["licensed_version"], "")
        self.assertEqual(bundle.licence_evidence["licensed_version"], "")
        self.assertIn("arXiv datestamp is 2024-02-02, harvested 2024-02-01", log)
        self.assertEqual(transport.urls, version_lookup_urls(c))

    def test_records_that_cannot_be_verified_resolve_to_nothing_with_a_reason(self):
        other = "oai:arXiv.org:2401.99999"
        cases = (
            ("changed licence", licensed_candidate(),
             version_replies(arxiv_licence="http://creativecommons.org/licenses/by-nc/4.0/"), "licence differs"),
            ("missing datestamp", licensed_candidate(datestamp=""), [], "datestamp missing"),
            ("raw reply names another record", licensed_candidate(),
             version_replies(raw_identifier=other), "another record"),
            ("arXiv reply names another record", licensed_candidate(),
             version_replies(arxiv_identifier=other), "another record"),
            ("malformed version label", licensed_candidate(),
             version_replies(history=["v1", "vX"]), "malformed version label"),
            ("repeated version", licensed_candidate(),
             version_replies(history=["v2", "v2"]), "ambiguous"),
            ("OAI error", licensed_candidate(), [OAI_ERROR_REPLY], "OAI error idDoesNotExist"),
            ("not XML", licensed_candidate(), [b"<broken"], "malformed OAI XML"),
        )
        for name, candidate, replies, reason in cases:
            with self.subTest(name), self.assertLogs("sources", "WARNING") as logs:
                self.assertEqual(resolve(candidate, FakeTransport(replies)), "")
            self.assertIn(reason, "\n".join(logs.output))

    def test_transport_errors_are_retried_twice_at_the_spacing_and_busy_answers_wait_longer(self):
        c = licensed_candidate()
        transport = FakeTransport([URLError("down")] * 3)
        with self.assertLogs("sources", "WARNING") as logs:
            self.assertEqual(resolve(c, transport), "")
        self.assertEqual(transport.urls, version_lookup_urls(c)[:1] * 3)
        self.assertEqual(len(transport.delays), 2)
        self.assertTrue(all(t >= 3 for t in transport.delays))
        self.assertIn("lookup failed", "\n".join(logs.output))
        busy = HTTPError(version_lookup_urls(c)[0], 503, "busy", {"Retry-After": "20"}, io.BytesIO())
        transport = FakeTransport([busy] + version_replies())
        self.assertEqual(resolve(c, transport), VERSION)
        self.assertEqual(transport.delays, [20, 3])

    def test_a_busy_answer_that_names_no_wait_is_waited_out_at_the_full_length(self):
        c = licensed_candidate()
        for status in (429, 503):
            with self.subTest(status=status):
                transport = FakeTransport([busy_answer(status, {})] + version_replies())
                self.assertEqual(resolve(c, transport), VERSION)
                self.assertEqual(transport.delays, [MAX_RETRY_AFTER_S, 3])

    def test_a_retry_after_longer_than_the_limit_stops_instead_of_trying_the_next_route(self):
        c = licensed_candidate()
        for status in (429, 503):
            for answered in (0, 1, 2):  # the version look-ups and the HTML route
                with self.subTest(status=status, answered=answered):
                    transport = FakeTransport(version_replies()[:answered] + [busy_answer(status, LONG_WAIT)])
                    with self.assertRaisesRegex(ServerBusy, "Retry-After: 7200"):
                        fetch_in_temp(c, transport)
                    self.assertEqual(len(transport.urls), answered + 1)
                    self.assertTrue(all(t == 3 for t in transport.delays))

    def test_the_curation_look_ups_stop_at_a_retry_after_longer_than_the_limit(self):
        """`curate.py` and `primers.py` stop on these errors and judge nothing."""
        for status in (429, 503):
            for name, look_up in CURATION_LOOK_UPS.items():
                with self.subTest(status=status, look_up=name):
                    transport = FakeTransport([busy_answer(status, LONG_WAIT)])
                    self.assert_run_stops(look_up, transport, "Retry-After: 7200")
                    self.assertEqual((len(transport.urls), transport.delays), (1, []))

    def test_the_curation_look_ups_stop_at_a_server_that_stays_busy(self):
        for status in (429, 503):
            for name, look_up in CURATION_LOOK_UPS.items():
                with self.subTest(status=status, look_up=name):
                    transport = FakeTransport(stays_busy(status))
                    self.assert_run_stops(look_up, transport, "busy.example.test is still busy")
                    self.assertEqual(len(transport.urls), 1 + RETRIES)
                    self.assertEqual(transport.delays, [MAX_RETRY_AFTER_S] * RETRIES)

    def assert_run_stops(self, look_up, transport, reason):
        client = SourceClient(transport.fetch, transport.sleep, 3)
        with self.assertRaisesRegex(ServerBusy, reason) as stopped:
            look_up(client.get)
        self.assertIsInstance(stopped.exception, RUN_STOPPED)

    def test_a_server_that_stays_busy_stops_instead_of_trying_the_next_route(self):
        c = licensed_candidate()
        for status in (429, 503):
            for answered in (0, 1, 2):  # the version look-ups and the HTML route
                with self.subTest(status=status, answered=answered):
                    transport = FakeTransport(version_replies()[:answered] + stays_busy(status))
                    with self.assertRaisesRegex(ServerBusy, f"still busy .HTTP {status}.*run again later"):
                        fetch_in_temp(c, transport)
                    self.assertEqual(len(transport.urls), answered + 1 + RETRIES)
                    self.assertEqual(transport.delays, [3] * answered + [MAX_RETRY_AFTER_S] * RETRIES)

    def test_the_last_answer_to_a_request_decides_whether_the_run_stops(self):
        down = URLError("down")
        for replies, expected in (([down, down, busy_answer(429, {})], ServerBusy),
                                  ([*stays_busy(429)[:RETRIES], down], TransportFailed)):
            with self.subTest(expected=expected.__name__):
                transport = FakeTransport(replies)
                with self.assertRaises(expected):
                    SourceClient(transport.fetch, transport.sleep, 3).get("https://busy.example.test/")
                self.assertEqual(transport.replies, [])

    def test_html_then_tex_then_abstract(self):
        c = licensed_candidate()
        routes = json.loads(fixture_text("source_routes.json"))
        for route in routes["routes"]:
            with self.subTest(route=route["name"]):
                transport = FakeTransport(version_replies() + [reply(name) for name in route["replies"]])
                bundle, log = self.fetch_logged(dict(c), transport)
                urls = [routes[key].format(version=VERSION) for key in route["requests"]]
                self.assertEqual((bundle.mode, transport.urls), (route["mode"], version_lookup_urls(c) + urls))
                self.assertEqual(len(transport.delays), len(transport.urls) - 1)
                self.assertTrue(all(t >= 3 for t in transport.delays))
                self.assertEqual(bundle.source_id, VERSION)
                full = route["mode"] == "full-text"
                self.assertIn("FINDING MARKER" if full else c["abstract"], bundle.text)
                self.assertEqual("no eligible full text" in log, not full)

    def test_journal_licence_is_not_inferred(self):
        c = licensed_candidate(doi="10.0000/fake", journal_licence="all rights reserved")
        transport = FakeTransport(version_replies() + [fixture_bytes("article.html")])
        bundle, _ = self.fetch_logged(c, transport)
        self.assertEqual(transport.urls, version_lookup_urls(c) + [HTML_URL.format(VERSION)])
        self.assertEqual(bundle.mode, "full-text")
        for restricted in restricted_licence_candidates():
            with self.subTest(licence=restricted["licence"]):
                transport = FakeTransport([])
                with self.assertLogs("sources", "WARNING"):
                    bundle = fetch_in_temp(restricted, transport)
                self.assertEqual(bundle.mode, "abstract-bound")
                self.assertEqual(transport.urls, [])

    def test_a_redirect_is_refused_without_retry_and_the_next_route_is_tried(self):
        c = licensed_candidate()
        html, tex = HTML_URL.format(VERSION), TEX_URL.format(VERSION)
        moved = HTTPError(html, 302, "Found", {"Location": HTML_URL.format(SOURCE + "v1")}, io.BytesIO())
        transport = FakeTransport(version_replies() + [moved, fixture_bytes("article.tar.gz")])
        bundle, _ = self.fetch_logged(c, transport)
        self.assertEqual((bundle.mode, transport.urls), ("full-text", version_lookup_urls(c) + [html, tex]))
        transport = FakeTransport(version_replies() + [moved, moved])
        bundle, log = self.fetch_logged(c, transport)
        self.assertEqual((bundle.mode, transport.urls), ("abstract-bound", version_lookup_urls(c) + [html, tex]))
        self.assertIn("redirect refused", log)
        request = Request(html)
        self.assertIsNone(NoRedirect().redirect_request(request, None, 302, "Found", {}, HTML_URL.format("x")))

    def test_malformed_html_and_tex_fall_back_to_the_abstract(self):
        c = licensed_candidate()
        document = b"\\begin{document}Text\\end{document}"
        for name, tex in (("not an archive", b"not a tar archive"),
                          ("no main file", make_tarball({"notes.tex": b"just notes"})),
                          ("two main files", make_tarball({"a.tex": document, "b.tex": document}))):
            with self.subTest(tex=name):
                transport = FakeTransport(version_replies() + [b"<html><nav>menu</nav></html>", tex])
                bundle, log = self.fetch_logged(c, transport)
                self.assertEqual(bundle.mode, "abstract-bound")
                self.assertIn("no eligible full text", log)
                self.assertIn("html: HTML has no article text", log)

    def test_html_text_comes_from_the_article_only(self):
        text = html_article_text(fixture_bytes("article.html"))
        for kept in ("FINDING MARKER", "1 Observations", "2 Limits", "[math]"):
            self.assertIn(kept, text)
        for dropped in ("NAVIGATION MARKER", "FOOTER MARKER", "SCRIPT_MARKER", "mathrm", "color: red"):
            self.assertNotIn(dropped, text)
        with self.assertRaises(FullTextUnavailable):
            html_article_text(b"\xff\xfe")

    def test_tex_text_inlines_inputs_and_drops_markup_comments_and_formulas(self):
        text = tarball_text(fixture_bytes("article.tar.gz"))
        for kept in ("FINDING MARKER", "Observations", "Limits", "suggestion", "wind shifted by [math]"):
            self.assertIn(kept, text)
        for dropped in ("COMMENT MARKER", "alpha", "\\", "$", "example"):
            self.assertNotIn(dropped, text)

    def test_full_text_is_cached_for_the_exact_version_with_its_manifest(self):
        c = licensed_candidate()
        transport = FakeTransport(version_replies() + [fixture_bytes("article.html")])
        with TemporaryDirectory() as root, patch("sources.lookup_date", return_value=LOOKUP_DATE):
            papers = Path(root)
            with self.assertLogs("sources", "INFO"):
                bundle = fetch_sources(c, CONFIG, papers, transport.fetch, transport.sleep)
            self.assertEqual(sorted(path.name for path in papers.iterdir()),
                             [VERSION + ".manifest.json", VERSION + ".txt"])
            manifest = json.loads((papers / (VERSION + ".manifest.json")).read_text())
            verification = {"version": VERSION, "record_identifier": "oai:arXiv.org:" + SOURCE,
                            "datestamp": "2024-02-01", "licence": BY, "looked_up_on": LOOKUP_DATE}
            self.assertEqual(manifest["verification"], verification)
            self.assertEqual((manifest["route"], manifest["source_url"], manifest["licence_url"]),
                             ("html", HTML_URL.format(VERSION), BY))
            self.assertEqual(bundle.licence_evidence["verification"], verification)
            # Drafting rebuilds the bundle from the cache; it must be the bundle prepared here.
            self.assertEqual(source_bundle(dict(c, licensed_version=VERSION), CONFIG, papers), bundle)
            (papers / (VERSION + ".txt")).write_text("TAMPERED")
            tampered = source_bundle(dict(c, licensed_version=VERSION), CONFIG, papers)
            self.assertEqual(tampered.mode, "abstract-bound")
            self.assertIn("does not match", tampered.licence_evidence["fallback"])

    def test_no_restricted_cache_file_is_read(self):
        c = dict(licensed_candidate(version=VERSION), licence=RESTRICTED[0])
        with TemporaryDirectory() as root:
            papers = Path(root)
            (papers / (VERSION + ".txt")).write_text("RESTRICTED TEXT")
            transport = FakeTransport([])
            with (patch.object(Path, "read_text", side_effect=AssertionError("read")),
                  patch.object(Path, "read_bytes", side_effect=AssertionError("read")),
                  self.assertLogs("sources", "WARNING")):
                bundle = fetch_sources(c, CONFIG, papers, transport.fetch, transport.sleep)
        self.assertEqual(bundle.mode, "abstract-bound")
        self.assertNotIn("RESTRICTED TEXT", bundle.text)
        self.assertEqual(transport.urls, [])

    def test_the_generic_client_names_itself_and_the_team_contact(self):
        with patch("sources.build_opener") as build:
            opener = build.return_value
            opener.open.return_value.__enter__.return_value.read.return_value = b"body"
            body = urlopen_fetch(CONFIG)(HTML_URL.format(VERSION))
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "packsmith-harvest/0.1 (workshop@example.test)")
        self.assertEqual(body, b"body")
        with self.assertRaisesRegex(ValueError, "contact"):
            urlopen_fetch(dict(CONFIG, contact=" "))


def tsv_row(source_id, **changes):
    row = dict.fromkeys(COLUMNS, "")
    row.update(id="arxiv:" + source_id, source="arXiv", source_id=source_id, title="Synthetic title",
               authors="Ada Example", author_count="1", year="2024", datestamp="2024-02-01",
               licence=BY, abstract="The metadata abstract.", shortlist="weather")
    return dict(row, **changes)


def run_cli(argv, transport, config=CONFIG):
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        status = sources_main(argv, config, transport.fetch, transport.sleep)
    return status, out.getvalue(), err.getvalue()


class SourcesCli(unittest.TestCase):
    def test_summary_counts_the_routes_and_the_versions_reach_the_table(self):
        routes = json.loads(fixture_text("source_routes.json"))["routes"]   # html, tex, fallback
        ids = ["2401.00001", "2401.00002", "2401.00003"]
        replies = []
        for source_id, route in zip(ids, routes):
            replies += version_replies(source_id=source_id) + [reply(name) for name in route["replies"]]
        with TemporaryDirectory() as root:
            root = Path(root)
            table = root / "pla.tsv"
            rows = [tsv_row(source_id) for source_id in ids]
            rows += [tsv_row("2401.00004", shortlist=""), tsv_row("2401.00005")]
            write_tsv(rows, table)
            (root / "drafts").mkdir()
            attempt_file(root / "drafts", "arxiv:2401.00005", 1).write_text("{}")
            transport = FakeTransport(replies)
            with self.assertLogs("sources", "WARNING") as logs:
                status, out, _ = run_cli(["--candidates", str(table), "--root", str(root)], transport)
            self.assertEqual((status, out.strip()), (0, "sources: 2 full-text, 1 abstract-bound, 0 failed"))
            self.assertIn("arXiv:2401.00003: abstract-bound (no eligible full text", "\n".join(logs.output))
            self.assertEqual(len(transport.urls), 11)
            self.assertFalse(any("2401.00004" in url or "2401.00005" in url for url in transport.urls))
            self.assertEqual(len(transport.delays), len(transport.urls) - 1)
            self.assertTrue(all(t >= 3 for t in transport.delays))
            after = read_candidate_rows(table)
            self.assertEqual({row["source_id"]: row["licensed_version"] for row in after},
                             {"2401.00001": "2401.00001v2", "2401.00002": "2401.00002v2",
                              "2401.00003": "2401.00003v2", "2401.00004": "", "2401.00005": ""})
            self.assertEqual([dict(row, licensed_version="") for row in after], rows)
            self.assertEqual(sorted(path.name for path in (root / "papers").iterdir()),
                             ["2401.00001v2.manifest.json", "2401.00001v2.txt",
                              "2401.00002v2.manifest.json", "2401.00002v2.txt"])

    def test_a_retry_after_longer_than_the_limit_stops_the_run_and_keeps_the_resolved_versions(self):
        ids = ["2401.00001", "2401.00002", "2401.00003"]
        article = fixture_bytes("article.html")
        for status in (429, 503):
            with self.subTest(status=status), TemporaryDirectory() as root:
                table = Path(root) / "pla.tsv"
                write_tsv([tsv_row(source_id) for source_id in ids], table)
                transport = FakeTransport(version_replies() + [article, busy_answer(status, LONG_WAIT)])
                code, out, err = run_cli(["--candidates", str(table), "--root", root], transport)
                self.assertEqual((code, out), (2, ""))
                self.assertIn(f"busy.example.test answered HTTP {status} with Retry-After: 7200", err)
                self.assertEqual(len(transport.urls), 4)
                self.assertEqual([row["licensed_version"] for row in read_candidate_rows(table)],
                                 [VERSION, "", ""])
                self.assertTrue((Path(root) / "papers" / f"{VERSION}.txt").exists())

    def test_a_server_that_stays_busy_stops_the_run_and_keeps_every_resolved_version(self):
        earlier = "2401.00002v7"
        rows = [tsv_row(SOURCE), tsv_row("2401.00002", licensed_version=earlier), tsv_row("2401.00003")]
        for status in (429, 503):
            with self.subTest(status=status), TemporaryDirectory() as root:
                table = Path(root) / "pla.tsv"
                write_tsv(rows, table)
                transport = FakeTransport(version_replies() + [fixture_bytes("article.html"), *stays_busy(status)])
                code, out, err = run_cli(["--candidates", str(table), "--root", root], transport)
                self.assertEqual((code, out), (2, ""))
                self.assertRegex(err, f"busy.example.test is still busy .HTTP {status}.*run again later")
                self.assertEqual(len(transport.urls), 3 + 1 + RETRIES)
                self.assertEqual([row["licensed_version"] for row in read_candidate_rows(table)],
                                 [VERSION, earlier, ""])

    def test_a_stop_before_the_first_source_leaves_the_table_as_it_was(self):
        with TemporaryDirectory() as root:
            table = Path(root) / "pla.tsv"
            write_tsv([tsv_row(SOURCE, licensed_version=VERSION)], table)
            before = table.read_bytes()
            code, _, _ = run_cli(["--candidates", str(table), "--root", root],
                                 FakeTransport([busy_answer(429, LONG_WAIT)]))
            self.assertEqual((code, table.read_bytes()), (2, before))

    def test_a_record_without_an_abstract_is_a_pre_check_failure_and_makes_no_request(self):
        with TemporaryDirectory() as root:
            table = Path(root) / "pla.tsv"
            write_tsv([tsv_row(SOURCE, abstract="")], table)
            transport = FakeTransport([])
            with self.assertLogs("sources", "ERROR") as logs:
                status, out, _ = run_cli(["--candidates", str(table), "--root", root], transport)
            self.assertEqual((status, out.strip()), (1, "sources: 0 full-text, 0 abstract-bound, 1 failed"))
            self.assertEqual(transport.urls, [])
            self.assertIn("arxiv:2401.00001: pre-check failure", "\n".join(logs.output))

    def test_an_unusable_table_or_missing_contact_stops_the_run_before_any_request(self):
        with TemporaryDirectory() as root:
            table = Path(root) / "pla.tsv"
            table.write_text("id\tshortlist\narxiv:1\tweather\n")
            transport = FakeTransport([])
            status, _, err = run_cli(["--candidates", str(table), "--root", root], transport)
            self.assertEqual(status, 2)
            self.assertIn("not a candidate table", err)
            write_tsv([tsv_row(SOURCE)], table)
            with redirect_stderr(io.StringIO()) as err:
                status = sources_main(["--candidates", str(table), "--root", root], dict(CONFIG, contact=""))
            self.assertEqual(status, 2)
            self.assertIn("contact", err.getvalue())
        self.assertEqual(transport.urls, [])


if __name__ == "__main__":
    unittest.main()
