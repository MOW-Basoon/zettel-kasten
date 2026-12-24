"""No-network reconciliation of signed, legacy formal-adoption evidence."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_object_storage_adoption as adoption_tests
from test_v0421_lifecycle_batches_exact_approval import _KeyProvider
from wom_kit import activity_cleanup as activity
from wom_kit import exact_human_approval as approvals
from wom_kit import exact_human_approval_workflow as workflow
from wom_kit import object_storage_adoption as adoption
from wom_kit import operation_control as operations
from wom_kit import staged_adoption_evidence as evidence
from wom_kit.exact_human_approval_windows import _ExactHumanApprovalDecision
from wom_kit.operation_cancellation import claim_scope


class StagedAdoptionEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        fixtures = adoption_tests.ObjectStorageFormalAdoptionPlanTests()
        self.root = fixtures._root(folder).resolve()
        self.row = fixtures._row(
            b"retained", logical_key="original", mime="application/octet-stream",
            locations=[{"provider": "object_storage", "availability": "declared_uploaded"}],
        )
        fixtures._write_rows(self.root, [self.row])
        self.remote = "originals/retained"
        key_map = fixtures._write_map(folder, [{"sha256": self.row["sha256"], "remote_key": self.remote}])
        self.plan = adoption.plan_object_storage_formal_adoption(
            self.root, key_map_path=key_map, store_ref="storage:account:test",
            selected_object_ids=frozenset({self.row["object_id"]}),
        )
        self.context = adoption.object_storage_formal_adoption_context(self.plan, reviewer_claim="person:test-operator")
        self.now = datetime(2026, 11, 11, 1, 2, 3, 900000, tzinfo=timezone.utc)
        self.claim = self._claim()
        self.claim_path = self.root / approvals.CLAIMS_RELATIVE_ROOT / (self.claim.approval_id + ".json")
        # Exercise a real approved domain writer up to the unavailable provider.
        with self.assertRaises(adoption.ObjectStorageAdoptionError) as raised:
            adoption._apply_core(self.plan, self.claim, context=self.context, transport_factory=lambda: None)
        self.assertEqual(raised.exception.code, "object_storage_adoption_remote_unavailable")
        self.control = self.root / adoption._control_relative(self.context.plan_sha256)
        self.parent = {
            "schema": "wom-kit/migration-offload-verified/v1",
            "scope": {"archive_id": self.plan.archive_id, "store": self.plan.store_ref,
                      "provider": self.plan.provider_kind, "batch_key_map_sha256": self.plan.key_map_sha256},
            "inventory": {"matches": [{"object_id": self.row["object_id"], "remote_key": self.remote,
                                       "size": self.row["size_bytes"]}]},
            "adoption_required": {self.row["object_id"]: self.remote},
        }
        self.review = SimpleNamespace(root=self.root, watched={}, protected_objects=set())
        provider = patch.object(workflow, "_production_key_provider", return_value=_KeyProvider())
        self.provider = provider.start()
        self.addCleanup(provider.stop)
        self._record()

    def _claim(self, when=None):
        decision = _ExactHumanApprovalDecision(
            approved=True, synthetic_acknowledged=False, reason_code="exact_human_approval_approved",
            plan_sha256=self.context.plan_sha256, target_binding_sha256=self.context.target_binding_sha256,
        )
        claim = approvals._claim_exact_human_approval_core(
            self.root, self.context, decision, bytes(range(32)), clock=lambda: when or self.now,
        )
        self.addCleanup(claim.close)
        return claim

    def _record(self):
        command = "object-storage-offload"
        relative = operations.ARCHIVE_OUTPUT_PREFIX + "legacy.json"
        with patch.object(operations, "_utc_now", return_value="2026-11-11T01:02:03Z"):
            run = operations.OperationRunJournal.prepare(
                self.root, output_relative=relative, command=command, run_id="a" * 32,
            )
            self.addCleanup(run.close)
            self.payload = {
                "schema": "wom-kit/cli-error/v0.1", "ok": False, "state": "blocked", "status_class": "blocked",
                "command": command, "lifecycle_action": "object_storage_bytes_offload", "error_class": "policy",
                "reason_codes": ["exact_human_approval_state_unknown"], "blockers": [], "exit_code": 1,
                "effects_state": "unknown", "files_written": [], "private_values_echoed": False,
                "cause_stage": "domain_writer", "cause_code": "object_storage_adoption_remote_unavailable",
                "operation_ref": run.operation_ref, "operation": run.metadata(),
                "cli_execution": {"status": "completed", "run_id": run.run_id, "command": command,
                                  "result_available": True, "exit_code": 1},
                "cli_output_artifact": {"command": command, "operation": run.metadata(), "path": relative},
            }
            path = self.root / relative
            path.write_bytes(activity.encoded(self.payload))
            self.assertTrue(run.complete(exit_code=1, result_available=True, result_ok=False, result_path=path))
        self.journal = run.journal_path
        self.record = operations._read_journal(self.journal, self.root)[-1]

    def resolve(self, *, expected=None):
        return evidence.resolve(self.review, self.record, self.payload, activity.digest(self.parent),
                                self.parent, expected=expected)

    def test_signed_scope_and_direct_recheck_do_not_settle_or_repeat_approval(self):
        stale = self._claim(self.now - timedelta(days=1))
        paths = self.claim_path, self.control, self.journal
        before = {path: path.read_bytes() for path in paths}
        proof = self.resolve()
        self.assertEqual(self.review.protected_objects, {self.row["object_id"]})
        self.assertTrue(set(paths) <= self.review.watched.keys())
        self.assertEqual(proof["approval_reference"], self.claim.public_reference())
        for value in (self.remote, str(self.root), "person:test-operator", self.row["object_id"], self.plan.store_ref):
            self.assertNotIn(value, json.dumps(proof))
        self.provider.reset_mock()
        with patch.object(evidence.claims, "list_exact_human_approval_claims", side_effect=AssertionError):
            with claim_scope(stale):
                self.assertEqual(self.resolve(expected=proof), proof)
                self.provider.assert_not_called()
            self.assertEqual(self.resolve(expected=proof), proof)
        self.assertEqual(before, {path: path.read_bytes() for path in paths})
        self.assertEqual(self.claim.status, "started")

    def test_unknown_or_contradictory_output_is_not_this_failure(self):
        original = self.payload
        for change in ({"cause_code": "object_storage_adoption_remote_mismatch"},
                       {"cause_stage": "approval"}, {"deleted_count": 1}, {"effects_state": "none"},
                       {"parent_selection_sha256": activity.digest(self.parent)}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^staged_adoption_result_invalid$"):
                self.payload = {**original, **change}
                self.resolve()
        self.assertFalse(self.review.protected_objects)

    def test_ambiguous_and_missing_started_claims_remain_blocked(self):
        other = self._claim()
        with self.assertRaisesRegex(ValueError, "^staged_adoption_claim_ambiguous$"):
            self.resolve()
        for claim in (self.claim, other):
            claim.finalize_failed("operator_abandoned_before_domain_write")
        with self.assertRaisesRegex(ValueError, "^staged_adoption_claim_missing$"):
            self.resolve()
        self.assertFalse(self.review.protected_objects)

    def test_approval_change_or_corrupt_claim_is_not_reused(self):
        proof = self.resolve()
        active = self._claim(self.now + timedelta(days=1))
        self.claim.finalize_failed("operator_abandoned_before_domain_write")
        with claim_scope(active), self.assertRaisesRegex(ValueError, "^staged_adoption_claim_unverified$"):
            self.resolve(expected=proof)
        self.claim_path.write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "^staged_adoption_claim_unverified$"):
            self.resolve()

    def test_matching_count_and_archive_do_not_replace_exact_map_key_size_and_scope(self):
        for obj, name, mismatch in (
            (self.parent["scope"], "batch_key_map_sha256", "sha256:" + "1" * 64),
            (self.parent["scope"], "store", "storage:account:other"),
            (self.parent["inventory"]["matches"][0], "size", self.row["size_bytes"] + 1),
            (self.parent["inventory"]["matches"][0], "remote_key", "other/" + self.row["sha256"]),
            (self.parent, "adoption_required", {}),
        ):
            with self.subTest(field=name), patch.dict(obj, {name: mismatch}):
                with self.assertRaisesRegex(ValueError, "^staged_adoption_scope_mismatch$"):
                    self.resolve()
        self.assertFalse(self.review.protected_objects)

    def test_replaced_control_or_recomputed_unsigned_checksum_cannot_extend_the_claim(self):
        proof = self.resolve()
        raw = self.control.read_bytes()
        replacement = self.control.with_suffix(".new")
        replacement.write_bytes(raw)
        replacement.replace(self.control)
        with self.assertRaisesRegex(ValueError, "^staged_adoption_evidence_changed$"):
            self.resolve(expected=proof)
        self.review.watched.clear()
        control = json.loads(raw)
        control.pop("control_sha256")
        control["manifest"]["operation_evidence"]["counts"]["formal_adoption_planned_count"] = 999
        control["control_sha256"] = adoption._sha(control)
        self.control.write_bytes(activity.encoded(control))
        with self.assertRaisesRegex(ValueError, "^staged_adoption_manifest_unverified$"):
            self.resolve()

    def test_ledger_drift_and_missing_control_are_distinct_holds(self):
        proof = self.resolve()
        self.row["logical_key"] = "changed"
        (self.root / "objects/manifests/files.jsonl").write_text(json.dumps(self.row) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "^staged_adoption_manifest_unverified$"):
            self.resolve(expected=proof)
        self.control.unlink()
        with self.assertRaisesRegex(ValueError, "^staged_adoption_manifest_missing$"):
            self.resolve(expected=proof)
