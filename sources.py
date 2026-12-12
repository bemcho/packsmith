"""Build the licence-gated source shared by the drafter and checker."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit


ARXIV_ID = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})")
CC_BY = re.compile(r"https?://creativecommons\.org/licenses/by/(1\.0|2\.0|2\.5|3\.0|4\.0)/?")
CC_ZERO = re.compile(r"https?://creativecommons\.org/publicdomain/zero/1\.0/?")
METADATA_LICENCE = "CC0-1.0 (metadata)"
METADATA_LICENCE_URL = "https://creativecommons.org/publicdomain/zero/1.0/"
FACTS = ("title", "authors", "author_count", "byline", "year", "venue", "categories",
         "journal_ref", "doi", "abstract")


@dataclass(frozen=True)
class SourceBundle:
    kind: str
    mode: str
    source_id: str
    source_urls: tuple[str, ...]
    source_licence: str
    licence_evidence: dict
    metadata: dict
    metadata_licence: str
    text: str
    release: dict | None

    def canonical_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @property
    def digest(self):
        return "sha256:" + sha256(self.canonical_json().encode("utf-8")).hexdigest()


def open_licence(url):
    if match := CC_BY.fullmatch(url):
        return ("cc_by", f"CC BY {match[1]}")
    if CC_ZERO.fullmatch(url):
        return ("cc0", "CC0 1.0")
    return None


def input_mode(candidate, config):
    source_id = candidate.get("source_id", "")
    version = candidate.get("licensed_version", "")
    licence = open_licence(candidate.get("licence", ""))
    if (licence and config.get("input", {}).get(licence[0], "full-text") == "full-text"
            and ARXIV_ID.fullmatch(source_id)
            and re.fullmatch(re.escape(source_id) + r"v[1-9][0-9]*", version)):
        return "full-text"
    return "abstract-bound"


def release_input(candidate, config):
    """Use a release supplied by an independent verifier with account approval."""
    release = candidate.get("release")
    if config.get("account_data_use_confirmed") is not True or not isinstance(release, dict):
        return None
    fields = ("url", "licence_url", "credit", "text", "verified_on")
    if not all(isinstance(release.get(key), str) and release[key].strip() for key in fields):
        return None
    try:
        url = urlsplit(release["url"])
    except ValueError:
        return None
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or not open_licence(release["licence_url"])):
        return None
    return {key: release[key] for key in fields}


def source_bundle(candidate, config, papers_dir):
    source_id = candidate.get("source_id", "")
    abstract = candidate.get("abstract", "")
    if not ARXIV_ID.fullmatch(source_id) or not abstract.strip():
        raise ValueError("missing or invalid source id or abstract")

    licence = candidate.get("licence", "")
    version = candidate.get("licensed_version", "")
    urls = (f"https://arxiv.org/abs/{source_id}",)
    evidence = {"datestamp": candidate.get("datestamp", ""), "licensed_version": version}
    metadata = {key: candidate.get(key, "") for key in FACTS}
    metadata["venue"] = metadata["venue"] or metadata["journal_ref"] or "arXiv"
    text = ""
    if input_mode(candidate, config) == "full-text":
        try:
            path = papers_dir / (version + ".txt")
            # Refuse aliases, including a symlink to another cached version.
            if path.resolve() == papers_dir.resolve() / (version + ".txt") and path.is_file():
                text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, RuntimeError):
            pass
    if text.strip():
        mode = "full-text"
        source_id = version
        urls += (f"https://arxiv.org/abs/{version}",)
    else:
        mode = "abstract-bound"
        text = abstract
    return SourceBundle("arxiv", mode, source_id, urls, licence, evidence,
                        metadata, METADATA_LICENCE, text, release_input(candidate, config))
