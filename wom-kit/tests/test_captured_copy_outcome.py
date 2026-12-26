"""A failed paired offload never turns a missing file into proof of success."""
from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_captured_copy_offload as fixture
from wom_kit import captured_copy_offload as paired
from wom_kit import captured_copy_outcome as outcome
from wom_kit import captured_copy_selection as selections
from wom_kit import object_storage_offload as offload
from wom_kit import operation_control as control


@unittest.skipUnless(os.name == "nt", "Windows handle-bound pair offload")
class InterruptedPairTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.CapturedCopyTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.register()
        self.plan = self.case.verify()
        self.size = self.case.managed[0].stat().st_size
        self.before = self.case.file.read_bytes()

    def inspect(self, *, expect=0, plan=None):
        self.case.calls.clear()
        # The signed selection and original plan uniquely identify the copies.
        # Even construction of a live transport would require credentials.
        with patch.object(fixture.archive_cli, "_object_storage_live_transport_factory",
                          side_effect=AssertionError("unexpected transport")):
            with patch.object(self.case, "connection", []):
                result = self.case.cli(*self.case.args, "--dry-run", "--inspect-pair-outcome",
                                       plan or self.plan["plan_sha256"], expect=expect)
        self.assertEqual([], self.case.calls)
        if expect:
            return result
        self.assertIsNone(result["plan_sha256"])
        self.assertFalse(result["writes_performed"])
        return result["paired_copy_outcome"]

    def check_control(self, result):
        for read in (control.inspect_operation, control.recovery_plan):
            status = read(self.case.root, result["operation_ref"])
            self.assertEqual("finished_not_successful", status["command_outcome"])
            self.assertFalse(status["result"]["domain_truth_verified"])
            domain = status["result"]["domain"]
            self.assertFalse(domain["live_observation"])
            self.assertEqual(result["paired_copy_outcome"]["migration"],
                             domain["paired_copy_outcome"]["migration"])
            self.assertIn("--inspect-pair-outcome", " ".join(status["next_safe_actions"]))
            self.assertNotIn("confidential/", json.dumps(status))
            self.assertNotIn(self.case.external[0].name, json.dumps(status))

    def test_first_item_refused_both_present_and_does_not_retry(self):
        detail = {"git_check_phase": "change_detection", "git_change_kind": "git_index", "git_event_action": "modified"}

        def changed(spec):
            guard = SimpleNamespace(failure=(detail, "PRIVATE"))
            raise paired.pair_git._blocked("change_detection", ValueError("PRIVATE"), guard)

        with patch.object(paired.PairWriter, "remove", side_effect=changed):
            result = self.case.apply(self.plan, expect=1)
        self.assertEqual("domain_writer", result["cause_stage"])
        self.assertEqual("migration_git_review_evidence_changed", result["cause_code"])
        self.assertEqual("unknown", result["effects_state"])
        for output in (result, control.inspect_operation(self.case.root, result["operation_ref"])["result"]["domain"]):
            self.assertEqual(detail, {key: output[key] for key in detail})
        self.assertNotIn("PRIVATE", json.dumps(result))
        summary = result["paired_copy_outcome"]
        self.assertEqual(1, summary["both_present"])
        self.assertEqual(1, summary["ledger_available"])
        self.assertFalse(summary["prior_approval_reusable"])
        self.assertEqual(0, summary["migration_intents"])
        self.assertEqual(self.size, summary["managed"]["present_bytes"])
        self.assertEqual(self.size, summary["migration"]["present_bytes"])
        self.check_control(result)
        self.assertEqual(1, self.inspect()["both_present"])
        # Preserve file size and mtime: inspection still hashes existing bytes.
        path = self.case.external[0]
        before = path.stat()
        path.write_bytes(bytes(self.size))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(1, self.inspect()["migration"]["unknown_count"])
        self.assertEqual(self.before, self.case.file.read_bytes())

    def test_unchanged_pairs_can_be_reviewed_under_a_new_approval_only(self):
        from test_migration_offload import windows, approval_tests
        with patch.object(windows, "_CtypesTaskDialogNative",
                          side_effect=lambda: approval_tests._PagedNative()) as prompt:
            with patch.object(paired.PairWriter, "remove", side_effect=ValueError("PRIVATE")):
                failure = self.case.apply(self.plan, expect=1)
            self.assertEqual(1, prompt.call_count)
            self.assertFalse(self.inspect()["prior_approval_reusable"])
            preview = self.case.cli(*self.case.args, "--dry-run")
            self.assertEqual(1, prompt.call_count)
            self.assertEqual(self.plan["plan_sha256"], preview["plan_sha256"])
            finished = self.case.apply(preview)
            self.assertEqual(2, prompt.call_count)
        self.assertNotEqual(failure["operation_ref"], finished["operation_ref"])
        self.assertEqual(2 * self.size, finished["local_bytes_freed"])
        self.assertEqual(1, self.inspect()["both_removed"])
        self.assertTrue(self.case.external[1].exists() and self.case.managed[1].exists())

    def test_interruption_between_copies_preserves_managed_file_and_evidence(self):
        with patch.object(offload, "_delete_after_remote_proof", side_effect=OSError("PRIVATE")):
            result = self.case.apply(self.plan, expect=1)
        self.assertTrue(self.case.managed[0].exists())
        self.assertFalse(self.case.external[0].exists())
        self.assertEqual(self.before, self.case.file.read_bytes())
        self.check_control(result)
        for summary in (result["paired_copy_outcome"], self.inspect()):
            self.assertEqual(1, summary["one_copy_remaining"])
            self.assertEqual(1, summary["migration_intents"])
            self.assertEqual(1, summary["migration_receipts"])
            self.assertEqual(0, summary["managed_receipts"])
            self.assertEqual(self.size, summary["migration"]["removed_bytes"])
            self.assertEqual(self.size, summary["managed"]["present_bytes"])
            self.assertEqual(1, summary["ledger_available"])
        self.assertTrue(self.case.managed[0].exists())
        self.assertTrue(self.case.managed[1].exists())
        self.assertTrue(self.case.external[1].exists())
        self.assertEqual(self.before, self.case.file.read_bytes())

    def test_absent_without_signed_completion_is_not_removed(self):
        original = selections.PairReceipts.save

        def stop(receipts, token, phase, receipt):
            if phase == "done":
                raise OSError("PRIVATE")
            original(receipts, token, phase, receipt)

        with patch.object(selections.PairReceipts, "save", stop):
            result = self.case.apply(self.plan, expect=1)
        self.assertFalse(self.case.external[0].exists())
        self.assertTrue(self.case.managed[0].exists())
        for summary in (result["paired_copy_outcome"], self.inspect()):
            self.assertEqual(1, summary["missing_without_migration_receipt"])
            self.assertEqual(1, summary["migration_intents"])
            self.assertEqual(self.size, summary["migration"]["unknown_bytes"])
            self.assertEqual(0, summary["migration"]["removed_count"])
            self.assertEqual(0, summary["both_removed"])
        self.assertEqual(self.before, self.case.file.read_bytes())

    def test_ledger_not_yet_projected_despite_both_receipts(self):
        with patch.object(offload, "_apply_manifest_batch", side_effect=OSError("PRIVATE")):
            result = self.case.apply(self.plan, expect=1)
        self.assertFalse(self.case.managed[0].exists() or self.case.external[0].exists())
        for summary in (result["paired_copy_outcome"], self.inspect()):
            self.assertEqual(1, summary["both_removed"])
            self.assertEqual(1, summary["ledger_mismatch"])
            self.assertEqual(1, summary["managed_receipts"])
            self.assertEqual(1, summary["migration_receipts"])
        self.assertEqual(self.before, self.case.file.read_bytes())

    def test_inspection_never_bypasses_store_or_approval_checks(self):
        flags = ["--inspect-pair-outcome", self.plan["plan_sha256"]]
        with patch.object(self.case, "connection", []):
            mismatch = self.case.cli(*self.case.args, "--dry-run", *flags, "--store-ref", "account:other",
                                     expect=1)
            self.assertIn("migration_selection_scope_changed", mismatch["reason_codes"])
            for args in (self.case.args[:-1] + ["--dry-run"], self.case.args + ["--approve"]):
                result = self.case.cli(*args, *flags, expect=1)
                self.assertIn("migration_scope_invalid", result["reason_codes"])
        changed = self.case.cli(*self.case.args, "--dry-run", "--bucket", "changed-bucket", expect=1)
        self.assertIn("migration_selection_scope_changed", changed["reason_codes"])
        self.assertTrue(all(path.exists() for path in self.case.external + self.case.managed))
        self.assertEqual(self.before, self.case.file.read_bytes())

    def test_success_read_only_and_wrong_manifest_refused(self):
        invalid = self.inspect(expect=1, plan="sha256:" + "1" * 64)
        self.assertIn("migration_pair_scope_unverified", invalid["reason_codes"])
        self.case.apply(self.plan)
        before = self.case.file.read_bytes()
        summary = self.inspect()
        self.assertEqual(1, summary["both_removed"])
        self.assertEqual(0, summary["ledger_mismatch"])
        self.assertEqual(1, summary["ledger_offloaded"])
        self.assertEqual(before, self.case.file.read_bytes())
        self.assertFalse(summary["deletion_authorized"])
        with patch.object(selections.PairReceipts, "completed",
                          side_effect=fixture.services.ArchiveServiceError("PRIVATE")):
            unavailable = self.inspect()
            self.assertEqual(1, unavailable["migration"]["unknown_count"])
            self.assertEqual(1, unavailable["managed"]["removed_count"])


