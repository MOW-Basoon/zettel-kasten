"""Only independently evidenced staged copies may pass a legacy migration hold."""
from __future__ import annotations

import contextlib
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wom_kit import staged_migration_reconciliation as migration
from wom_kit import staged_operation_evidence as evidence
from wom_kit import staged_cleanup as staged

try:
    from . import test_staged_migration_dependencies as helpers
except ImportError:
    import test_staged_migration_dependencies as helpers


class CompareHistory(unittest.TestCase):
    def setUp(self):
        case = self.case = helpers.StagedMigrationDependencies()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.scope.update(provider="storage", store="current", old_store="old")
        self.parent, original = case.selection("batch-selection")
        self.ready = self.child(original, case.matches[:2])
        self.later = self.child(original, case.matches[1:])
        self.claims = {}
        self.partial = self.result(1, self.ready, 1)
        self.success = self.result(2, self.later, 3, success=True)
        self.history = [self.success, self.partial]  # journal names are not ordered by time
        self.groups = {i["object_id"]: [{"remote_key": i["remote_key"]}] for i in case.matches}
        self.done = {}
        manifest = case.root / "objects/manifests/files.jsonl"
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(b"synthetic")
        for item in case.matches:
            self.done[item["path"]] = {"selection": self.parent, "item": staged.digest(item)}
            Path(item["path"]).unlink()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.provider = stack.enter_context(patch.object(migration.workflow, "_production_key_provider"))
        self.provider.return_value.use_key.side_effect = lambda root, read, **kw: read(None)
        stack.enter_context(patch.object(migration.approvals, "_authenticated_claim_document_core",
                            side_effect=lambda root, aid, key: (self.claims[aid], case.scope["archive_id"])))
        stack.enter_context(patch.object(migration.controls, "_location",
                            return_value=(case.root.parent, case.root.parent / "control/batch-selection.bin")))
        stack.enter_context(patch.object(migration.controls, "batch_receipt_reader",
                            side_effect=lambda *args: contextlib.nullcontext(None)))
        stack.enter_context(patch.object(migration.migration.preservation, "_read_manifest_groups",
                            return_value=([], self.groups)))
        stack.enter_context(patch.object(migration.migration, "_record_status", return_value=None))
        stack.enter_context(patch.object(migration.migration.restore, "_remote_location",
                            side_effect=lambda row, **kw: row))
        stack.enter_context(patch.object(migration.migration, "_batch_receipt",
                            side_effect=lambda root, p, i, k, **kw: self.done.get(i["path"]) if k == "done" else None))

    def child(self, parent, copies):
        child = deepcopy(parent)
        child.update(parent_selection_sha256=self.parent, adoption_required={})
        child["inventory"]["matches"] = copies
        key = staged.digest(child)
        self.case.save(self.case.root, key, "batch-selection", child)
        return key

    def result(self, number, sha, count, *, success=False):
        binding = migration._binding(sha)
        state = "succeeded" if success else "started"
        aid = "approval_" + str(number) * 32
        context = dict(operation=binding.operation.value, plan_sha256=binding.plan_sha256,
                       target_binding_sha256=binding.target_binding_sha256,
                       archive_identity_sha256=migration.approvals.exact_human_approval_archive_identity_sha256(
                           self.case.scope["archive_id"]))
        reference = dict(schema_version=migration.approvals.REFERENCE_SCHEMA_VERSION, approval_id=aid,
                         one_use=True, context_sha256=staged.digest(context), approval_authority_sha256=staged.digest(aid))
        self.claims[aid] = dict(reference, status=state, context=context)
        path = self.case.root / migration.approvals.CLAIMS_RELATIVE_ROOT / (aid + ".json")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"synthetic")
        output = dict(schema=migration.preparation.CLEANUP_SCHEMA, ok=success,
                      state="complete" if success else "review_required",
                      exact_human_approval_reference=reference,
                      exact_human_approval=dict(reference, status=state), already_absent_after_intent=0,
                      held_reasons={} if success else {"remote_verification_unavailable": 1},
                      deleted_count=count, local_bytes_freed=5 if not success else 19,
                      managed_folder_selected_bytes=0)
        if success:
            output.update(parent_selection_sha256=self.parent, selection_sha256=sha, failed_items=[],
                          cleanup_summary=dict(original_copy_count=4, completed_copy_count=4, remaining_copy_count=0,
                                               cleanup_held_count=0, preparation_held_count=0))
        else:
            output.update(exact_human_approval_reconciliation=dict(
                required=True, reason_code="approval_claim_reconciliation_required", automatic_retry_allowed=False))
        record = dict(terminal=True, operation_ref="op:" + staged.digest(number),
                      observed_at=f"2026-01-01T00:00:0{number}Z")
        result = dict(ok=success, exit_code=0 if success else 1)
        return migration.classify(record, result, output), record, output

    def review(self, *, parent=None, expected=None):
        review = evidence.Review(self.case.root)
        review._read = self.case.load
        review.monitor = lambda *args: None
        review.known_selections = {self.ready, self.later}
        migration.finish(review, self.history, (parent or self.parent, expected, None))
        return review

    def test_legacy_approval_and_later_subset_cover_original_without_replay(self):
        snapshot = deepcopy(self.history)
        review = self.review()
        self.assertEqual(review.holds, [])
        summary = review.comparison
        self.assertEqual(summary["linked_partial_count"], 1)
        self.assertEqual(summary["completed_copy_count"], 4)
        old = summary["operations"][self.partial[1]["operation_ref"]]
        self.assertEqual(old["selection_sha256"], self.ready)
        self.assertEqual(old["confirmed_by"], self.success[1]["operation_ref"])
        self.assertEqual(self.history, snapshot)
        self.assertNotIn(str(self.case.root), str(summary))
        public = staged._comparison({"migration_reconciliation": summary})
        self.assertNotIn(self.parent, str(public))
        self.assertNotIn("operation", str(public))

    def test_active_approval_rechecks_exact_bindings_without_opening_another_key(self):
        summary = self.review().comparison
        self.provider.reset_mock()
        claims = self.claims

        class Claim:
            def approval_integrity_reference_status(self, ref, **expected):
                row = claims[ref["approval_id"]]
                return row["status"] if expected["expected_plan_sha256"] == row["context"]["plan_sha256"] else None

        active = migration.operation_cancellation.ACTIVE_CLAIM
        token = active.set(Claim())
        try:
            self.assertEqual(self.review(expected=summary).comparison, summary)
            summary["operations"][self.partial[1]["operation_ref"]]["selection_sha256"] = self.later
            self.assertTrue(self.review(expected=summary).holds)
            self.provider.assert_not_called()
        finally:
            active.reset(token)

    def test_default_preview_is_blocked_without_disclosing_the_operation(self):
        review = evidence.Review(self.case.root)
        migration.finish(review, self.history, None)
        public = staged._blocked(review.holds)
        self.assertFalse(public["candidate_scan_performed"])
        self.assertEqual(public["blocking_operation_count"], 1)
        self.assertIn("--reconcile-migration", str(public))
        self.assertNotIn(self.partial[1]["operation_ref"], str(public))

    def test_a_complete_count_never_replaces_a_receipt_or_identifies_a_replacement(self):
        item = self.case.pending[0]
        receipt = self.done.pop(item["path"])
        self.assertTrue(self.review().holds)
        self.done[item["path"]] = dict(receipt, item=staged.digest(self.case.pending[1]))
        self.assertTrue(self.review().holds)
        self.done[item["path"]] = receipt
        Path(item["path"]).write_bytes(b"pending")
        self.assertTrue(self.review().holds)
        self.assertEqual(Path(item["path"]).read_bytes(), b"pending")

    def test_unknown_parent_wrong_target_and_wrong_ledger_each_hold(self):
        self.assertTrue(self.review(parent=self.later).holds)
        claim = self.claims[self.partial[2]["exact_human_approval"]["approval_id"]]
        before = deepcopy(claim)
        claim["context"]["target_binding_sha256"] = staged.digest("other")
        self.assertTrue(self.review().holds)
        claim.update(before)
        self.groups[self.case.ready["object_id"]][0]["remote_key"] = "another"
        self.assertTrue(self.review().holds)

    def test_receipts_alone_do_not_prove_a_subsequent_completion(self):
        self.history.remove(self.success)
        self.assertTrue(self.review().holds)
        self.success[1]["observed_at"] = "2026-01-01T00:00:00Z"
        self.history.append(self.success)
        self.assertTrue(self.review().holds)

    def test_a_later_partial_requires_its_signed_failure_report_and_exact_item(self):
        payload = self.partial[2]
        row = dict(reason_code="remote_verification_unavailable",
                   item_ref=migration.preparation._ref(self.parent, self.case.pending[0]["path"]))
        payload.update(parent_selection_sha256=self.parent, selection_sha256=self.ready, failed_items=[row],
                       cleanup_summary=dict(original_copy_count=4, completed_copy_count=1, remaining_copy_count=3,
                                            cleanup_held_count=1, preparation_held_count=2))
        self.assertTrue(self.review().holds)
        report = deepcopy(payload)
        sha = staged.digest(report)
        self.case.save(self.case.root, sha, "location-report", report)
        payload["location_report_sha256"] = sha
        self.assertEqual(self.review().holds, [])
        row["item_ref"] = migration.preparation._ref(self.parent, self.case.local["path"])
        self.assertTrue(self.review().holds)

    def test_no_two_unbound_results_may_share_one_approval_even_in_the_same_second(self):
        from wom_kit import staged_adoption_evidence as adoption
        for i in (4, 5):
            self.history.append(("adoption", dict(operation_ref="op:" + staged.digest(i)), {}))
        with patch.object(adoption, "resolve", return_value={"approval_reference": {"approval_id": "one"}}):
            review = self.review()
        self.assertEqual([h["reason_code"] for h in review.holds], ["staged_adoption_claim_ambiguous"] * 2)
        self.assertEqual(review.comparison["state"], "unverified")
        self.assertEqual(review.comparison["completed_copy_count"], 4)
        self.assertEqual(review.comparison["bounded_adoption_count"], 0)

    def test_missing_folder_is_not_a_receipt_failure(self):
        Path(self.case.scope["folder"]).rename(self.case.root.parent / "renamed")
        review = self.review()
        self.assertEqual(review.comparison["state"], "unverified")
        self.assertEqual(review.holds[0]["reason_code"], "staged_migration_path_unverified")
