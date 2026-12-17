"""Read Wikidata items and searches. Its structured data is CC0; no other text of the site is used.

An imported helper: `fetch(url)` returns the reply or raises, as `SourceClient.get` does. Anything but
a usable reply raises `WikidataUnavailable`, so an outage is never taken for an empty answer. Only
`ServerBusy` passes through: it ends the run, so that Wikidata is not asked again.
"""

from dataclasses import dataclass
from http.client import HTTPException
import json
import re
from urllib.parse import urlencode

from harvest import ServerBusy
from sources import SourceUnavailable


WIKIDATA = "Wikidata"
API = "https://www.wikidata.org/w/api.php"
LANGUAGE = "en"
MAX_IDS_PER_REQUEST = 50  # wbgetentities' own limit
SEARCH_RESULTS = 20
ITEM_ID = re.compile(r"Q[1-9][0-9]*")
YEAR_PRECISION = 9
YEAR = re.compile(r"([+-][0-9]+)-")

SERIES_ORDINAL = "P1545"
INSTANCE_OF = "P31"
RETRACTED_PAPER = "Q45182324"
NOTICE_PROPERTIES = {"P5824": "retraction", "P2507": "correction"}  # is retracted by; corrigendum / erratum


class WikidataUnavailable(SourceUnavailable):
    """Wikidata gave no usable answer, which says nothing about the item."""


@dataclass(frozen=True)
class Statement:
    value: str | int  # an item id, a text or a year
    ordinal: int | None


@dataclass(frozen=True)
class Item:
    item_id: str
    label: str
    description: str
    statements: dict[str, tuple[Statement, ...]]

    def values(self, prop):
        return tuple(statement.value for statement in self.statements.get(prop, ()))


def item_page(item_id):
    return f"https://www.wikidata.org/wiki/{item_id}"


def read_reply(query, fetch):
    try:
        reply = json.loads(fetch(f"{API}?{urlencode({**query, 'format': 'json'})}"))
    except ServerBusy:
        raise
    except (SourceUnavailable, OSError, HTTPException, ValueError, RecursionError) as error:
        raise WikidataUnavailable("Wikidata look-up failed") from error
    if not isinstance(reply, dict) or "error" in reply:
        raise WikidataUnavailable("Wikidata refused the look-up")
    return reply


def search(words, fetch):
    """The ids of the items that a search for these words finds, best first."""
    reply = read_reply({"action": "query", "list": "search", "srnamespace": 0, "srlimit": SEARCH_RESULTS,
                        "srsearch": words}, fetch)
    try:
        found = [result["title"] for result in reply["query"]["search"]]
        return tuple(title for title in found if ITEM_ID.fullmatch(title))
    except (KeyError, TypeError) as error:
        raise WikidataUnavailable("Wikidata search reply is malformed") from error


def items(item_ids, fetch):
    """The items by id; one that Wikidata does not hold under that id is left out."""
    wanted, found = list(dict.fromkeys(item_ids)), {}
    for start in range(0, len(wanted), MAX_IDS_PER_REQUEST):
        portion = wanted[start:start + MAX_IDS_PER_REQUEST]
        reply = read_reply({"action": "wbgetentities", "ids": "|".join(portion), "languages": LANGUAGE,
                            "props": "labels|descriptions|claims"}, fetch)
        try:
            found.update((item_id, read_item(reply["entities"][item_id])) for item_id in portion
                         if item_id in reply["entities"] and "missing" not in reply["entities"][item_id])
        except (KeyError, TypeError, AttributeError, ValueError) as error:
            raise WikidataUnavailable("Wikidata item reply is malformed") from error
    return found


def read_item(entity):
    statements = {prop: tuple(filter(None, map(read_statement, best_ranked(claims))))
                  for prop, claims in dict(entity.get("claims") or {}).items()}
    return Item(entity["id"], text_in(entity.get("labels")), text_in(entity.get("descriptions")), statements)


def text_in(texts):
    return " ".join(texts[LANGUAGE]["value"].split()) if texts and LANGUAGE in texts else ""


def best_ranked(claims):
    """The preferred claims if there are any, else the normal ones; a deprecated claim is known to be wrong."""
    preferred = [claim for claim in claims if claim["rank"] == "preferred"]
    return preferred or [claim for claim in claims if claim["rank"] == "normal"]


def read_statement(claim):
    value = snak_value(claim["mainsnak"])
    if value is None:
        return None
    ordinals = [snak_value(snak) for snak in claim.get("qualifiers", {}).get(SERIES_ORDINAL, ())]
    return Statement(value, int(ordinals[0]) if ordinals and str(ordinals[0]).isdecimal() else None)


def snak_value(snak):
    """The value as an id, a text or a year; None when it is unknown, of another type or vaguer than a year."""
    if snak["snaktype"] != "value":
        return None
    kind, value = snak["datavalue"]["type"], snak["datavalue"]["value"]
    if kind == "wikibase-entityid":
        return value["id"]
    if kind == "string":
        return " ".join(value.split())
    if kind == "monolingualtext":
        return " ".join(value["text"].split())
    if kind == "time" and value["precision"] >= YEAR_PRECISION:
        return int(YEAR.match(value["time"])[1])
    return None


def listed_notices(item):
    """`<kind>:wikidata:<id>` for each correction or retraction that the item itself states."""
    notices = [f"{kind}:wikidata:{notice}" for prop, kind in NOTICE_PROPERTIES.items()
               for notice in item.values(prop)]
    if RETRACTED_PAPER in item.values(INSTANCE_OF):
        notices.append(f"retraction:wikidata:{item.item_id}")
    return tuple(notices)
