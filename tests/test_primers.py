from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.client import RemoteDisconnected
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from approval import approval_matches
from check import FINAL_FINDINGS, PRIMER_FINAL_NOT_APPLICABLE, card_digest, signed_card_digest
from curation_files import write_json
from curation_run import only_run
from draft import DraftResult
from primer_card import mention_findings, parse_primer_answer, primer_card, primer_findings
from primer_work import (
    MIN_EXPLAINING_FACTS, TOPICS, InsufficientEvidence, RecordedSourcesInvalid, VerifiedTextUnreadable, primer_bundle,
    read_recorded_sources, read_works, supported_works, work_row,
)
from primers import CHOICE_PROMPT_PATH, EVIDENCE_LABELS, ChoiceUnavailable, parse_choice, primers_main
from selection import read_profile
from sources import NotFound, RedirectRefused, SourceClient, TransportFailed, load_bundle
from tests.curation_support import DAY, LOOKED_UP, ROOT, six_card_workshop, timing_out
from tests.primer_support import (
    ANSWERS, BELL, DUST, GASES, LIGHTNING, PD_TEXT, PD_TEXT_URL, SOURCES, SPARE_BELL, THIN_BELL, TIDES,
    VERIFIED_TEXT, FakeWeb, PrimerWorkshop, fixture_work, topic_of,
)
from workshop_services import PacksmithCheck, default_game

FIVE = [TIDES, BELL, DUST, GASES, LIGHTNING]
WORKS = dict(zip(("PLA-1a", "PLA-1b", "PLA-1c", "PLA-2a", "PLA-2b"), FIVE))
DIVING_TEXT = (b"Synthetic. The work of bringing lost cargo up from the sea bed is hard. An open-bottomed chamber "
               b"that carries people and trapped air under water makes it possible, with a container of fresh air "
               b"lowered to people under water. The time spent below the surface without coming up then grows.")
MAINTENANCE_PAGE = b"<html>Back in an hour.</html>"
SENTINEL = "sentinel-primer-key/test+42"
TASK_7_APPROVAL_KEYS = {
    "card_id", "rev", "card_digest", "signed_card_digest", "bundle_digest", "draft_model",
    "check_result", "retraction", "mechanical_pass", "checklist_findings"}
CASES = {"verified_pd": ("PLA-1a", TIDES), "facts_only": ("PLA-1b", BELL),
         "unlicensed_scan_insufficient_facts": ("PLA-1b", THIN_BELL)}


def fake_work(case, web=None):
    return fixture_work(*CASES[case], web)


class Evidence(unittest.TestCase):
    def test_permitted_evidence(self):
        for case, mode, licence in (("verified_pd", "public-domain", "PD-old"), ("facts_only", "facts-only", "CC0")):
            with self.subTest(case):
                bundle = primer_bundle(fake_work(case), FakeWeb())
                self.assertEqual((bundle.kind, bundle.mode), ("primer", mode))
                self.assertEqual((bundle.metadata_licence, bundle.source_licence), ("CC0", licence))
        with self.assertRaises(InsufficientEvidence):
            primer_bundle(fake_work("unlicensed_scan_insufficient_facts"), FakeWeb())

    def test_public_domain_material_keeps_its_recorded_basis_and_date(self):
        bundle = primer_bundle(fake_work("verified_pd"), FakeWeb())
        self.assertEqual(bundle.text, PD_TEXT)
        evidence = bundle.licence_evidence
        self.assertEqual((evidence["licence"], evidence["verified_on"]), ("PD-old", "2026-12-15"))
        self.assertEqual(evidence["basis"], "Published in 1881; the author died in 1907.")
        self.assertIn("1907", evidence["age_basis"])
        self.assertEqual(bundle.source_urls, ("https://scans.example.test/tide-predicter", PD_TEXT_URL,
                                              f"https://www.wikidata.org/wiki/{TIDES}"))

    def test_facts_only_holds_numbered_credited_facts_and_nothing_else(self):
        bundle = primer_bundle(fake_work("facts_only"), FakeWeb())
        facts = bundle.text.split("\n")
        self.assertEqual(facts[0], "Fact 1. main subject: diving bell (open-bottomed chamber that carries people "
                                   "and trapped air under water)")
        self.assertEqual(len(facts), MIN_EXPLAINING_FACTS)
        self.assertEqual(bundle.metadata["credit"], f"Wikidata item {BELL} (CC0 1.0)")
        self.assertEqual(bundle.source_urls, (f"https://www.wikidata.org/wiki/{BELL}",))
        self.assertEqual(bundle.licence_evidence["looked_up_on"], DAY)

    def test_an_unverified_scan_is_never_requested(self):
        web = FakeWeb()
        work = fake_work("unlicensed_scan_insufficient_facts", web)
        web.urls.clear()
        with self.assertRaisesRegex(InsufficientEvidence, "not verified.*1 explaining fact"):
            primer_bundle(work, web)
        self.assertEqual(web.urls, [])

    def test_a_text_that_is_gone_leaves_the_facts(self):
        def gone(url):
            raise NotFound("HTTP 404")

        work = replace(fake_work("facts_only"), source=fake_work("verified_pd").source)
        bundle = primer_bundle(work, gone)
        self.assertEqual(bundle.mode, "facts-only")
        self.assertIn("address", bundle.licence_evidence["fallback"])
        with self.assertRaises(InsufficientEvidence):
            primer_bundle(fake_work("verified_pd"), gone)

    def test_a_work_that_falls_back_from_its_verified_text_to_facts_is_logged(self):
        def gone(url):
            raise NotFound("HTTP 404")

        verified = replace(fake_work("facts_only"), source=fake_work("verified_pd").source)
        with self.assertLogs("primer_work", "WARNING") as logged:
            supported = supported_works([verified], gone)
        self.assertEqual([entry.bundle.mode for entry in supported], ["facts-only"])
        self.assertEqual([record.getMessage() for record in logged.records],
                         [f"PLA-1b: {BELL} falls back to Wikidata facts alone (the verified text is no longer "
                          "at its address)"])

    def test_a_work_that_never_had_a_verified_text_is_no_fallback(self):
        unverified = fake_work("unlicensed_scan_insufficient_facts").source
        works = [fake_work("facts_only"), replace(fake_work("facts_only"), source=unverified)]
        with self.assertNoLogs("primer_work"):
            self.assertEqual(len(supported_works(works, FakeWeb())), 2)

    def test_a_verified_text_that_its_server_does_not_give_is_an_outage_even_beside_enough_facts(self):
        work = replace(fake_work("facts_only"), source=fake_work("verified_pd").source)

        def refusing(error):
            def fetch(url):
                raise error
            return fetch

        def status(code):
            return HTTPError(PD_TEXT_URL, code, "synthetic", {}, io.BytesIO())

        for name, fetch in {"maintenance page": lambda url: MAINTENANCE_PAGE, "redirect": refusing(status(302)),
                            "server error": refusing(status(500)), "timeout": refusing(TimeoutError("timed out")),
                            "closed connection": refusing(RemoteDisconnected("closed"))}.items():
            with self.subTest(name), self.assertRaisesRegex(VerifiedTextUnreadable, f"primer:{BELL}.*{PD_TEXT_URL}"):
                primer_bundle(work, SourceClient(fetch, lambda seconds: None, 0).get)

    def test_a_busy_server_of_a_verified_text_is_named_with_the_work(self):
        for status in (429, 503):
            for headers, reason in (({}, "still busy"), ({"Retry-After": "7200"}, "Retry-After: 7200")):
                with self.subTest(status=status, headers=headers):
                    def busy(url):
                        raise HTTPError(url, status, "busy", headers, io.BytesIO())

                    with self.assertRaisesRegex(VerifiedTextUnreadable,
                                                f"primer:{TIDES}.*scans.example.test.*{reason}"):
                        primer_bundle(fake_work("verified_pd"), SourceClient(busy, lambda seconds: None, 0).get)

    def test_a_verified_text_that_is_not_utf8_names_its_entry(self):
        workshop = PrimerWorkshop(self)
        workshop.verify_text(TIDES, "Marées".encode("latin-1"))
        out = workshop.run()
        self.assertEqual((out.status, workshop.traces(TIDES)), (2, []))
        self.assertRegex(out.stderr, f"{TIDES}.*not UTF-8")

    def test_a_subject_stated_twice_is_one_fact(self):
        web = FakeWeb()
        claims = web.entities[BELL]["claims"]
        claims["P1269"] = claims["P921"]  # "facet of" repeats the main subject
        work = fake_work("facts_only", web)
        self.assertEqual(len(work.facts), MIN_EXPLAINING_FACTS - 1)
        with self.assertRaises(InsufficientEvidence):
            primer_bundle(work, web)

    def test_a_half_recorded_verification_is_refused(self):
        rows = json.loads(SOURCES.read_text(encoding="utf-8"))
        path = Path(self.enterContext(TemporaryDirectory())) / "sources.json"
        for change in ({"basis": ""}, {"verified_on": "last week"}, {"licence": "CC-BY-SA-4.0"}, {"text_sha256": None},
                       {"text_url": "http://scans.example.test/a.txt"}, {"extra": 1}):
            with self.subTest(change):
                write_json(path, {TIDES: {**rows[TIDES], **change}})
                with self.assertRaisesRegex(RecordedSourcesInvalid, TIDES):
                    read_recorded_sources(path)

    def test_the_shipped_table_of_recorded_sources_is_readable(self):
        read_recorded_sources(ROOT / "tables/primer_sources.json")


