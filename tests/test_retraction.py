import copy
from http.client import HTTPException
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import URLError

import retraction
from retraction import (
    DISAGREEMENT, FETCH_FAILED, INCOMPLETE, INVALID_ARXIV_RECORD, INVALID_DOI, MALFORMED,
    NO_RECORD, NOT_HELD, OTHER_WORK, UNSAFE, WITHHELD, is_date, normalize_doi, updates_url, works_url,
)
from sources import NotFound, TransportFailed
from tests.primer_support import BELL, SPARE_BELL, FakeWeb

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests/fixtures/retraction_cases.json").read_text(encoding="utf-8"))
DOI = FIXTURE["doi"]
CANDIDATES = FIXTURE["candidates"]
SHAPES = FIXTURE["shapes"]
TODAY = "2026-12-13"
CROSSREF = "https://api.crossref.org/"
SENTINEL = "sentinel-retraction-key/test+42"
KEY_SHAPED = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123"


def notice_doi(index, doi=DOI):
    return f"{doi}.n{index}"


def listed_update(kind, target=None):
    return {**SHAPES["update_entry"], "type": kind, "label": kind, "DOI": target}


def work_reply(kinds, listed=False, doi=DOI, notice_dois=None):
    body = copy.deepcopy(SHAPES["work"])
    body["message"]["DOI"] = doi
    if kinds or listed:
        body["message"]["updated-by"] = [
            listed_update(kind, (notice_dois or {}).get(index, notice_doi(index)))
            for index, kind in enumerate(kinds)]
    return body


def updates_reply(kinds, notice_dois=None):
    body = copy.deepcopy(SHAPES["updates"])
    body["message"]["items"] = [
        {"DOI": (notice_dois or {}).get(index, notice_doi(index)), "type": "journal-article",
         "update-to": [listed_update(kind, DOI)]} for index, kind in enumerate(kinds)]
    body["message"]["total-results"] = len(kinds)
    return body


def reverse_fault(name):
    body = updates_reply(["correction"])
    if name == "status":
        body["status"] = "failed"
    elif name == "incomplete":
        body["message"]["total-results"] = 2
    elif name == "unrelated_item":
        body["message"]["items"][0]["update-to"][0]["DOI"] = "10.9999/another.work"
    return body


def forward_fault(name):
    if name == "other_doi":
        return work_reply([], doi="10.9999/another.work")
    body = work_reply(["retraction"])
    body["message"]["updated-by"][0]["type"] = "retraction; drop everything"
    return body


def transport_fault():
    raise URLError("connection refused")


def not_json():
    return b"<html>busy</html>"


class FakeCrossref:
    """A fetch transport that answers the two Crossref views of one case and records each URL."""

    def __init__(self, case, doi=DOI, notice_dois=None):
        self.case = FIXTURE["cases"][case] if isinstance(case, str) else case
        self.doi = doi
        self.notice_dois = notice_dois
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if url == works_url(self.doi):
            return self.answer(self.case["forward"], self.forward_body)
        if url == updates_url(self.doi):
            return self.answer(self.case["reverse"], self.reverse_body)
        raise AssertionError(f"unexpected URL {url}")

    def forward_body(self, kinds):
        return work_reply(kinds, self.case.get("forward_lists_updated_by", False),
                          notice_dois=self.notice_dois)

    def reverse_body(self, kinds):
        return updates_reply(kinds, self.notice_dois)

    def answer(self, spec, build):
        if isinstance(spec, list):
            return json.dumps(build(spec)).encode("utf-8")
        fault = spec["fault"]
        if fault == "transport":
            return transport_fault()
        if fault == "not_json":
            return not_json()
        body = reverse_fault(fault) if fault in ("status", "incomplete", "unrelated_item") \
            else forward_fault(fault)
        return json.dumps(body).encode("utf-8")

    def crossref_urls(self):
        return [url for url in self.urls if url.startswith(CROSSREF)]


def look_up(candidate, case="clean", **kwargs):
    fetch = FakeCrossref(case, **kwargs)
    return retraction.retraction(dict(CANDIDATES[candidate]), fetch, TODAY), fetch


def notice(kind, index=0):
    return f"{kind}:{notice_doi(index)}"


