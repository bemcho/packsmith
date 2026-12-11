import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sources import input_mode, source_bundle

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