class Works(unittest.TestCase):
    def ids_read(self, *ids, web=None):
        return [work.item_id for work in read_works(topic_of("PLA-1b"), ids, {}, web or FakeWeb(), DAY)]

    def game_text(self, name):
        path = default_game() / name
        if not path.is_file():
            self.fail(f"{path} not found; set PACKSMITH_GAME to the game checkout (default: the sibling ../aetherfall)")
        return path.read_text(encoding="utf-8")

    def test_title_authors_year_and_venue_come_from_the_item(self):
        work = fake_work("facts_only")
        self.assertEqual((work.title, work.authors, work.year, work.venue),
                         ("The Art of Living under Water", ("Edmond Halley",), 1716, "Philosophical Transactions"))

    def test_authors_follow_their_published_order(self):
        web = FakeWeb()
        claims = web.entities[BELL]["claims"]
        claims["P50"][0]["qualifiers"]["P1545"][0]["datavalue"]["value"] = "2"
        claims["P50"].append({**claims["P50"][0], "mainsnak": {"snaktype": "value", "datavalue": {
            "type": "wikibase-entityid", "value": {"id": "Q9000104"}}},
            "qualifiers": {"P1545": [{"snaktype": "value", "datavalue": {"type": "string", "value": "1"}}]}})
        self.assertEqual(fake_work("facts_only", web).authors, ("John Dalton", "Edmond Halley"))

    def test_only_works_shown_to_be_old_enough_are_read(self):
        self.assertEqual(self.ids_read(BELL, "Q9000032"), [BELL])        # published in 2005
        self.assertEqual(self.ids_read("Q9000042"), [])                  # the author's death is not recorded
        web = FakeWeb()
        death = web.entities["Q9000102"]["claims"]["P570"][0]["mainsnak"]["datavalue"]["value"]
        death["time"] = "+1980-00-00T00:00:00Z"
        self.assertEqual(self.ids_read(BELL, web=web), [])

    def test_a_work_with_a_notice_or_without_a_needed_fact_is_left_out(self):
        self.assertEqual(self.ids_read("Q9000052", "Q404"), [])
        for missing in ("P1476", "P50", "P577", "P1433"):
            with self.subTest(missing):
                web = FakeWeb()
                del web.entities[BELL]["claims"][missing]
                self.assertEqual(self.ids_read(BELL, web=web), [])

    def test_a_book_has_its_publisher_for_a_venue(self):
        self.assertEqual(fixture_work("PLA-2b", LIGHTNING).venue, "Edward Cave")
        web = FakeWeb()
        web.entities[BELL]["claims"]["P123"] = web.entities[LIGHTNING]["claims"]["P123"]
        self.assertEqual(fake_work("facts_only", web).venue, "Philosophical Transactions")  # a journal comes first

    def test_every_topic_has_a_search_that_needs_no_author(self):
        for topic in TOPICS:
            self.assertTrue(any(not re.search("Thomson|Kelvin|Halley|Aitken|Dalton|Franklin", words)
                                for words in topic.searches), topic.primer_of)

    def test_a_co_author_known_only_by_name_is_never_dropped(self):
        web = FakeWeb()
        claims = web.entities[BELL]["claims"]
        claims["P2093"] = [{"rank": "normal", "mainsnak": {
            "snaktype": "value", "datavalue": {"type": "string", "value": "A. Diver"}}}]
        self.assertEqual(self.ids_read(BELL, web=web), [])  # that author's death is not recorded

    def test_the_topics_are_the_plans_five(self):
        self.assertEqual([(topic.primer_of, topic.tag) for topic in TOPICS],
                         [("PLA-1a", "deep-survey"), ("PLA-1b", "recovery"), ("PLA-1c", "climate"),
                          ("PLA-2a", "climate"), ("PLA-2b", "weather")])

    def test_the_topics_agree_with_the_games_own_data(self):
        tree, tags = self.game_text("data/home/tree_pla.ron"), self.game_text("data/cards/tags.ron")
        for topic in TOPICS:
            self.assertIn(f'(id: "{topic.primer_of}", name: "{topic.founding_name}", field: PLA', tree)
            self.assertRegex(tags, rf'id: "{topic.tag}", field: PLA, .*relic: false')