class Retraction(unittest.TestCase):
    def test_clean_lookup_is_dated_and_uses_both_crossref_views(self):
        for case in ("clean", "clean_empty_list"):
            result, fetch = look_up("arxiv_with_doi", case)
            self.assertEqual((result.clean, result.date, result.notices, result.error),
                             (True, TODAY, (), None))
            self.assertEqual(fetch.urls, [
                "https://api.crossref.org/works/10.1234/planet.1",
                "https://api.crossref.org/works?filter=updates%3A10.1234%2Fplanet.1&rows=100"])
            self.assertEqual(result.evidence, (
                "arxiv:2401.00001:withdrawn=no", "crossref:works/10.1234/planet.1",
                "crossref:works?filter=updates:10.1234/planet.1"))
            self.assertEqual(result.to_dict(), {
                "clean": True, "date": TODAY, "notices": [], "error": None,
                "evidence": list(result.evidence)})

    def test_adverse_and_disagreement(self):
        expected = {
            "correction": ((notice("correction"),), None),
            "concern": ((notice("expression_of_concern"),), None),
            "retraction": ((notice("retraction"),), None),
            "withdrawal": ((notice("withdrawal"),), None),
            "styled_alike": ((notice("expression_of_concern"),), None),
            "other_notice": ((notice("addendum"),), None),
            "disagree_missing": ((notice("retraction"),), DISAGREEMENT),
            "disagree_extra": ((notice("correction"),), DISAGREEMENT),
            "disagree_type": ((notice("correction"), notice("retraction")), DISAGREEMENT),
            "fetch_failed": ((), FETCH_FAILED),
            "forward_failed": ((), FETCH_FAILED),
            "both_failed": ((), FETCH_FAILED),
            "not_json": ((), MALFORMED),
            "status_failed": ((), MALFORMED),
            "wrong_work": ((), OTHER_WORK),
            "incomplete": ((notice("correction"),), INCOMPLETE),
            "unrelated_item": ((), OTHER_WORK),
            "bad_notice_type": ((), MALFORMED),
        }
        self.assertEqual(set(expected), set(FIXTURE["cases"]) - {"clean", "clean_empty_list"})
        for case, (notices, error) in expected.items():
            with self.subTest(case):
                result, fetch = look_up("arxiv_with_doi", case)
                self.assertFalse(result.clean)
                self.assertIsNone(result.date)
                self.assertEqual((result.notices, result.error), (notices, error))
                self.assertEqual(len(fetch.crossref_urls()), 2)

    def test_notice_styles_normalize_before_the_views_are_compared(self):
        result, _ = look_up("arxiv_with_doi", "styled_alike")
        self.assertEqual(result.notices, (notice("expression_of_concern"),))
        self.assertIsNone(result.error)  # agreeing notices reject without a disagreement
        self.assertEqual(normalize_doi("HTTPS://DOI.ORG/10.1234/Planet.1 "), DOI)
        self.assertIsNone(normalize_doi("planet.1"))
        self.assertIsNone(normalize_doi(None))

    def test_resolver_prefixed_upper_case_doi_agrees_with_crossref(self):
        candidate = dict(CANDIDATES["arxiv_with_doi"], doi="https://doi.org/10.1234/PLANET.1")
        fetch = FakeCrossref("clean")
        result = retraction.retraction(candidate, fetch, TODAY)
        self.assertTrue(result.clean)
        self.assertEqual(len(fetch.crossref_urls()), 2)

    def test_no_doi_uses_the_arxiv_flag_alone(self):
        def no_fetch(url):
            raise AssertionError("a record without a DOI must not call Crossref")

        clean = retraction.retraction(dict(CANDIDATES["arxiv_no_doi"]), no_fetch, TODAY)
        self.assertEqual((clean.clean, clean.date, clean.error), (True, TODAY, None))
        self.assertEqual(clean.evidence, ("arxiv:2401.00001:withdrawn=no",))
        withdrawn = retraction.retraction(dict(CANDIDATES["arxiv_withdrawn_no_doi"]), no_fetch, TODAY)
        self.assertEqual((withdrawn.clean, withdrawn.date, withdrawn.error), (False, None, None))
        self.assertEqual(withdrawn.notices, ("withdrawal:arxiv:2401.00001",))

    def test_a_withdrawn_arxiv_record_rejects_even_with_a_clean_doi(self):
        result, fetch = look_up("arxiv_withdrawn_with_doi", "clean")
        self.assertEqual((result.clean, result.date), (False, None))
        self.assertEqual(result.notices, ("withdrawal:arxiv:2401.00001",))
        self.assertEqual(len(fetch.crossref_urls()), 2)

    def test_unusable_records_are_not_clean(self):
        for name, reason in (("arxiv_flag_unreadable", INVALID_ARXIV_RECORD),
                             ("arxiv_bad_doi", INVALID_DOI), ("primer_no_record", NO_RECORD)):
            with self.subTest(name):
                result, fetch = look_up(name)
                self.assertEqual((result.clean, result.date, result.error), (False, None, reason))
                self.assertEqual(fetch.crossref_urls(), [])

    def test_primer_checks_the_source_or_venue_record_it_has(self):
        result, fetch = look_up("primer_with_doi")
        self.assertEqual((result.clean, result.date), (True, TODAY))
        self.assertEqual(result.evidence, ("crossref:works/10.1234/planet.1",
                                          "crossref:works?filter=updates:10.1234/planet.1"))
        self.assertEqual(len(fetch.crossref_urls()), 2)
        adverse, _ = look_up("primer_with_doi", "retraction")
        self.assertFalse(adverse.clean)

    def test_a_primer_without_a_doi_rests_on_its_wikidata_item(self):
        web = FakeWeb()
        candidate = {"source": "Wikidata", "source_id": BELL, "doi": ""}
        clean = retraction.item_retraction(candidate, web, TODAY)
        self.assertEqual((clean.clean, clean.date, clean.evidence), (True, TODAY, (f"wikidata:{BELL}",)))
        corrected = retraction.item_retraction(dict(candidate, source_id="Q9000052"), web, TODAY)
        self.assertEqual((corrected.clean, corrected.notices), (False, (f"correction:wikidata:{BELL}",)))
        self.assertFalse(corrected.unanswered)

    def test_a_primer_with_a_doi_needs_both_records_clean(self):
        web = FakeWeb()
        candidate = {"source": "Wikidata", "source_id": SPARE_BELL, "doi": DOI}
        clean = retraction.item_retraction(candidate, web, TODAY)
        self.assertEqual(clean.evidence, (f"wikidata:{SPARE_BELL}", f"crossref:works/{DOI}",
                                          f"crossref:works?filter=updates:{DOI}"))
        for host in ("wikidata.org", "crossref.org"):
            with self.subTest(host):
                web.down = lambda url: host in url
                result = retraction.item_retraction(candidate, web, TODAY)
                self.assertEqual((result.clean, result.date, result.unanswered), (False, None, True))

    def test_an_item_wikidata_does_not_hold_is_an_answer_and_not_an_outage(self):
        result = retraction.item_retraction({"source_id": "Q404", "doi": ""}, FakeWeb(), TODAY)
        self.assertEqual((result.clean, result.unanswered, result.error), (False, False, retraction.ITEM_NOT_HELD))

    def test_the_date_is_only_the_given_calendar_date(self):
        for bad in ("2026-13-01", "2026-02-30", "26-12-13", "2026-12-13T00:00", "", None, 20261213):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    retraction.retraction(dict(CANDIDATES["arxiv_no_doi"]), FakeCrossref("clean"), bad)
        self.assertTrue(is_date("2024-02-29"))
        self.assertFalse(is_date("2026-02-29"))

    def test_only_the_exact_written_form_is_a_date(self):
        # The rule is harvest.iso_date's: other ISO 8601 spellings that parse are still refused.
        for other_form in ("20261213", "2026-W50-6", "2026-12-13\n", " 2026-12-13", "2026-12-1"):
            with self.subTest(other_form):
                self.assertFalse(is_date(other_form))
        for not_text in (None, 20261213, b"2026-12-13"):
            with self.subTest(not_text):
                self.assertFalse(is_date(not_text))

    def test_failed_transports_are_failed_lookups_not_clean(self):
        for failure in (NotFound("HTTP 404"), TransportFailed("down"), HTTPException("closed"),
                        TimeoutError("slow"), URLError("dns")):
            with self.subTest(type(failure).__name__):
                def fetch(url, failure=failure):
                    raise failure

                result = retraction.retraction(dict(CANDIDATES["arxiv_with_doi"]), fetch, TODAY)
                self.assertEqual((result.clean, result.date, result.error), (False, None, FETCH_FAILED))

    def test_only_a_lookup_without_notice_or_usable_answer_is_unanswered(self):
        no_answer = {"fetch_failed", "forward_failed", "both_failed", "not_json", "status_failed",
                     "wrong_work", "unrelated_item", "bad_notice_type"}
        for case in FIXTURE["cases"]:
            with self.subTest(case):
                self.assertEqual(look_up("arxiv_with_doi", case)[0].unanswered, case in no_answer)
        for name in ("arxiv_flag_unreadable", "arxiv_bad_doi", "primer_no_record", "arxiv_no_doi"):
            with self.subTest(name):
                self.assertFalse(look_up(name)[0].unanswered)
        self.assertFalse(look_up("arxiv_withdrawn_with_doi", "both_failed")[0].unanswered)
        seen = {"forward": ["retraction"], "reverse": {"fault": "transport"}}
        result, _ = look_up("arxiv_with_doi", seen)
        self.assertEqual((result.unanswered, result.notices), (False, (notice("retraction"),)))

    def test_a_valid_notice_beside_an_unusable_entry_still_rejects(self):
        bad_entries = {"not an object": "busy", "no type": {"DOI": notice_doi(1)},
                       "no DOI": listed_update("correction")}
        for name, bad_entry in bad_entries.items():
            for position in (0, 1):
                with self.subTest(name, position=position):
                    work = work_reply(["retraction"])
                    work["message"]["updated-by"].insert(position, bad_entry)
                    self.assert_retraction_seen(work, updates_reply([]), MALFORMED)
        another_work = {"DOI": notice_doi(1), "update-to": [listed_update("correction", "10.9999/another.work")]}
        for name, bad_item, error in (("not an object", "busy", MALFORMED),
                                      ("no updates", {"DOI": notice_doi(1)}, OTHER_WORK),
                                      ("another work", another_work, OTHER_WORK)):
            with self.subTest(f"reverse view: {name}"):
                updates = updates_reply(["retraction"])
                updates["message"]["items"].insert(0, bad_item)
                updates["message"]["total-results"] = 2
                self.assert_retraction_seen(work_reply([]), updates, error)
        with self.subTest("unusable update in the notice's own item"):
            updates = updates_reply(["retraction"])
            updates["message"]["items"][0]["update-to"].insert(0, "busy")
            self.assert_retraction_seen(work_reply([]), updates, MALFORMED)

    def assert_retraction_seen(self, work, updates, error):
        replies = {works_url(DOI): work, updates_url(DOI): updates}
        result = retraction.retraction(dict(CANDIDATES["arxiv_with_doi"]),
                                       lambda url: json.dumps(replies[url]), TODAY)
        self.assertEqual((result.notices, result.error), ((notice("retraction"),), error))
        self.assertEqual((result.clean, result.date, result.unanswered), (False, None, False))

    def test_the_notices_of_another_work_are_not_kept(self):
        result = retraction.retraction(
            dict(CANDIDATES["arxiv_with_doi"]),
            lambda url: json.dumps(work_reply(["retraction"], doi="10.9999/another.work")
                                   if url == works_url(DOI) else updates_reply([])), TODAY)
        self.assertEqual((result.notices, result.error, result.unanswered), ((), OTHER_WORK, True))

    def test_a_doi_crossref_does_not_hold_is_an_answer(self):
        def fetch(url):
            if url == works_url(DOI):
                raise NotFound("HTTP 404")
            return FakeCrossref("clean")(url)

        result = retraction.retraction(dict(CANDIDATES["arxiv_with_doi"]), fetch, TODAY)
        self.assertEqual((result.clean, result.error, result.unanswered), (False, NOT_HELD, False))

    def test_secret_shaped_notices_are_withheld(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": SENTINEL}):
            for leaked in (SENTINEL, KEY_SHAPED):
                with self.subTest(leaked):
                    fetch = FakeCrossref("retraction", notice_dois={0: f"10.1234/{leaked}"})
                    result = retraction.retraction(dict(CANDIDATES["arxiv_with_doi"]), fetch, TODAY)
                    self.assertEqual(result, WITHHELD)
                    self.assertEqual((result.error, result.notices, result.evidence), (UNSAFE, (), ()))
                    self.assertNotIn(leaked.lower(), json.dumps(result.to_dict()).lower())


if __name__ == "__main__":
    unittest.main()
