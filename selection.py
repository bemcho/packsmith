"""Which passing cards a field's pack keeps: checklist item 24.

An imported helper: it reads card profiles, applies the field's pack ratios and chooses. It prints
and writes nothing.
"""

from dataclasses import dataclass
from itertools import chain, combinations, product
import json
import re

from check import read_card, single_line_value
from measures import SLICE_TAGS
from shortlist import SLICE_TIER


SELECTED_TIER = int(SLICE_TIER)

# Lines of a card as `draft.skeleton` writes them; text values are escaped onto their own line.
FIELD_LINE = re.compile(r"^ +field: ([A-Z]{3}),$", re.M)
TIER_LINE = re.compile(r"^ +tier: ([0-9]+),$", re.M)
TAGS_LINE = re.compile(r'^ +tags: \[("[^\n]*")\],$', re.M)
AREA_LINE = re.compile(r"^ +area: (\w+),$", re.M)
EFFECTS_LINE = re.compile(r"^ +effects: \[(.*)\],$", re.M)
BENCH_DAY_FIELDS = re.compile(r"BenchDayDiscount\(fields: \[([A-Z, ]*)\]")
HEADROOM = "Headroom("
PER_MENDING = "RemainingPerMending("


class SelectionError(ValueError):
    """The cards cannot be selected from; the message is safe to print."""


class SelectionUnsupported(SelectionError):
    """No selection rules exist yet for this request."""


@dataclass(frozen=True)
class CardProfile:
    """What the pack ratios need from a card; `uses` pairs each area with its effects."""
    card_id: str
    field: str
    tier: int
    tags: tuple[str, ...]
    uses: tuple[tuple[str, str], ...]

    @property
    def primary_tag(self):
        return self.tags[0]

    def uses_in(self, area):
        return sum(used == area for used, _ in self.uses)

    def uses_with(self, effect):
        return sum(effect in effects for _, effects in self.uses)

    def discounts_bench_days_of(self, field):
        return any(field in fields.split(", ")
                   for _, effects in self.uses for fields in BENCH_DAY_FIELDS.findall(effects))


@dataclass(frozen=True)
class FieldLimits:
    """Caps per field and tier over the whole pack (V3 pack 3.6 check 1, fiction 6.3 and 7.4)."""
    bench_day_methods: int
    people_uses_per_headroom: int
    planet_uses_per_mending: int


# M20 adds Engineering here, together with its link planning (`choose`'s `link_plan`).
FIELD_LIMITS = {"PLA": FieldLimits(bench_day_methods=2, people_uses_per_headroom=4,
                                   planet_uses_per_mending=4)}


@dataclass(frozen=True)
class FullPack:
    """The places a field must fill, all of them, before any of its cards is signed."""
    tags: tuple[str, ...]
    cards_per_tag: int

    def is_requested_by(self, tags, keep_per_tag):
        return set(tags) == set(self.tags) and keep_per_tag == self.cards_per_tag


# The slice: two tier-2 cards for each of its tags (owner, 2026-12-15). M20 adds Engineering.
FULL_PACKS = {"PLA": FullPack(SLICE_TAGS, cards_per_tag=2)}


@dataclass(frozen=True)
class Ratio:
    name: str
    count: int
    allowed: int

    @property
    def holds(self):
        return self.count <= self.allowed

    def __str__(self):
        return f"{self.name} {self.count} of at most {self.allowed}"


@dataclass(frozen=True)
class Selection:
    chosen: tuple[CardProfile, ...]
    short: dict[str, int]  # cards still missing, by tag

    @property
    def complete(self):
        return not any(self.short.values())


def read_profile(text):
    areas, effects = AREA_LINE.findall(text), EFFECTS_LINE.findall(text)
    if len(areas) != len(effects):
        raise SelectionError("card use rows are unreadable")
    return CardProfile(
        card_id=read_card(text.encode("utf-8")).card_id,
        field=single_line_value(FIELD_LINE, text, "field"),
        tier=int(single_line_value(TIER_LINE, text, "tier")),
        tags=tuple(json.loads(f"[{single_line_value(TAGS_LINE, text, 'tags')}]")),
        uses=tuple(zip(areas, effects)))


def field_limits(field):
    if field not in FIELD_LIMITS:
        raise SelectionUnsupported(f"no selection limits for field {field} yet")
    return FIELD_LIMITS[field]


def full_pack(field):
    if field not in FULL_PACKS:
        raise SelectionUnsupported(f"no full pack is defined for field {field} yet")
    return FULL_PACKS[field]


def ratios(cards, field):
    """The field's ratios over `cards` at the selected tier.

    Bench-day Methods count whichever field the card has; Headroom counts on any use, against a
    quarter of the People uses.
    """
    limits = field_limits(field)
    in_tier = [card for card in cards if card.tier == SELECTED_TIER]
    own = [card for card in in_tier if card.field == field]
    people, planet = (sum(card.uses_in(area) for card in own) for area in ("People", "Planet"))
    return (
        Ratio(f"{field} bench-day Methods", sum(card.discounts_bench_days_of(field) for card in in_tier),
              limits.bench_day_methods),
        Ratio("Headroom uses", sum(card.uses_with(HEADROOM) for card in own),
              people // limits.people_uses_per_headroom),
        Ratio("per-Mending Planet uses", sum(card.uses_with(PER_MENDING) for card in own),
              planet // limits.planet_uses_per_mending))


def ratios_hold(cards, field):
    return all(ratio.holds for ratio in ratios(cards, field))


def count_for_tag(cards, field, tag):
    return sum(card.field == field and card.tier == SELECTED_TIER and card.primary_tag == tag
               for card in cards)


def ranked_subsets(ranks, places):
    """Every choice of at most `places` of these ranks, the empty one included."""
    return list(chain.from_iterable(combinations(ranks, size) for size in range(places + 1)))


def choose(approved, field, tags, keep_per_tag, existing_cards, link_plan=None):
    """The best-ranked combination that fills the most places inside the field's ratios.

    `approved` are the passing cards in ranked order and `existing_cards` the signed ones, which
    keep their places and count in the ratios. Both are `CardProfile`s.
    """
    if link_plan is not None:
        raise SelectionUnsupported("link planning is not available yet")
    if not ratios_hold(existing_cards, field):
        raise SelectionError(f"the approved cards already break the {field} ratios")
    places = {tag: max(0, keep_per_tag - count_for_tag(existing_cards, field, tag)) for tag in tags}
    choices = [ranked_subsets([rank for rank, card in enumerate(approved)
                               if count_for_tag([card], field, tag)], places[tag]) for tag in places]
    candidates = (sorted(chain.from_iterable(choice)) for choice in product(*choices))
    best = min((ranks for ranks in candidates
                if ratios_hold([*existing_cards, *(approved[rank] for rank in ranks)], field)),
               key=lambda ranks: (-len(ranks), ranks))
    chosen = tuple(approved[rank] for rank in best)
    return Selection(chosen, {tag: wanted - count_for_tag(chosen, field, tag)
                              for tag, wanted in places.items()})