class CardText(unittest.TestCase):
    def setUp(self):
        self.work = fake_work("facts_only")
        self.bundle = primer_bundle(self.work, FakeWeb())
        self.answer = json.loads(json.dumps(ANSWERS[BELL]))

    def card(self):
        return primer_card(work_row(self.work), self.answer, "fake-sol-v1", DAY, bundle=self.bundle)

    def findings(self):
        return primer_findings(work_row(self.work), self.answer, self.bundle)

    def change(self, field, old, new):
        """Change a sentence in the text and in its evidence row, as a model would."""
        self.assertIn(old, self.answer["part_a"][field])
        self.answer["part_a"][field] = self.answer["part_a"][field].replace(old, new)
        for row in self.answer["part_b"]:
            row["sentence"] = row["sentence"].replace(old, new)

    def test_every_line_that_the_script_owns(self):
        lines = [line.strip() for line in self.card().splitlines()]
        for line in (f'id: "primer:{BELL}",', "kind: Real,", 'title: "The Art of Living under Water",',
                     'authors: ["Edmond Halley"],', "author_count: 1,", "year: 1716,",
                     'venue: "Philosophical Transactions",', "status: Established,", "doi: None,",
                     f'source_url: "https://www.wikidata.org/wiki/{BELL}",', "abstract_text: None,",
                     'name: "Air for Divers",', "field: PLA,", "tier: 1,", 'tags: ["recovery"],', "uses: [],",
                     'primer_of: Some("PLA-1b"),', 'source: "Wikidata",', f'source_id: "{BELL}",',
                     'facts_from: "Wikidata",', 'licence: "PD-old",', "paper_licence_url: None,",
                     'licence_url: "https://creativecommons.org/publicdomain/mark/1.0/",', "abstract_ok: true,",
                     'attribution: "Edmond Halley, \\"The Art of Living under Water\\" (1716). '
                     'Facts from Wikidata (CC0 1.0).",', 'drafted_by: "fake-sol-v1",', 'reviewed_by: "",'):
            self.assertEqual(lines.count(line), 1, line)
        for absent in ("bridge", "common_use"):
            self.assertNotIn(absent, self.card())

    def test_a_verified_scan_is_the_link(self):
        work = fake_work("verified_pd")
        card = primer_card(work_row(work), ANSWERS[TIDES], "m", DAY, bundle=primer_bundle(work, FakeWeb()))
        self.assertIn('source_url: "https://scans.example.test/tide-predicter",', card)
        self.assertIn('facts_from: "Wikidata",', card)

    def test_a_doi_in_the_record_never_reaches_the_card(self):
        work = fixture_work("PLA-1b", SPARE_BELL)
        self.assertEqual(work_row(work)["doi"], "10.1000/RSTL.1720.0041")
        card = primer_card(work_row(work), self.answer, "m", DAY, bundle=primer_bundle(work, FakeWeb()))
        self.assertIn("doi: None,", card)
        self.assertNotIn("10.1000", card)

    def test_the_answer_has_exactly_the_primer_parts(self):
        parse_primer_answer(json.dumps(self.answer), f"primer:{BELL}")
        use = {"object": "Common", "effects": ["Text"]}
        for name, change in {
                "bridge": {"part_d": {"name": "A", "bridge": "Hm."}}, "uses": {"part_d": {"name": "A", "uses": []}},
                "common use": {"part_d": {"name": "A", "common_use": use}}, "tags": {"part_c": {"tags": []}},
                "no name": {"part_d": {}}, "terms": {"part_a": {**self.answer["part_a"], "terms": ["tide"]}},
                "no text": {"part_a": {"known": "", "found": "B.", "matters": "C.", "terms": []}},
                "no evidence": {"part_b": []}}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                parse_primer_answer(json.dumps({**self.answer, **change}), f"primer:{BELL}")

    def test_the_fixture_answers_have_no_finding(self):
        for primer_of, item in WORKS.items():
            work = fixture_work(primer_of, item)
            self.assertEqual(primer_findings(work_row(work), ANSWERS[item], primer_bundle(work, FakeWeb())), ())

    def test_a_number_the_evidence_does_not_give_is_an_invented_fact(self):
        self.change("found", "Weighted barrels", "In 1691, 3 weighted barrels")
        self.assertEqual([finding for finding in self.findings() if "number" in finding],
                         ["invented fact: the number 1691 is not in the evidence",
                          "invented fact: the number 3 is not in the evidence"])

    def test_a_number_in_words_is_checked_too(self):
        self.change("found", "Weighted barrels", "For three hours, hundreds of weighted barrels")
        self.assertEqual([finding for finding in self.findings() if "number" in finding],
                         ["invented fact: the number three is not in the evidence",
                          "invented fact: the number hundred is not in the evidence"])
        self.setUp()
        self.change("found", "Weighted barrels", "With one aim, weighted barrels")
        self.assertEqual(self.findings(), ())

    def test_a_year_from_the_record_is_not_invented(self):
        self.change("matters", "That lets", "As written in 1716, that lets")
        self.assertEqual(self.findings(), ())

    def test_a_quote_must_stand_in_the_evidence(self):
        self.answer["part_b"][1]["quote"] = "Halley walked on the sea bed for an hour"
        self.assertRegex(self.findings()[0], "quote for .*An open-bottomed chamber.* is not in the evidence")

    def test_a_quote_is_at_least_three_whole_words(self):
        for quote in ("", "a", "fresh air", "ontainer of fresh air"):
            with self.subTest(quote):
                self.answer["part_b"][2]["quote"] = quote
                self.assertRegex(self.findings()[0], "quote for .* 3 or more whole words")
        self.answer["part_b"][2]["quote"] = "container of fresh"
        self.assertEqual(self.findings(), ())

    def test_a_sentence_without_an_evidence_row_is_found(self):
        self.answer["part_a"]["matters"] += " Whales were amazed."
        self.assertRegex(self.findings()[0], "no evidence row.*Whales were amazed")

    def test_the_founding_card_is_never_named(self):
        for mention in ("Salvage Raising", "PLA-1b", "Storm Hold"):
            with self.subTest(mention):
                self.setUp()
                self.change("matters", "That lets", f"Like {mention}, that lets")
                # The rewrite is told the finding alone, so it must quote the words.
                self.assertRegex(self.findings()[0], f"(Founding card|fictional name).*'{mention}'")
        self.setUp()
        self.answer["part_d"]["name"] = "Salvage Raising"
        self.assertEqual(len(self.findings()), 1)

    def test_the_worlds_craft_is_never_linked_to_the_classic(self):
        for mention in ("Hearthkeel's divers", "Aetherfall", "the Tidewardens"):
            with self.subTest(mention):
                self.setUp()
                self.change("matters", "people", mention)
                self.assertRegex(self.findings()[0], "world of the game")

    def test_ordinary_words_are_no_mention(self):
        self.change("matters", "That lets", "In still air, and by the count of barrels, that lets")
        self.assertEqual(self.findings(), ())
        candidate = work_row(fake_work("verified_pd"))  # beside "The Count"
        self.answer["part_a"]["matters"] = "The count of tides matters."
        self.assertEqual(mention_findings(candidate, self.answer), [])

    def test_a_founding_name_is_found_with_its_article_in_either_case(self):
        beside_the_count, beside_another = (work_row(fake_work(case)) for case in ("verified_pd", "facts_only"))
        for text, mention in (("The Count matters.", "The Count"),
                              ("Like the Count, the machine adds up tides.", "the Count")):
            with self.subTest(text, beside="its own card"):
                self.answer["part_a"]["matters"] = text
                self.assertEqual(mention_findings(beside_the_count, self.answer),
                                 [f"the text names the Founding card it stands beside: '{mention}'"])
            with self.subTest(text, beside="another card"):
                self.assertEqual(mention_findings(beside_another, self.answer),
                                 [f"the text uses the fictional name '{mention}'"])
        for ordinary in ("the count of tides", "The count of tides", "THE COUNT", "breathe Count"):
            with self.subTest(ordinary):
                self.answer["part_a"]["matters"] = ordinary
                self.assertEqual(mention_findings(beside_the_count, self.answer), [])


