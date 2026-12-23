"""Letter 197. Explicit human answers can follow an unchanged mint preview."""

from __future__ import annotations

import json
import unittest
from copy import deepcopy
from pathlib import Path

from wom_kit import archive_services, mcp_server
from wom_kit.mint_content_review import mint_content_review_fields
from wom_kit.operation_approval_binding import mint_zet_approval_binding

import test_v0430_letter163 as mint_gate


OPTION = "--expected-content-review-sha256"
KEY = "content_review_sha256"
ITEMS = ["one_clear_purpose", "sensitive_content_reviewed"]


class MintContentReviewTests(unittest.TestCase):
    def setUp(self):
        # Uses a disposable archive, test key provider and simulated native approval.
        self.gate = mint_gate.Letter163MintGateTests("setUp")
        self.gate.setUp()
        self.addCleanup(self.gate.doCleanups)
        self.root = self.gate.root

    def human_draft(self) -> Path:
        draft = self.gate.fixture.write_historical_human_draft(
            title="Garden diary for January",
            body="I planted the first seeds indoors while waiting for the garden soil to thaw after the snow.",
            abstract="The first seeds of January are growing indoors.",
            facets={"record_type": "note"},
            draft_id="zet_20260810_121_garden",
            created_at="2026-08-10T12:20:00+09:00",
        )
        path = self.root / draft["path"]
        path.write_bytes(path.read_bytes().replace(b"kind: fleeting_capture", b"kind: record_note"))
        archive_services.index_archive(self.root)
        return path

    def check(self, path: Path, *args: str) -> dict:
        return self.gate.run_cli(*self.gate.mint_args(path)[:4], "--dry-run", *args)[1]

    def test_explicit_answers_change_status_only_and_key_is_neither_permission_nor_receipt(self):
        path = self.human_draft()
        args = self.gate.mint_args(path)
        first = self.check(path)
        self.assertFalse(first["ok"])
        key = first[KEY]
        self.assertRegex(key, "^[a-f0-9]{64}$")
        review = first["content_review"]
        self.assertEqual(review["pending_affirmations"], ITEMS)
        self.assertEqual(review["provided_affirmations"], [])
        self.assertEqual(review["recorded_affirmations"], [])
        self.assertFalse(review["execution_permission_is_content_review"])
        self.assertEqual(review["reuse_option"], OPTION)
        self.assertTrue(all(review["review_reasons"][item] for item in ITEMS + ["abstract"]))
        self.assertFalse(self.check(path, OPTION, key)["ok"])
        mcp = mcp_server.tool_mint_zettel_check({"archive_root": str(self.root), "path": args[3]})
        self.assertEqual(mcp["structuredContent"][KEY], key)
        code, ready = self.gate.run_cli(*args, "--dry-run", OPTION, key)
        self.assertEqual(code, 0, ready["blockers"])
        self.assertEqual(ready[KEY], key)
        self.assertEqual(ready["content_review"]["pending_affirmations"], [])
        self.assertEqual(ready["content_review"]["provided_affirmations"], ITEMS)
        old_shape = {k: v for k, v in ready.items() if k not in {KEY, "content_review"}}
        self.assertEqual(mint_zet_approval_binding(ready), mint_zet_approval_binding(old_shape))
        self.assertNotIn(KEY, ready["receipt_preview"])
        self.assertNotIn("content_review", ready["receipt_preview"])
        self.assertEqual(self.gate.native.calls, 0)
        code, result = self.gate.run_cli(*args, "--approve", OPTION, key)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.gate.native.calls, 1)
        receipt = result["receipt"]
        self.assertEqual([a["item_id"] for a in receipt["affirmations"]], ITEMS)
        self.assertEqual(receipt["abstract_review_basis"]["review_status"], "reviewed_at_publication")
        self.assertNotIn(key, json.dumps(receipt))
        self.assertNotIn("content_review", receipt)

    def test_changed_material_and_malformed_keys_stop_before_any_claim_or_dialog(self):
        path = self.human_draft()
        original = path.read_bytes()
        key = self.check(path)[KEY]
        before = list((self.root / mint_gate.CLAIMS).glob("approval_*.json"))
        args = self.gate.mint_args(path)
        for change in (
            original + b"\nA new fact about the garden.\n",
            original.replace(b"The first seeds", b"The last seeds"),
            original.replace(b"person:legacy-fixture", b"person:other"),
            original.replace(b"scope: private", b"scope: restricted"),
        ):
            with self.subTest(change=change[-20:]):
                self.assertNotEqual(change, original)
                path.write_bytes(change)
                code, result = self.gate.run_cli(*args, "--approve", OPTION, key)
                self.assertEqual(code, 1)
                self.assertEqual(result["reason_codes"], ["mint_content_review_sha256_mismatch"])
                self.assertEqual(result["files_written"], [])
                self.assertEqual(path.read_bytes(), change)
                self.assertNotIn(key, json.dumps(result))
                self.assertNotIn(mint_gate.REVIEWER, json.dumps(result))
        for supplied in (key, "", "private-canary-value"):
            blocked = self.check(path, OPTION, supplied)
            self.assertEqual(blocked["reason_codes"], ["mint_content_review_sha256_mismatch"])
            self.assertNotIn("private-canary-value", json.dumps(blocked))
        self.assertEqual(self.gate.native.calls, 0)
        self.assertEqual(list((self.root / mint_gate.CLAIMS).glob("approval_*.json")), before)
        self.assertFalse((self.root / "zettels" / path.name).exists())

    def test_binding_includes_archive_draft_destination_questions_warnings_and_source_plan(self):
        preview = self.check(self.human_draft())
        receipt = preview["receipt_preview"]
        self.assertNotEqual(mint_content_review_fields(self.root.parent, receipt)[KEY], preview[KEY])
        for fields, name in (
            ((), "archive_id"), (("source",), "path"), (("target",), "path"),
            (("checklist", 0), "question"), (("checklist", 0), "required"),
            ((), "source_fidelity_publication_plan_sha256"), ((), "warnings"),
        ):
            with self.subTest(fields=fields, name=name):
                changed = deepcopy(receipt)
                node = changed
                for part in fields:
                    node = node[part]
                node[name] = ["private-canary-value"] if name == "warnings" else "private-canary-value"
                output = mint_content_review_fields(self.root, changed)
                self.assertNotEqual(output[KEY], preview[KEY])
                self.assertNotIn("private-canary-value", json.dumps(output))
                self.assertNotIn("January", json.dumps(output))
                self.assertNotIn("legacy-fixture", json.dumps(output))

    def test_recorded_truth_and_explicit_false_are_preserved_and_legacy_needs_its_own_answer(self):
        path = self.human_draft()
        frontmatter, body = archive_services.require_readable_zettel_content(path)
        frontmatter["mint"] = {"checklist": {ITEMS[0]: True}}
        frontmatter["promotion"]["checklist"] = {ITEMS[1]: False}
        frontmatter["provenance"]["creation_mode"] = "ai_assisted"
        path.write_text("---\n" + archive_services.dump_yaml(frontmatter) + "---\n\n" + body, encoding="utf-8")
        archive_services.index_archive(self.root)
        first = self.check(path)
        legacy = "legacy_source_fidelity_reviewed"
        self.assertEqual(first["content_review"]["recorded_affirmations"], ITEMS[:1])
        self.assertEqual(first["content_review"]["pending_affirmations"], [legacy])
        code, result = self.gate.run_cli(
            *self.gate.mint_args(path), "--affirm", legacy, "--dry-run", OPTION, first[KEY]
        )
        self.assertEqual(code, 1)
        self.assertEqual(result[KEY], first[KEY])
        self.assertEqual(result["content_review"]["provided_affirmations"], [legacy])
        self.assertEqual(result["content_review"]["pending_affirmations"], [])
        self.assertTrue(any(ITEMS[1] in blocker for blocker in result["blockers"]))
        self.assertEqual(self.gate.native.calls, 0)

    def test_content_review_does_not_override_fidelity_plan_or_warnings(self):
        path = self.gate.fidelity_draft()
        args = self.gate.mint_args(path)
        key = self.check(path)[KEY]
        code, result = self.gate.run_cli(*args, "--approve", OPTION, key)
        self.assertEqual(code, 1)
        self.assertEqual(result["reason_codes"], ["mint_source_fidelity_plan_sha256_required"])
        path.write_bytes(path.read_bytes() + b"\nAn extra paragraph typed by hand after approval.\n")
        archive_services.index_archive(self.root)
        changed = self.check(path)
        self.assertNotEqual(changed[KEY], key)
        self.assertTrue(changed["content_review"]["warnings_require_review"])
        args.remove("--allow-warnings")
        code, result = self.gate.run_cli(
            *args, "--approve", OPTION, changed[KEY],
            "--expected-source-fidelity-plan-sha256", changed["current_source_fidelity_plan_sha256"],
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["reason_codes"], ["mint_warning_override_required"])
        self.assertEqual(self.gate.native.calls, 0)
