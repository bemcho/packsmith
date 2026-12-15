from dataclasses import replace
import unittest

from approval import with_lookup_date
from selection import (
    FIELD_LIMITS, FULL_PACKS, CardProfile, FullPack, SelectionError, SelectionUnsupported, choose, full_pack,
    ratios, read_profile,
)
from tests.curation_support import CARD, LOOKED_UP, TAGS, unsigned_card_text


def profile(number, tag, *effects, field="PLA", tier=2):
    """A card with one use in each of three areas; `effects` are (area, effect) pairs."""
    chosen = dict(effects)
    return CardProfile(f"c{number}", field, tier, (tag,),
                       tuple((area, chosen.get(area, "")) for area in ("Science", "People", "Planet")))


BENCH_DAY = ("Science", "BenchDayDiscount(fields: [PLA], tiers: [2, 3], percent: 15)")
HEADROOM = ("People", "Headroom(20)")
PER_MENDING = ("Planet", "RemainingPerMending(2)")


class FullPacks(unittest.TestCase):
    def test_the_planetary_pack_is_two_cards_for_each_of_three_tags(self):
        self.assertEqual(full_pack("PLA"), FullPack(("weather", "climate", "giant-planets"), 2))

    def test_every_field_with_a_pack_has_its_limits(self):
        self.assertEqual(FULL_PACKS.keys(), FIELD_LIMITS.keys())
        with self.assertRaisesRegex(SelectionUnsupported, "ENG"):
            full_pack("ENG")

    def test_only_exactly_the_packs_tags_and_number_are_the_pack(self):
        pack = full_pack("PLA")
        self.assertTrue(pack.is_requested_by(["climate", "weather", "giant-planets", "weather"], 2))
        for tags, keep_per_tag in ((TAGS, 1), (TAGS, 3), (TAGS[:2], 2), ((*TAGS, "recovery"), 2)):
            with self.subTest(tags=tags, keep_per_tag=keep_per_tag):
                self.assertFalse(pack.is_requested_by(tags, keep_per_tag))


class Choose(unittest.TestCase):
    def choose(self, cards, existing=(), tags=TAGS, keep=2):
        selection = choose(cards, "PLA", tags, keep, existing)
        return [card.card_id for card in selection.chosen], selection.short

    def six(self, *changed):
        cards = {number: profile(number, tag) for number, tag in enumerate(
            ("weather", "weather", "climate", "climate", "giant-planets", "giant-planets"), 1)}
        cards.update({int(card.card_id[1:]): card for card in changed})
        return list(cards.values())

    def test_two_per_tag_in_ranked_order(self):
        cards = [*self.six(), profile(7, "weather")]
        self.assertEqual(self.choose(cards), (["c1", "c2", "c3", "c4", "c5", "c6"],
                                              dict.fromkeys(TAGS, 0)))

    def test_each_planetary_limit_moves_the_choice_to_an_alternate(self):
        spare = profile(7, "climate")
        for name, effect, allowed in (("bench-day Methods", BENCH_DAY, 2), ("Headroom", HEADROOM, 1),
                                      ("per-Mending", PER_MENDING, 1)):
            with self.subTest(name):
                tags = ("weather", "weather", "climate")
                limited = [profile(number, tags[number - 1], effect) for number in range(4 - allowed, 4)]
                within = self.six(*limited)
                self.assertEqual(self.choose([*within, spare])[0], ["c1", "c2", "c3", "c4", "c5", "c6"])
                over = self.six(*limited, profile(3 - allowed, tags[2 - allowed], effect))
                self.assertEqual(self.choose([*over, spare])[0], ["c1", "c2", "c4", "c5", "c6", "c7"])

    def test_one_in_four_counts_only_the_relevant_uses(self):
        three, four = ([profile(1, "weather", HEADROOM), *(profile(n, "climate") for n in range(2, size + 1))]
                       for size in (3, 4))
        self.assertFalse(all(ratio.holds for ratio in ratios(three, "PLA")))
        self.assertTrue(all(ratio.holds for ratio in ratios(four, "PLA")))
        horizon = replace(profile(1, "weather"), uses=(("Horizon", "Headroom(20)"),))
        self.assertFalse(all(ratio.holds for ratio in ratios([horizon, *three[1:]], "PLA")))

    def test_existing_cards_fill_places_and_count_against_the_limits(self):
        existing = [profile(1, "weather", BENCH_DAY), profile(2, "weather", BENCH_DAY)]
        cards = [profile(3, "weather"), profile(4, "climate", BENCH_DAY), profile(5, "climate")]
        self.assertEqual(self.choose(cards, existing),
                         (["c5"], {"weather": 0, "climate": 1, "giant-planets": 2}))

    def test_a_shortfall_is_reported_by_tag(self):
        self.assertTrue(choose(self.six(), "PLA", TAGS, 2, []).complete)
        self.assertFalse(choose(self.six()[:5], "PLA", TAGS, 2, []).complete)
        chosen, short = self.choose(self.six()[:5])
        self.assertEqual((chosen, short), (["c1", "c2", "c3", "c4", "c5"],
                                           {"weather": 0, "climate": 0, "giant-planets": 1}))

    def test_other_tiers_fields_and_tags_are_not_selected(self):
        cards = [profile(1, "weather", tier=3), profile(2, "weather", field="ENG"), profile(3, "recovery")]
        self.assertEqual(self.choose(cards)[0], [])

    def test_fields_and_link_plans_without_limits_are_refused(self):
        with self.assertRaisesRegex(SelectionUnsupported, "ENG"):
            choose([], "ENG", TAGS, 2, [])
        with self.assertRaises(SelectionUnsupported):
            choose([], "PLA", TAGS, 2, [], link_plan={"L1": ("a", "b")})

    def test_existing_cards_outside_the_limits_stop_the_selection(self):
        existing = [profile(number, "weather", BENCH_DAY) for number in range(3)]
        with self.assertRaisesRegex(SelectionError, "already"):
            self.choose([], existing)

    def test_the_profile_comes_from_the_card_text(self):
        text = with_lookup_date(unsigned_card_text(), LOOKED_UP)
        card = read_profile(text)
        self.assertEqual((card.card_id, card.field, card.tier, card.tags), (CARD, "PLA", 2, ("weather",)))
        self.assertEqual([area for area, _ in card.uses], ["Science", "People", "Planet", "Common"])
        with self.assertRaises(ValueError):
            read_profile(text.replace("        tier: 2,\n", ""))


if __name__ == "__main__":
    unittest.main()