class ProjectionTests(unittest.TestCase):
    def test_legacy_git_failure_and_missing_result_do_not_infer_outcome(self):
        data = {"cause_code": "migration_git_review_evidence_changed", "cause_stage": "domain_writer",
                "ok": False, "message": "PRIVATE"}
        domain = control._safe_domain_projection(data, command="object-storage-offload")
        self.assertFalse(domain["paired_scope_confirmed"])
        self.assertNotIn("paired_copy_outcome", domain)
        self.assertNotIn("PRIVATE", json.dumps(domain))
        for state, artifact in (("completed_result_available", {"domain": domain}), ("recovery_required", None)):
            result = {"operation_kind": "object_storage_offload", "result": artifact, "state": state}
            with patch.object(control, "inspect_operation", return_value=result):
                actions = " ".join(control.recovery_plan(".", "unused")["next_safe_actions"])
            self.assertIn("--inspect-pair-outcome", actions)
            self.assertIn("If this was a paired", actions)
            self.assertIn("Do not reuse", actions)

    def test_private_text_is_not_in_domain_even_in_tampered_result(self):
        summary = outcome._unknown(SimpleNamespace(specs=[SimpleNamespace(size_bytes=4)]))
        summary["managed"]["path"] = "PRIVATE"
        data = {"paired_copy_outcome": summary, "git_change_kind": "PRIVATE",
                "git_check_phase": "change_detection", "message": "PRIVATE"}
        domain = control._safe_domain_projection(data, command="object-storage-offload")
        self.assertNotIn("PRIVATE", json.dumps(domain))
        data.update(git_change_kind="git_index", git_event_action="modified")
        domain = control._safe_domain_projection(data, command="object-storage-offload")
        self.assertEqual("git_index", domain["git_change_kind"])
        self.assertEqual("modified", domain["git_event_action"])
        summary["managed"]["unknown_bytes"] = True
        self.assertIsNone(control._safe_domain_projection(data, command="object-storage-offload"))