class FivePrimers(unittest.TestCase):
    def test_five_signed_primers(self):
        workshop = PrimerWorkshop(self)
        out = workshop.run()
        self.assertEqual((out.status, out.stdout, out.stderr), (0, "primers: 5 approved, 0 short\n", ""))
        self.assertEqual((workshop.cards(), workshop.cards("pending")), (sorted(FIVE), []))
        self.assertEqual(workshop.log(), [f"primer:{item}\t1\tpass\tyes\t0.12\t1" for item in FIVE])
        for item in FIVE:
            card = workshop.read(item, ".ron")
            for line in ('drafted_by: "fake-sol-v1",', 'reviewed_by: "fake-opus-v1",', "uses: [],",
                         "abstract_text: None,", f'retraction_checked_on: "{LOOKED_UP}",'):
                self.assertIn(line, card)
            self.assertTrue(workshop.read(item, ".notes.md").startswith("state: approved\n"))

    def test_each_approval_has_the_task_7_keys_digests_and_findings(self):
        workshop = PrimerWorkshop(self)
        workshop.run()
        for item in FIVE:
            card, sidecar = workshop.path(item, ".ron"), workshop.path(item, ".approval.json")
            approval = json.loads(sidecar.read_bytes())
            self.assertTrue(approval_matches(card, sidecar))
            self.assertEqual(set(approval), TASK_7_APPROVAL_KEYS)
            self.assertEqual(approval["card_digest"], card_digest(card.read_bytes()))
            self.assertEqual(approval["signed_card_digest"], signed_card_digest(card.read_bytes()))
            self.assertEqual(approval["bundle_digest"],
                             load_bundle(workshop.root / "source-bundles", approval["bundle_digest"]).digest)
            self.assertEqual(approval["draft_model"], "fake-sol-v1")
            self.assertEqual(approval["retraction"]["evidence"], [f"wikidata:{item}"])
            rows = approval["checklist_findings"]
            self.assertEqual([row["number"] for row in rows], list(FINAL_FINDINGS))
            self.assertEqual({row["number"] for row in rows if row["status"] == "not-applicable"}, {15, 19, 20, 23})
            self.assertEqual({row["status"] for row in rows if row["number"] not in PRIMER_FINAL_NOT_APPLICABLE},
                             {"pass"})

    def test_both_models_see_the_same_serialized_bundle(self):
        workshop = PrimerWorkshop(self)
        workshop.failing[BELL, 1] = (10,)
        workshop.run()
        for item in FIVE:
            digest = json.loads(workshop.path(item, ".approval.json").read_bytes())["bundle_digest"]
            saved = (workshop.root / f"source-bundles/{digest}.json").read_text(encoding="utf-8")
            self.assertEqual(workshop.checked[item], saved)
            for prompt in workshop.prompts[item]:
                self.assertIn(f"\n{saved}\n", prompt)
        self.assertEqual(len(workshop.prompts[BELL]), 2)

    def test_the_candidate_rows_hold_the_wikidata_facts_the_game_compares(self):
        workshop = PrimerWorkshop(self)
        workshop.run()
        header, *rows = workshop.candidates.read_text(encoding="utf-8").splitlines()
        row = dict(zip(header.split("\t"), rows[1].split("\t")))
        for name, value in {"id": f"primer:{BELL}", "source": "Wikidata", "title": "The Art of Living under Water",
                            "authors": "Edmond Halley", "author_count": "1", "byline": "", "abstract": "",
                            "licence": "",
                            "fields": "PLA", "year": "1716", "tags": "recovery", "primer_of": "PLA-1b"}.items():
            self.assertEqual(row[name], value, name)
        self.assertEqual(len(rows), 5)

    def test_a_finished_run_opens_no_service_and_changes_no_byte(self):
        workshop = PrimerWorkshop(self)
        workshop.run()
        before, opened = workshop.snapshot(), workshop.open_calls
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual((workshop.calls, workshop.web.urls, workshop.open_calls, workshop.snapshot()),
                         ([], [], opened, before))

    def test_the_signed_primers_do_not_disturb_the_tier_2_curation(self):
        workshop = PrimerWorkshop(self)
        workshop.run()
        curation = six_card_workshop(self)
        for item in FIVE:
            for suffix in (".ron", ".approval.json"):
                (curation.root / "cards-src/PLA" / workshop.path(item, suffix).name).write_bytes(
                    workshop.path(item, suffix).read_bytes())
            self.assertEqual(read_profile(workshop.read(item, ".ron")).uses, ())
        self.assertEqual(curation.run()[:2], (0, "curate: 6 approved, 0 short\n"))


