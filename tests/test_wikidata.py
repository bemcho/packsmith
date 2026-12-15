import json
import unittest
from urllib.parse import parse_qs, urlsplit

from sources import TransportFailed
from tests.primer_support import BELL, SPARE_BELL, FakeWeb
from wikidata import MAX_IDS_PER_REQUEST, WikidataUnavailable, items, listed_notices, search


def time_claim(text, precision=9):
    return {"mainsnak": {"snaktype": "value", "datavalue": {"type": "time",
                                                            "value": {"time": text, "precision": precision}}},
            "rank": "normal"}


def string_claim(text, rank="normal", ordinal=None):
    claim = {"mainsnak": {"snaktype": "value", "datavalue": {"type": "string", "value": text}}, "rank": rank}
    if ordinal is not None:
        claim["qualifiers"] = {"P1545": [{"snaktype": "value", "datavalue": {"type": "string", "value": ordinal}}]}
    return claim


class Items(unittest.TestCase):
    def item(self, **claims):
        web = FakeWeb()
        web.entities["Q1"] = {"id": "Q1", "labels": {}, "descriptions": {}, "claims": claims}
        return items(["Q1"], web)["Q1"]

    def test_an_item_gives_its_label_and_typed_values(self):
        work = items([SPARE_BELL], FakeWeb())[SPARE_BELL]
        self.assertEqual(work.label, "An Addition to the Description of the Art of Living under Water")
        self.assertEqual(work.values("P50"), ("Q9000102",))
        self.assertEqual(work.values("P577"), (1721,))
        self.assertEqual(work.values("P356"), ("10.1000/RSTL.1720.0041",))
        self.assertEqual(work.values("P999"), ())

    def test_the_best_rank_wins_and_a_deprecated_statement_is_never_used(self):
        self.assertEqual(self.item(P1=[string_claim("old", "deprecated"), string_claim("new")]).values("P1"), ("new",))
        self.assertEqual(self.item(P1=[string_claim("one"), string_claim("best", "preferred")]).values("P1"), ("best",))

    def test_a_date_less_exact_than_a_year_or_an_unknown_value_is_left_out(self):
        unknown = {"mainsnak": {"snaktype": "somevalue"}, "rank": "normal"}
        item = self.item(P577=[time_claim("+1700-00-00T00:00:00Z", precision=7), unknown])
        self.assertEqual(item.values("P577"), ())

    def test_series_ordinals_are_kept_with_the_value(self):
        item = self.item(P2093=[string_claim("B", ordinal="2"), string_claim("A", ordinal="1")])
        self.assertEqual([(row.ordinal, row.value) for row in item.statements["P2093"]], [(2, "B"), (1, "A")])

    def test_a_missing_item_is_left_out(self):
        self.assertEqual(items(["Q404"], FakeWeb()), {})

    def test_many_items_are_asked_for_in_allowed_portions(self):
        web = FakeWeb()
        items([f"Q{number}" for number in range(1, MAX_IDS_PER_REQUEST + 2)], web)
        asked = [parse_qs(urlsplit(url).query)["ids"][0].count("|") + 1 for url in web.urls]
        self.assertEqual(asked, [MAX_IDS_PER_REQUEST, 1])
        self.assertEqual(items([], web), {})
        self.assertEqual(len(web.urls), 2)

    def test_an_unusable_reply_is_an_outage_and_not_an_empty_answer(self):
        def refused(url):
            raise TransportFailed("connection refused")

        replies = {"not JSON": b"<html>busy</html>", "API error": b'{"error": {"code": "maxlag"}}',
                   "no entities": b'{"success": 1}',
                   "odd entity": json.dumps({"entities": {"Q1": {"id": "Q1", "claims": {"P1": [3]}}}}).encode()}
        fakes = {name: (lambda url, reply=reply: reply) for name, reply in replies.items()}
        for name, fetch in {**fakes, "refused": refused}.items():
            with self.subTest(name):
                with self.assertRaises(WikidataUnavailable):
                    items(["Q1"], fetch)
                with self.assertRaises(WikidataUnavailable):
                    search("diving bell", fetch)


class Notices(unittest.TestCase):
    def test_corrections_and_retractions_are_listed_by_kind(self):
        web = FakeWeb()
        self.assertEqual(listed_notices(items([BELL], web)[BELL]), ())
        self.assertEqual(listed_notices(items(["Q9000052"], web)["Q9000052"]), (f"correction:wikidata:{BELL}",))
        web.entities[BELL]["claims"]["P31"] = [{"mainsnak": {"snaktype": "value", "datavalue": {
            "type": "wikibase-entityid", "value": {"id": "Q45182324"}}}, "rank": "normal"}]
        self.assertEqual(listed_notices(items([BELL], web)[BELL]), (f"retraction:wikidata:{BELL}",))


if __name__ == "__main__":
    unittest.main()
