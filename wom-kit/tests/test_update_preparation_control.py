"""Bound v0.4.82 update output and today's project lock are separate evidence."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import test_operation_control as fixtures
from wom_kit import operation_control as control
from wom_kit import project_update_transaction as tx


def failed_preparation():
    return {
        "mode": "approve",
        "status": "failed_rollback_incomplete",
        "target": {"tag": "v0.4.82"},
        "blockers": ["private-detail", "project_runtime_candidate_cleanup_unverified"],
        "blocker_codes": [
            "project_version_update_blocked",
            "project_runtime_repository_identity_rate_limited",
        ],
        "rollback": {"lock_removed": False, "prepared_runtime_bundle_removed": False},
        "source_mirror": {
            "source_checkout_change_attempted": False,
            "runtime_source_rematerialization_attempted": False,
        },
        "project_runtime": {"launcher_write_attempted": False},
        "pins": {"written_paths": [], "write_attempted_paths": []},
        "receipt": {"written": False},
    }


def cancelled_preparation():
    return {
        "status": "preapproval_scaffold_cancelled",
        "update_completed": False,
        "fresh_approval_required": True,
        "preapproval_recovery": {
            "kind": "interrupted_runtime_preparation_cancelled",
            "lock_absence_verified_after_recovery": True,
            "domain_writer_entered": False,
        },
    }


class UpdatePreparationControlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "project"
        self.fixtures = fixtures.OperationControlTests()

    def reserve(self, *, target="v0.4.82", created_at=None):
        reserved = tx.ReservedProjectUpdateTransaction.reserve(
            self.root, project_identity_sha256=tx.sha256_bytes(b"test-project"),
            requested_target_tag=target, created_at=created_at or control._utc_now(),
        )
        reserved.acquire_lock()
        artifacts = reserved.runtime_candidate_path / "runtime-artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / "project-runtime-supply-lock.json").write_bytes(b"private-detail")
        return reserved

    def complete(self, payload, *, ok=False, name="failed", reserve=False):
        journal, output = self.fixtures.start_journal(
            self.root,
            command="project-version-update",
            relative=f".zettel-kasten/diagnostics/{name}.json",
        )
        if reserve:
            self.reserved = self.reserve()
        code = 0 if ok else 1
        self.fixtures.write_result(
            journal, output, ok=ok, exit_code=code, payload_fields=payload,
        )
        self.assertTrue(journal.complete(
            exit_code=code, result_available=True, result_ok=ok, result_path=output,
        ))
        return journal

    def views(self, journal):
        ref = journal.operation_ref
        return [
            control.inspect_operation(self.root, ref),
            control.wait_operation(self.root, ref, 1),
            control.recovery_plan(self.root, ref),
        ]

    def snapshot(self):
        return {p: p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def test_locked_preparation_advises_verification_without_operation_resume(self):
        old = self.complete({"status": "updated_restart_required"}, ok=True, name="old")
        failed = self.complete(failed_preparation(), reserve=True)
        before = self.snapshot()
        self.assertIsNone(control.discover_pending_project_update_terminal_delivery(self.root))
        for result in self.views(failed):
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["state"], "completed_result_available")
            self.assertEqual(result["command_outcome"], "finished_not_successful")
            self.assertTrue(result["control"]["recovery_required"])
            self.assertFalse(result["control"]["journal_recovery_required"])
            self.assertTrue(result["control"]["project_update_resume_for_verification"])
            self.assertEqual(result["control"]["resume_scope"], "operation_control_only")
            self.assertFalse(result["control"]["resume_supported"])
            self.assertTrue(result["control"]["project_update_recovery_required"])
            domain = result["result"]["domain"]
            self.assertIn("project_runtime_repository_identity_rate_limited",
                          domain["blocker_codes"])
            self.assertTrue(domain["observed_version_update_lock_present"])
            recovery = domain["preparation_recovery"]
            self.assertEqual(recovery["status"], "locked_preparation_candidate")
            self.assertEqual(recovery["layout_hint"], "supply_only")
            self.assertFalse(recovery["transaction_binding_verified"])
            self.assertFalse(recovery["cleanup_authorized"])
            self.assertFalse(recovery["automatic_retry_allowed"])
            actions = " ".join(result["next_safe_actions"])
            self.assertIn("--resume --affirm-external-writers-quiescent --format json", actions)
            self.assertIn("stdout", actions)
            self.assertNotIn("--dry-run", actions)
            self.assertNotIn("--target", actions)
            text = json.dumps(result)
            self.assertNotIn("private-detail", text)
            self.assertNotIn(self.reserved.transaction_ref, text)
            self.assertNotIn(self.reserved.reservation.ownership_nonce, text)
        history = control.inspect_operation(self.root, old.operation_ref)
        self.assertEqual(history["command_outcome"], "finished_succeeded")
        self.assertTrue(history["result"]["domain"]["observed_version_update_lock_present"])
        self.assertIn("earlier operation", " ".join(history["next_safe_actions"]))
        self.assertEqual(before, self.snapshot())

    def test_unknown_lock_and_changed_layout_never_suggest_resume(self):
        failed = self.complete(failed_preparation(), reserve=True)
        (self.reserved.runtime_candidate_path / "unexpected").write_bytes(b"unknown")
        for state in ("unexpected layout", "damaged lock"):
            with self.subTest(state=state):
                if state == "damaged lock":
                    (self.root / tx.PROJECT_UPDATE_LOCK_LOGICAL).write_bytes(b"bad")
                before = self.snapshot()
                result = control.recovery_plan(self.root, failed.operation_ref)
                self.assert_unverified_lock(result)
                self.assertEqual(before, self.snapshot())

    def test_legacy_journal_has_same_advice_without_delivery_or_progress_fields(self):
        journal = self.complete(failed_preparation(), reserve=True)
        records = []
        previous = None
        for line in journal.journal_path.read_text(encoding="ascii").splitlines():
            record = json.loads(line)
            record["schema"] = control.LEGACY_OPERATION_JOURNAL_SCHEMA
            for key in ("progress_current", "progress_total",
                        "terminal_delivery_acknowledged", "terminal_handoff_sha256"):
                record.pop(key)
            record["previous_record_sha256"] = previous
            previous = record["record_sha256"] = control._record_digest(record)
            records.append(json.dumps(record, sort_keys=True, separators=(",", ":")))
        journal.journal_path.write_text("\n".join(records) + "\n", encoding="ascii")
        for result in self.views(journal):
            self.assertTrue(result["result"]["binding_verified"], result)
            self.assertIn("--resume", " ".join(result["next_safe_actions"]))

    def test_preview_and_unsuccessful_verification_require_different_actions(self):
        self.complete(failed_preparation(), reserve=True)
        blocked = self.complete({
            "status": "blocked",
            "reason_code": "project_runtime_preparation_recovery_required",
        }, name="preview")
        unverified = self.complete({
            "status": "blocked",
            "reason_code": "project_runtime_preparation_unverified",
        }, name="unverified")
        self.assertIn("--resume", " ".join(
            control.recovery_plan(self.root, blocked.operation_ref)["next_safe_actions"]
        ))
        self.assert_unverified_lock(control.recovery_plan(self.root, unverified.operation_ref))

    def test_archive_scoped_preview_observes_the_parent_project_lock(self):
        self.complete(failed_preparation(), reserve=True)
        archive = self.root / "archive"
        journal, output = self.fixtures.start_journal(archive, command="project-version-update")
        (archive / "archive.yml").write_text("archive_id: test\n", encoding="utf-8")
        self.fixtures.write_result(
            journal, output, ok=False, exit_code=1, payload_fields={
                "status": "blocked",
                "reason_code": "project_runtime_preparation_recovery_required",
            },
        )
        self.assertTrue(journal.complete(
            exit_code=1, result_available=True, result_ok=False, result_path=output,
        ))
        result = control.inspect_operation(archive, journal.operation_ref)
        self.assertTrue(result["result"]["domain"]["observed_version_update_lock_present"])
        self.assertIn("--resume", " ".join(result["next_safe_actions"]))

    def assert_unverified_lock(self, result):
        domain = result["result"]["domain"]
        self.assertTrue(domain["observed_version_update_lock_present"])
        self.assertEqual(domain["preparation_recovery"]["status"], "lock_present_unverified")
        actions = " ".join(result["next_safe_actions"])
        self.assertNotIn("--resume", actions)
        self.assertNotIn("--dry-run", actions)

    def test_different_target_does_not_match_old_failure(self):
        failed = self.complete(failed_preparation())
        self.reserve(target="v0.4.83")
        self.assert_unverified_lock(control.inspect_operation(self.root, failed.operation_ref))

    def test_different_run_of_same_target_does_not_match_old_failure(self):
        failed = self.complete(failed_preparation())
        self.reserve(created_at="2100-01-01T00:00:00Z")
        self.assert_unverified_lock(control.inspect_operation(self.root, failed.operation_ref))

    def test_possible_pin_change_prevents_preparation_advice(self):
        payload = failed_preparation()
        payload["pins"]["write_attempted_paths"] = ["private-detail"]
        failed = self.complete(payload, reserve=True)
        self.assert_unverified_lock(control.inspect_operation(self.root, failed.operation_ref))

    def test_lock_absence_does_not_rewrite_history_or_prove_cancellation(self):
        failed = self.complete(failed_preparation())
        recovered = self.complete(cancelled_preparation(), ok=True, name="cancelled")
        for result in self.views(failed):
            self.assertEqual(result["command_outcome"], "finished_not_successful")
            domain = result["result"]["domain"]
            self.assertIs(domain["observed_version_update_lock_present"], False)
            self.assertIsNone(result["control"]["project_update_recovery_required"])
            self.assertEqual(domain["preparation_recovery"]["status"],
                             "lock_absent_recovery_unverified")
            self.assertNotIn("--resume", " ".join(result["next_safe_actions"]))
        for result in self.views(recovered):
            self.assertEqual(result["command_outcome"], "finished_succeeded")
            self.assertIs(result["control"]["project_update_recovery_required"], False)
            self.assertIn("--target v0.4.85 --dry-run", " ".join(result["next_safe_actions"]))

    def test_missing_cancellation_proof_does_not_recommend_new_preview(self):
        payload = cancelled_preparation()
        payload["preapproval_recovery"].pop("lock_absence_verified_after_recovery")
        result = control.inspect_operation(self.root, self.complete(payload, ok=True).operation_ref)
        self.assertIsNone(result["control"]["project_update_recovery_required"])
        self.assertNotIn("--dry-run", " ".join(result["next_safe_actions"]))
