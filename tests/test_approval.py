import json
import os
from pathlib import Path
import unittest

from approval import approval_matches, sign_card, stamp_lookup_date
from check import card_digest
from tests.curation_support import CHECKED, LOOKED_UP, ROOT, CardCase, Workshop


class Signing(CardCase):
    def test_signing_changes_just_the_two_values(self):
        stamp_lookup_date(self.card_path, LOOKED_UP)
        unsigned = self.card_path.read_bytes()
        signed = sign_card(unsigned, "fake-opus-v1", CHECKED)
        changed = [(old, new) for old, new in zip(unsigned.split(b"\n"), signed.split(b"\n"), strict=True)
                   if old != new]
        self.assertEqual(changed, [
            (b'        reviewed_by: "",', b'        reviewed_by: "fake-opus-v1",'),
            (b'        reviewed_on: "",', b'        reviewed_on: "2026-12-22",')])
        self.assertEqual(card_digest(signed), card_digest(unsigned))
        self.assertEqual(sign_card(signed, "fake-opus-v1", CHECKED), signed)

    def test_a_value_that_breaks_the_signature_line_is_refused(self):
        for model in ('fake"model', "fake\nmodel", "modèle", "back\\slash"):
            with self.subTest(model), self.assertRaises(ValueError):
                sign_card(self.card_path.read_bytes(), model, CHECKED)

    def test_the_shared_game_fixture_is_signed_byte_for_byte(self):
        game = Path(os.environ.get("PACKSMITH_GAME", ROOT.parent / "aetherfall"))
        fixture = json.loads((game / "crates/af_packsmith/tests/fixtures/approval_digest.json")
                             .read_text(encoding="utf-8"))
        signed = sign_card(fixture["unsigned_card"].encode("utf-8"), "Check Model 2.1 (fixture)", "2026-12-12")
        self.assertEqual(signed, fixture["signed_card"].encode("utf-8"))


class ApprovalContract(unittest.TestCase):
    def setUp(self):
        workshop = Workshop(self)
        workshop.add(1, "weather")
        workshop.run("--tags", "weather", "--keep-per-tag", "1")  # a full selection of one card
        self.card, self.sidecar = workshop.path(1, ".ron"), workshop.path(1, ".approval.json")
        self.approval = json.loads(self.sidecar.read_text(encoding="utf-8"))

    def matches(self, approval):
        self.sidecar.write_text(json.dumps(approval), encoding="utf-8")
        return approval_matches(self.card, self.sidecar)

    def changed(self, *path, value):
        approval = json.loads(json.dumps(self.approval))
        target = approval
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        return approval

    def test_every_key_is_required_and_no_other_is_allowed(self):
        self.assertTrue(self.matches(self.approval))
        self.assertFalse(self.matches(dict(self.approval, note="x")))
        for key in self.approval:
            with self.subTest(key):
                self.assertFalse(self.matches({name: value for name, value in self.approval.items()
                                               if name != key}))
        for name in ("check_result", "retraction"):
            for key in self.approval[name]:
                with self.subTest(f"{name}.{key}"):
                    part = {inner: value for inner, value in self.approval[name].items() if inner != key}
                    self.assertFalse(self.matches(dict(self.approval, **{name: part})))

    def test_any_changed_value_breaks_the_proof(self):
        other = "sha256:" + "0" * 64
        for path, value in (
                (("card_id",), "arxiv:2401.00002"), (("rev",), 2), (("rev",), True), (("card_digest",), other),
                (("signed_card_digest",), other), (("bundle_digest",), other), (("draft_model",), "other"),
                (("mechanical_pass",), False), (("mechanical_pass",), 1),
                (("check_result", "attempt"), 3), (("check_result", "card_digest"), other),
                (("check_result", "bundle_digest"), other), (("check_result", "model"), "other"),
                (("check_result", "model"), None), (("check_result", "date"), LOOKED_UP),
                (("check_result", "passed"), False), (("check_result", "error"), "timeout"),
                (("check_result", "cost_usd"), 0.12), (("check_result", "cost_usd"), "NaN"),
                (("check_result", "sentence_findings"), []), (("check_result", "sentence_findings"), None),
                (("retraction", "clean"), False), (("retraction", "date"), CHECKED),
                (("retraction", "notices"), ["correction:10.1/x"]), (("retraction", "evidence"), []),
                (("retraction", "error"), "failed"), (("check_result",), 5), (("retraction",), None)):
            with self.subTest(path=path, value=value):
                self.assertFalse(self.matches(self.changed(*path, value=value)))

    def test_every_required_finding_must_be_there_once_and_pass(self):
        for where in (("checklist_findings",), ("check_result", "checklist_findings")):
            rows = self.approval[where[0]] if len(where) == 1 else self.approval[where[0]][where[1]]
            for index, row in enumerate(rows):
                others = rows[:index] + rows[index + 1:]
                for name, changed in (("omit", others), ("repeat", [*rows, row]),
                                      ("fail", [*others, dict(row, status="fail")]),
                                      ("not-applicable", [*others, dict(row, status="not-applicable")]),
                                      ("no reason", [*others, dict(row, reason=" ")])):
                    with self.subTest(where=where[0], number=row["number"], change=name):
                        self.assertFalse(self.matches(self.changed(*where, value=changed)))

    def test_changed_unsigned_or_missing_files_do_not_match(self):
        signed = self.card.read_bytes()
        for name, data in (("a byte", signed + b" "), ("a revision", signed.replace(b"rev: 1,", b"rev: 2,")),
                           ("a date", signed.replace(LOOKED_UP.encode(), CHECKED.encode())),
                           ("unsigned", signed.replace(b'"fake-opus-v1"', b'""')), ("not a card", b"\xff")):
            with self.subTest(name):
                self.assertNotEqual(data, signed)
                self.card.write_bytes(data)
                self.assertFalse(approval_matches(self.card, self.sidecar))
        self.card.write_bytes(signed)
        self.sidecar.write_text("{", encoding="utf-8")
        self.assertFalse(approval_matches(self.card, self.sidecar))
        self.sidecar.unlink()
        self.assertFalse(approval_matches(self.card, self.sidecar))


if __name__ == "__main__":
    unittest.main()