class ChoosingWorks(unittest.TestCase):
    def test_the_model_is_offered_only_usable_works_and_their_facts(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"].append(SPARE_BELL)
        workshop.run()
        self.assertEqual(workshop.offers["PLA-1b"], [BELL, SPARE_BELL])
        self.assertEqual(workshop.calls.count(("choose", "PLA-1b")), 1)

    def test_the_answer_may_hold_only_offered_works(self):
        offered = [BELL, SPARE_BELL]
        self.assertEqual(parse_choice(json.dumps({"works": [SPARE_BELL, BELL]}), offered), (SPARE_BELL, BELL))
        self.assertEqual(parse_choice('{"works": []}', offered), ())
        for bad in ({"works": ["Q1"]}, {"works": [BELL, BELL]}, {"works": [BELL], "year": 1716}, {"works": BELL},
                    {"works": [{"id": BELL, "title": "Mine"}]}, []):
            with self.subTest(bad), self.assertRaises(ChoiceUnavailable):
                parse_choice(json.dumps(bad), offered)

    def test_an_unusable_choice_stops_the_run_and_judges_nothing(self):
        workshop = PrimerWorkshop(self)
        workshop.choices["PLA-1a"] = "I would pick Kelvin."
        out = workshop.run()
        self.assertEqual((out.status, out.stdout, workshop.log()), (2, "", []))
        self.assertIn("PLA-1a", out.stderr)

    def test_a_thin_work_is_left_out_with_its_reason_and_leaves_no_trace(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = [THIN_BELL, BELL]
        with self.assertLogs("primer_work", "INFO") as logged:
            self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.offers["PLA-1b"], [BELL])
        self.assertRegex("\n".join(logged.output), f"PLA-1b: {THIN_BELL} left out for now .insufficient evidence")
        self.assertEqual((workshop.model_calls(THIN_BELL), workshop.traces(THIN_BELL)), ([], []))
        self.assertFalse(any("unverified-diving" in url for url in workshop.web.urls))

    def test_a_thin_work_becomes_usable_once_its_text_is_verified(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = [THIN_BELL]
        for _ in range(2):  # however often it was refused
            out = workshop.run()
            self.assertEqual((out.status, out.stdout), (1, "primers: 0 approved, 1 short\n"))
            self.assertEqual(workshop.traces(THIN_BELL), [])
        workshop.verify_text(THIN_BELL, DIVING_TEXT)
        workshop.answers[THIN_BELL] = workshop.answers[BELL]
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertIn(THIN_BELL, workshop.cards())

    def test_a_recorded_choice_whose_evidence_became_thin_is_not_discarded(self):
        workshop = PrimerWorkshop(self)
        workshop.draft_result = DraftResult(error="Codex or staging unavailable", service_failed=True)
        workshop.run()
        workshop.remove_attempt(TIDES)
        workshop.draft_result = None
        workshop.web.texts[PD_TEXT_URL] = NotFound("HTTP 404")
        out = workshop.run()
        self.assertEqual((out.status, workshop.calls, workshop.log()), (2, [], []))
        self.assertRegex(out.stderr, f"primer:{TIDES}.*remove its row from primers.tsv")

    def test_the_model_is_told_which_works_have_verified_text(self):
        """The fake model prefers a verified text, and knows of one only by its mark."""
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = [BELL, THIN_BELL]
        workshop.verify_text(THIN_BELL, DIVING_TEXT)
        workshop.answers[THIN_BELL] = workshop.answers[BELL]
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.offers["PLA-1b"], [BELL, THIN_BELL])
        self.assertIn(THIN_BELL, workshop.cards())
        self.assertNotIn(BELL, workshop.cards())

    def test_the_choice_prompt_explains_every_evidence_mark(self):
        instructions = CHOICE_PROMPT_PATH.read_text(encoding="utf-8")
        self.assertIn(VERIFIED_TEXT, EVIDENCE_LABELS.values())
        for mark in EVIDENCE_LABELS.values():
            self.assertIn(f"- `{mark}`: ", instructions)

    def test_a_topic_without_any_work_is_short(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["dust"] = []
        out = workshop.run()
        self.assertEqual((out.status, out.stdout), (1, "primers: 0 approved, 1 short\n"))
        self.assertNotIn(("choose", "PLA-1c"), workshop.calls)  # nothing to offer, so nothing is asked


class OneRewrite(unittest.TestCase):
    def test_a_failed_check_gets_one_rewrite_told_the_findings(self):
        workshop = PrimerWorkshop(self)
        workshop.failing[BELL, 1] = (10,)
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.model_calls(BELL), ["draft", "check", "rewrite", "check"])
        self.assertTrue(any(finding.startswith("checklist 10: ") for finding in workshop.findings))
        self.assertEqual([row for row in workshop.log() if BELL in row],
                         [f"primer:{BELL}\t1\trewrite\tyes\t0.12\t1", f"primer:{BELL}\t2\tpass\tyes\t0.12\t1"])

    def test_one_rewrite_then_discard_and_another_work_in_the_next_run(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"].append(SPARE_BELL)
        workshop.failing[BELL, 1] = workshop.failing[BELL, 2] = (10,)
        out = workshop.run()
        self.assertEqual((out.status, out.stdout), (1, "primers: 0 approved, 1 short\n"))
        self.assertEqual(workshop.model_calls(BELL), ["draft", "check", "rewrite", "check"])
        self.assertEqual(workshop.model_calls(SPARE_BELL), [])  # a run pays for one work per topic
        self.assertEqual((workshop.cards("rejected"), len(workshop.cards("pending"))), ([BELL], 4))
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.offers["PLA-1b"], [SPARE_BELL])
        self.assertEqual({call[1] for call in workshop.calls}, {"PLA-1b", SPARE_BELL})
        self.assertEqual(workshop.cards(), sorted([TIDES, SPARE_BELL, DUST, GASES, LIGHTNING]))

    def test_a_guard_finding_spends_no_check_and_goes_to_the_rewrite(self):
        workshop = PrimerWorkshop(self)
        workshop.rewrites[BELL] = workshop.answers[BELL]
        named = json.loads(workshop.answers[BELL])
        named["part_d"]["name"] = "Salvage Raising"
        workshop.answers[BELL] = json.dumps(named)
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.model_calls(BELL), ["draft", "rewrite", "check"])
        self.assertIn("Founding", workshop.findings[0])

    def test_an_answer_that_states_facts_or_a_bridge_is_discarded(self):
        for part, key in (("part_a", "year"), ("part_a", "title"), ("part_d", "bridge"), ("part_d", "common_use")):
            with self.subTest(key):
                workshop = PrimerWorkshop(self)
                bad = json.loads(workshop.answers[BELL])
                bad[part][key] = "1691"
                workshop.answers[BELL] = json.dumps(bad)
                self.assertEqual(workshop.run().stdout, "primers: 0 approved, 1 short\n")
                self.assertEqual(workshop.model_calls(BELL), ["draft", "rewrite"])
                self.assertEqual(workshop.cards("rejected"), [])
                self.assertIn(f"primer:{BELL}\t2\tdiscard\tno\t0\t1", workshop.log())

    def test_a_finding_of_the_games_check_goes_to_the_rewrite(self):
        workshop = PrimerWorkshop(self)
        line = f"FAIL 14 primer:{BELL} text: contains relic noun \"anchor\""
        workshop.mechanical[BELL] = [(line,)]
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.findings, (line,))


class ShortRound(unittest.TestCase):
    def short_workshop(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = []
        return workshop

    def test_a_short_run_signs_nothing_and_keeps_the_passes_pending(self):
        workshop = self.short_workshop()
        out = workshop.run()
        self.assertEqual((out.status, out.stdout), (1, "primers: 0 approved, 1 short\n"))
        self.assertIn("PLA-1b", out.stderr)
        self.assertIn("4 passing Primers stay pending and unsigned", out.stderr)
        self.assertEqual((workshop.cards(), workshop.approvals()), ([], []))
        self.assertEqual(workshop.cards("pending"), sorted([TIDES, DUST, GASES, LIGHTNING]))
        for item in workshop.cards("pending"):
            self.assertIn('reviewed_by: "",', workshop.read(item, ".ron", "pending"))

    def test_the_run_that_fills_the_last_place_signs_all_five_without_another_check(self):
        workshop = self.short_workshop()
        workshop.run()
        workshop.web.searches["diving"] = [BELL]
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual({call[1] for call in workshop.calls}, {"PLA-1b", BELL})
        self.assertEqual(workshop.cards(), sorted(FIVE))

    def test_one_pending_card_changed_after_its_check_leaves_all_unsigned(self):
        workshop = self.short_workshop()
        workshop.run()
        card = workshop.path(DUST, ".ron", "pending")
        card.write_bytes(card.read_bytes().replace(b"Dust and Fog", b"Fog and Dust"))
        workshop.web.searches["diving"] = [BELL]
        out = workshop.run()
        self.assertEqual((out.status, out.stdout, workshop.approvals()), (2, "", []))

    def test_a_signing_stopped_part_way_is_finished_by_the_next_run(self):
        uninterrupted, workshop = PrimerWorkshop(self), PrimerWorkshop(self)
        uninterrupted.run()
        sidecars = []

        def failing_write(path, value):
            if path.name.endswith(".approval.json"):
                sidecars.append(path)
                if len(sidecars) == 3:
                    raise OSError("disk full")
            write_json(path, value)

        with patch("curation_run.write_json", failing_write):
            self.assertEqual(workshop.run().status, 2)
        self.assertEqual((len(workshop.cards()), len(workshop.cards("pending"))), (2, 3))
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual((workshop.calls, workshop.snapshot()), ([], uninterrupted.snapshot()))


class Stops(unittest.TestCase):
    """A fault of the workshop or a service stops the run; it is never charged to a work."""

    def assert_stopped(self, workshop, *parts):
        out = workshop.run()
        self.assertEqual((out.status, out.stdout), (2, ""))
        for part in parts:
            self.assertIn(part, out.stderr)
        self.assertEqual((workshop.cards("rejected"), workshop.approvals()), ([], []))
        self.assertFalse(any("discard" in row or "rewrite" in row for row in workshop.log()))

    def test_an_outage_at_any_request_stops_without_a_discard_and_the_next_run_finishes(self):
        complete = PrimerWorkshop(self)
        complete.web.searches["diving"] = [SPARE_BELL]  # has a DOI, so Crossref is asked too
        complete.run()
        requests = list(complete.web.urls)
        self.assertTrue(any("crossref" in url for url in requests))
        for number, url in enumerate(requests):
            with self.subTest(number=number, url=url[:80]):
                workshop = PrimerWorkshop(self)
                workshop.web.searches["diving"] = [SPARE_BELL]
                workshop.web.down = lambda url: len(workshop.web.urls) > number
                self.assert_stopped(workshop)
                workshop.web.down = lambda url: False
                self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
                self.assertEqual(workshop.snapshot(), complete.snapshot())

    def test_a_verified_text_out_of_reach_stops_without_a_discard_and_the_next_run_finishes(self):
        for name, reply in {"maintenance page": MAINTENANCE_PAGE, "redirect": RedirectRefused("HTTP 302"),
                            "server error or timeout": TransportFailed("HTTP 503")}.items():
            with self.subTest(name):
                workshop = PrimerWorkshop(self)
                workshop.web.texts[PD_TEXT_URL] = reply
                self.assert_stopped(workshop, f"primer:{TIDES}", "no work was judged")
                self.assertEqual((workshop.calls, workshop.log(), workshop.traces(TIDES)), ([], [], []))
                workshop.web.texts[PD_TEXT_URL] = PD_TEXT.encode("utf-8")
                self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")

    def test_a_drafting_service_that_fails_costs_a_work_no_attempt(self):
        for error in ("exit 1", "timeout", "HTTP 429"):
            with self.subTest(error):
                workshop = PrimerWorkshop(self)
                workshop.draft_result = DraftResult(error=error, called=True, service_failed=True)
                for _ in range(2):  # a rerun without the repair is stopped again
                    self.assert_stopped(workshop, f"primer:{TIDES}", error, f"drafts/primer_{TIDES}.1.*")
                    self.assertEqual(workshop.log(), [])
                workshop.remove_attempt(TIDES)
                workshop.draft_result = None
                self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
                self.assertEqual(workshop.model_calls(TIDES), ["draft", "check"])

    def test_a_drafting_service_that_fails_during_the_rewrite_leaves_the_rewrite_open(self):
        workshop = PrimerWorkshop(self)
        workshop.failing[BELL, 1] = (10,)
        workshop.rewrite_result = DraftResult(error="exit 1", called=True, service_failed=True)
        for _ in range(2):
            out = workshop.run()
            self.assertEqual((out.status, workshop.cards("rejected")), (2, []))
            self.assertIn(f"drafts/primer_{BELL}.2.*", out.stderr)
            self.assertFalse(any("discard" in row for row in workshop.log()))
        workshop.remove_attempt(BELL, 2)
        workshop.rewrite_result = None
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.model_calls(BELL), ["rewrite", "check"])

    def test_a_check_that_times_out_costs_a_work_no_attempt(self):
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                workshop = PrimerWorkshop(self)
                if attempt == 2:
                    workshop.failing[TIDES, 1] = (10,)
                with patch.object(workshop, "check", timing_out(workshop.check, attempt)):
                    for _ in range(2):  # however often it times out
                        out = workshop.run()
                        self.assertEqual((out.status, workshop.cards("rejected")), (2, []))
                        self.assertRegex(out.stderr, f"primer:{TIDES}: .*timed out.*no file has to be removed")
                        self.assertFalse(any("discard" in row for row in workshop.log()))
                self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
                self.assertEqual(workshop.model_calls(TIDES), ["check"])  # the recorded drafts stand

    def test_an_empty_answer_still_counts_against_the_work(self):
        workshop = PrimerWorkshop(self)
        workshop.draft_result = workshop.rewrite_result = DraftResult(error="empty result", called=True)
        self.assertEqual(workshop.run().stdout, "primers: 0 approved, 5 short\n")
        self.assertEqual(workshop.model_calls(TIDES), ["draft", "rewrite"])

    def test_a_damaged_attempt_record_is_named(self):
        for damaged in ('{"card_id": ', '{"unexpected": 1}', "[1]"):
            with self.subTest(damaged):
                workshop = PrimerWorkshop(self)
                workshop.draft_result = DraftResult(error="exit 1", called=True, service_failed=True)
                workshop.run()
                (workshop.root / f"drafts/primer_{TIDES}.1.attempt.json").write_text(damaged, encoding="utf-8")
                self.assert_stopped(workshop, f"primer_{TIDES}.1.attempt.json: not an attempt record")

    def test_a_crossref_outage_names_the_card_and_the_command(self):
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = [SPARE_BELL]
        workshop.web.down = lambda url: "crossref" in url
        self.assert_stopped(workshop, f"primer:{SPARE_BELL}", "primers.py")

    def test_a_primer_whose_look_up_is_never_answered_can_be_set_aside(self):
        """The steps README section 14 gives for it."""
        workshop = PrimerWorkshop(self)
        workshop.web.searches["diving"] = [SPARE_BELL]
        workshop.web.down = lambda url: "crossref" in url
        self.assertIn("README", workshop.run().stderr)
        rows = workshop.candidates.read_text(encoding="utf-8").splitlines(keepends=True)
        workshop.candidates.write_text("".join(row for row in rows if SPARE_BELL not in row), encoding="utf-8")
        rejected = workshop.root / "cards-src/PLA/rejected"
        rejected.mkdir(exist_ok=True)
        for path in rejected.parent.glob(f"primer_{SPARE_BELL}.*"):
            path.rename(rejected / path.name)
        workshop.web.searches["diving"] = [SPARE_BELL, BELL]
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.offers["PLA-1b"], [BELL])  # a work with a draft attempt is never offered again
        self.assertEqual((workshop.cards(), workshop.cards("rejected")), (sorted(FIVE), [SPARE_BELL]))

    def test_an_interrupted_first_draft_names_its_files_and_is_drafted_again(self):
        workshop = PrimerWorkshop(self)
        with patch("draft.prepared_bundle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            workshop.run()
        self.assert_stopped(workshop, f"primer:{TIDES}", f"drafts/primer_{TIDES}.1.*", "primers.py")
        workshop.remove_attempt(TIDES)
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.model_calls(TIDES), ["draft", "check"])

    def test_a_notice_found_after_the_draft_discards_without_a_rewrite(self):
        workshop = PrimerWorkshop(self)
        corrected = json.loads(json.dumps(workshop.web.entities["Q9000052"]["claims"]["P2507"]))
        check = workshop.web.wikidata

        def wikidata(query):
            if query.get("ids") == BELL and ("draft", BELL) in workshop.calls:
                workshop.web.entities[BELL]["claims"]["P2507"] = corrected
            return check(query)

        workshop.web.wikidata = wikidata
        self.assertEqual(workshop.run().stdout, "primers: 0 approved, 1 short\n")
        self.assertEqual(workshop.model_calls(BELL), ["draft"])
        self.assertIn("correction:wikidata", workshop.read(BELL, ".notes.md", "rejected"))

    def test_public_domain_text_waits_for_the_data_use_confirmation(self):
        workshop = PrimerWorkshop(self)
        del workshop.config["draft"]["openai_data_use"]
        self.assert_stopped(workshop, "openai_data_use")
        self.assertEqual([call[0] for call in workshop.calls], ["choose"])
        workshop.config["draft"]["openai_data_use"] = "licensed-material"
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")

    def test_a_first_draft_that_never_started_stops_the_run(self):
        workshop = PrimerWorkshop(self)
        workshop.draft_result = DraftResult(error="Codex or staging unavailable", service_failed=True)
        for _ in range(2):  # a rerun without the repair is stopped again
            self.assert_stopped(workshop, f"primer:{TIDES}", f"drafts/primer_{TIDES}.1.*")
        workshop.remove_attempt(TIDES)
        workshop.draft_result = None
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(workshop.calls.count(("choose", "PLA-1a")), 0)  # the recorded choice stands

    def test_a_recorded_choice_that_became_unusable_before_its_draft_names_the_row_to_remove(self):
        workshop = PrimerWorkshop(self)
        workshop.draft_result = DraftResult(error="Codex or staging unavailable", service_failed=True)
        workshop.run()
        workshop.remove_attempt(TIDES)
        workshop.draft_result = None
        del workshop.web.entities[TIDES]["claims"]["P577"]
        self.assert_stopped(workshop, f"primer:{TIDES}", "primers.tsv")
        self.assertEqual(workshop.calls, [])

    def test_a_signed_primer_without_its_row_is_never_paid_for_again(self):
        workshop = PrimerWorkshop(self)
        workshop.run()
        rows = workshop.candidates.read_text(encoding="utf-8").splitlines(keepends=True)
        workshop.candidates.write_text("".join(row for row in rows if BELL not in row), encoding="utf-8")
        out = workshop.run()
        self.assertEqual((out.status, out.stdout, workshop.calls), (2, "", []))
        self.assertIn(f"primer:{BELL}", out.stderr)

    def test_a_second_curation_at_the_same_time_is_refused(self):
        workshop = PrimerWorkshop(self)
        with only_run(workshop.root / "cards-src"):
            out = workshop.run()
        self.assertEqual((out.status, workshop.calls), (2, []))

    def test_a_secret_in_a_source_is_neither_sent_nor_kept(self):
        workshop = PrimerWorkshop(self)
        workshop.verify_text(TIDES, (PD_TEXT + SENTINEL).encode())
        with patch.dict(os.environ, {"PACKSMITH_TEST_API_KEY": SENTINEL}):
            out = workshop.run()
        self.assertEqual(out.stdout, "primers: 0 approved, 1 short\n")
        self.assertEqual(workshop.model_calls(TIDES), [])
        for path, data in workshop.snapshot().items():
            self.assertNotIn(SENTINEL.encode(), data, path)


class MechanicalCheck(unittest.TestCase):
    def test_the_five_fixture_primers_go_through_the_packsmith_adapter(self):
        workshop = PrimerWorkshop(self)
        seen = []

        def cargo(argv, **options):
            cards_src = Path(argv[argv.index("check") + 1])
            (card,) = cards_src.rglob("*.ron")
            candidates = Path(argv[argv.index("--candidates") + 1]).read_text(encoding="utf-8")
            self.assertIn(f"primer:{card.stem.removeprefix('primer_')}\t", candidates)
            seen.append(str(card.relative_to(cards_src)))
            return subprocess.CompletedProcess(argv, 0, "checked 1 cards: 1 pass, 0 fail\n", "")

        workshop.packsmith_check = PacksmithCheck(Path("game"), "PLA", workshop.candidates, ROOT / "tables", cargo)
        self.assertEqual(workshop.run().stdout, "primers: 5 approved, 0 short\n")
        self.assertEqual(seen, [f"PLA/primer_{item}.ron" for item in FIVE])


class LiveWiring(unittest.TestCase):
    """The live wiring, with every function that would start a tool or a request replaced."""

    def run_live(self, workshop, **check):
        config = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
        config["harvest"]["contact"] = "team@example.test"
        config["check"].update(check)
        config["draft"].update(workshop.config["draft"])
        game = workshop.root / "game"
        game.mkdir(exist_ok=True)
        (game / "Cargo.toml").touch()
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = primers_main([*workshop.argv(), "--game", str(game)], config)
        return status, out.getvalue(), err.getvalue()

    def test_a_missing_cap_is_refused_before_any_request_or_model_call(self):
        workshop = PrimerWorkshop(self)
        with patch("workshop_services.urlopen_fetch") as fetch, patch("draft.send") as send:
            status, out, err = self.run_live(workshop)
        fetch.assert_not_called()
        send.assert_not_called()
        self.assertEqual((status, out), (2, ""))
        self.assertIn("cap", err)

    def test_each_live_service_is_the_shared_one(self):
        workshop = PrimerWorkshop(self)
        workshop.failing[BELL, 1] = (10,)

        def check(card_path, bundle, table, attempt):
            self.assertEqual(table["cap"], "0.75")
            return workshop.check(card_path, bundle, attempt)

        with (patch("workshop_services.urlopen_fetch", return_value=workshop.web), patch("sources.MIN_DELAY", 0),
              patch("workshop_services.request_delay", return_value=0), patch("workshop_services.check_card", check),
              patch("workshop_services.PacksmithCheck.findings", return_value=()), patch("draft.send", workshop.send),
              patch("primers.CodexModel.ask", lambda model, prompt: workshop.choose(prompt))):
            self.assertEqual(self.run_live(workshop, cap="0.75"), (0, "primers: 5 approved, 0 short\n", ""))
        self.assertEqual(workshop.model_calls(BELL), ["draft", "check", "rewrite", "check"])


if __name__ == "__main__":
    unittest.main()
