"""Restore-origin identity and the ordinary, explicitly scoped offload path."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_v0421_lifecycle_batches_exact_approval as approval_tests
import test_v0428_object_storage_restore as restores
import test_v0429_object_storage_offload as offloads
from wom_kit import archive_services as services
from wom_kit import exact_human_approval_workflow as broker
from wom_kit import object_storage_offload as offload
from wom_kit import object_storage_restore as restore
from wom_kit import object_storage_restore_binding as binding
from wom_kit.object_storage_scope import ObjectScope


class RestoredManagedCopyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = restores._build_root(Path(temporary.name))
        (self.root / ".gitignore").write_bytes(b"/profiles/local/\n")
        self.data = b"ledger source bytes"
        remote = restores._remote(self.data)
        self.key = remote["remote_key"]
        self.row = services.prehashed_objet_manifest_record(
            {"sha256": hashlib.sha256(self.data).hexdigest(), "size_bytes": len(self.data)},
            archive_id=services.read_archive_id(self.root), store_kind="generic_content_addressed_store",
            store_ref="storage:test:historical", reviewed_by="person:test", registered_at="2026-01-01T00:00:00Z",
            ledger_sha256=None, sha256_field="sha256", size_field="bytes", mime_field="mime")
        self.row["locations"].append(services.object_storage_upload_evidence_location(
            digest=self.row["sha256"], provider_kind=restores.PROVIDER, store_ref="storage:test:historical",
            receipt_path="receipts/providers/object-storage-upload-evidence/historical.json",
            registered_at="2026-01-02T00:00:00Z", remote_key=self.key))
        self.row["locations"].append(remote)
        self.oid = self.row["object_id"]
        self.dest = restores._dest(self.root, self.data)
        restores._write_rows(self.root, [self.row])
        key = patch.object(broker, "_production_key_provider", return_value=approval_tests._KeyProvider())
        key.start()
        self.addCleanup(key.stop)

    def restore(self):
        plan = restore.plan_object_storage_restore(self.root, provider_kind=restores.PROVIDER,
                                                   store_ref=restores.STORE, only=self.oid)
        result = restores._run(plan, restores._MemoryTransport({self.key: self.data}))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.dest.read_bytes(), self.data)
        return plan, result

    def plan(self, *, single=True):
        kwargs = {"only": self.oid} if single else {"scope": ObjectScope("all_sessions")}
        return offload.plan_object_storage_offload(self.root, provider_kind=restores.PROVIDER,
                                                   store_ref=restores.STORE, **kwargs)

    def test_restore_writes_private_identity_and_warns_before_creation(self):
        plan, result = self.restore()
        active_row = restores._rows_after(self.root)[self.oid]
        self.assertNotEqual(active_row["logical_key"], self.dest.relative_to(self.root).as_posix())
        self.assertEqual(active_row["logical_key"], self.row["logical_key"])
        self.assertEqual(active_row["locations"][-1]["path"], self.dest.relative_to(self.root).as_posix())
        self.assertIn("v0.4.73", " ".join(plan.public_document()["next_safe_actions"]))
        self.assertEqual(result["managed_copy_binding_recorded_count"], 1, result)
        self.assertEqual(self.plan().counts["restored_managed_copy_count"], 1)
        self.assertEqual(self.plan(single=False).specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_changed_ledger_locator_or_redirected_local_location_cannot_identify_restored_copy(self):
        self.restore()
        original = restores._rows_after(self.root)[self.oid]
        canonical = self.dest.relative_to(self.root).as_posix()
        for field in ("source", "local"):
            with self.subTest(field=field):
                row = json.loads(json.dumps(original))
                if field == "source":
                    row["logical_key"] = canonical
                else:
                    row["locations"][-1]["path"] = row["logical_key"]
                restores._write_rows(self.root, [row])
                self.assertEqual(self.plan().specs, ())
                self.assertEqual(self.dest.read_bytes(), self.data)

    def test_legacy_restore_receipt_alone_keeps_file_with_guidance(self):
        plan, _ = self.restore()
        stamp = self.root / binding._relative(plan.specs[0].receipt_relative)
        stamp.unlink()  # v0.4.73 had the public receipt only.
        preview = self.plan().public_document()
        self.assertEqual(preview["planned_object_count"], 0)
        self.assertEqual(preview["restored_copy_binding_unavailable_count"], 1)
        self.assertIn("v0.4.73", " ".join(preview["next_safe_actions"]))
        self.assertTrue((self.root / plan.specs[0].receipt_relative).is_file())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_edited_receipt_or_signed_record_keeps_bytes(self):
        plan, _ = self.restore()
        receipt = self.root / plan.specs[0].receipt_relative
        original = receipt.read_bytes()
        changed = json.loads(original)
        changed["completed_at"] = "2026-12-04T00:00:00Z"
        receipt.write_text(json.dumps(changed), encoding="utf-8")
        self.assertEqual(self.plan().specs, ())
        receipt.write_bytes(original)
        stamp = self.root / binding._relative(plan.specs[0].receipt_relative)
        document = json.loads(stamp.read_bytes())
        document["mac"] = "0" * 64
        stamp.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_equal_bytes_at_same_name_after_replacement_never_inherit_restore(self):
        self.restore()
        first = self.dest.rename(self.dest.with_name("original-restoration"))
        self.dest.write_bytes(self.data)
        self.assertFalse(first.samefile(self.dest))
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(first.read_bytes(), self.dest.read_bytes())

    def test_restore_does_not_certify_identical_preexisting_local_file(self):
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(self.data)
        plan, result = self.restore()
        self.assertEqual(plan.public_document()["managed_copy_cleanup_protected_count"], 1)
        self.assertEqual(result["managed_copy_binding_recorded_count"], 0)
        self.assertEqual(result["provider_get_call_count"], 0)
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_new_provenance_and_draft_protection_hold_the_managed_copy(self):
        self.restore()
        row = restores._rows_after(self.root)[self.oid]
        original = row["provenance"].copy()
        row["provenance"]["source"] = "immutable_source_snapshot"
        restores._write_rows(self.root, [row])
        self.assertEqual(self.plan().specs, ())
        row["provenance"] = original
        restores._write_rows(self.root, [row])
        offloads._write_draft(self.root, "source", "Use objet:" + self.oid)
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_source_root_or_unreadable_source_inventory_keeps_restored_copy(self):
        self.restore()
        profile = self.root / services.SOURCE_ROOTS_LOCAL_PROFILE
        profile.parent.mkdir(parents=True, exist_ok=True)
        for content in (services.dump_yaml({"sources": {"library": {"path": str(self.dest.parent)}}}),
                        "sources: [invalid", "sources: [missing-shape]"):
            with self.subTest(content=content[:15]):
                profile.write_text(content, encoding="utf-8")
                self.assertEqual(self.plan().specs, ())
                self.assertEqual(self.dest.read_bytes(), self.data)

    def test_public_warning_before_restoring_a_protected_or_preexisting_source(self):
        self.row["provenance"]["source"] = "immutable_source_snapshot"
        restores._write_rows(self.root, [self.row])
        plan = restore.plan_object_storage_restore(self.root, provider_kind=restores.PROVIDER,
                                                   store_ref=restores.STORE, only=self.oid)
        preview = plan.public_document()
        self.assertEqual(preview["managed_copy_cleanup_protected_count"], 1)
        self.assertIn("Plan to keep their local bytes", " ".join(preview["next_safe_actions"]))
        self.assertFalse(self.dest.exists())

    def test_unrecognized_ledger_shape_warns_before_restore_and_leaves_no_cleanup_authority(self):
        self.row["provenance"]["store_kind"] = "unknown-legacy-store"
        restores._write_rows(self.root, [self.row])
        plan, result = self.restore()
        self.assertEqual(plan.public_document()["managed_copy_cleanup_protected_count"], 1)
        self.assertEqual(result["managed_copy_binding_recorded_count"], 0)
        self.assertEqual(result["managed_copy_binding_unavailable_count"], 1)
        self.assertEqual(self.plan().counts["restored_copy_binding_unavailable_count"], 1)
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    def test_unavailable_private_storage_is_reported_before_restore_and_keeps_copy_afterwards(self):
        (self.root / ".gitignore").unlink()
        plan, result = self.restore()
        self.assertEqual(plan.public_document()["managed_copy_cleanup_protected_count"], 1)
        self.assertEqual(result["managed_copy_binding_unavailable_count"], 1)
        self.assertIn("Keep the restored managed copy", " ".join(result["next_safe_actions"]))
        self.assertEqual(self.plan().specs, ())
        self.assertEqual(self.dest.read_bytes(), self.data)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_pending_delete_rechecks_a_new_source_binding_before_removing_bytes(self):
        from wom_kit import legacy_cleanup_bound_delete as bound
        from wom_kit.exact_operation_manifest import ExactOperationManifestError
        self.restore()
        plan = self.plan()
        self.assertEqual(len(plan.specs), 1)
        original = bound._windows_digest_handle
        changed = []

        def register_source(handle, approved, *, expected_link_count):
            result = original(handle, approved, expected_link_count=expected_link_count)
            if expected_link_count == 0 and not changed:
                profile = self.root / services.SOURCE_ROOTS_LOCAL_PROFILE
                profile.write_text(services.dump_yaml({"sources": {"now-protected": {"path": str(self.dest.parent)}}}),
                                   encoding="utf-8")
                changed.append(True)
            return result

        with patch.object(bound, "_windows_digest_handle", register_source):
            with self.assertRaises(ExactOperationManifestError):
                offloads._run_offload(plan, offloads._ProofTransport({self.key: self.data}))
        self.assertEqual(changed, [True])
        self.assertFalse((self.root / plan.specs[0].receipt_relative).exists())
        self.assertEqual(self.dest.read_bytes(), self.data)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_public_only_commands_require_separate_approvals_for_restore_and_offload(self):
        from wom_kit import exact_human_approval_windows as windows
        native = restores._Native()
        self.outputs = []
        send, calls = restores._sink_sender(self.data)
        common = [str(self.root), "--only", self.oid, "--store-ref", restores.STORE,
            "--endpoint-host", "acct.r2.cloudflarestorage.com", "--bucket", "private-bucket",
            "--access-key-id-ref", "env:WOM_TEST_MANAGED_AK", "--secret-access-key-ref", "env:WOM_TEST_MANAGED_SK"]
        with (patch.object(windows, "_CtypesTaskDialogNative", return_value=native),
              patch.object(services, "_default_urllib_sender", return_value=send),
              patch.dict(os.environ, {"WOM_TEST_MANAGED_AK": "AKIAEXAMPLE", "WOM_TEST_MANAGED_SK": "s" * 40})):
            for number, command in enumerate(("object-storage-restore", "object-storage-offload")):
                code, preview = restores.RestoreCliTests.run_cli(self, command, *common, "--dry-run")
                self.assertEqual(code, 0, preview)
                self.assertEqual(native.calls, number)
                self.assertEqual(preview["planned_object_count"], 1, preview)
                code, result = restores.RestoreCliTests.run_cli(self, command, *common, "--approve",
                    "--reviewed-by", restores.REVIEWER, "--expected-manifest-sha256", preview["plan_sha256"])
                self.assertEqual(code, 0, result)
                self.assertEqual(native.calls, number + 1)
                if number == 0:
                    self.assertEqual(result["managed_copy_binding_recorded_count"], 1)
                    self.assertEqual(self.dest.read_bytes(), self.data)
                else:
                    self.assertEqual(result["local_bytes_freed"], len(self.data))
                    self.assertFalse(self.dest.exists())
        self.assertEqual([call["method"] for call in calls], ["GET", "HEAD", "GET"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_approved_fresh_remote_get_removes_only_restored_bytes_and_can_restore_again(self):
        restored, _ = self.restore()
        receipt = self.root / restored.specs[0].receipt_relative
        retained_receipt = receipt.read_bytes()
        plan = self.plan()
        self.assertEqual(len(plan.specs), 1)
        remote = offloads._ProofTransport({self.key: self.data})
        with patch("wom_kit.remote_preservation_proof.PreservationVerifier.verify",
                   side_effect=AssertionError("restored copy must obtain fresh GET proof")):
            result = offloads._run_offload(plan, remote)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["local_bytes_freed"], len(self.data))
        self.assertEqual(result["provider_get_call_count"], 1)
        self.assertFalse(self.dest.exists())
        self.assertEqual(remote.delete_calls, 0)
        self.assertEqual(receipt.read_bytes(), retained_receipt)
        after = restores._rows_after(self.root)[self.oid]
        self.assertEqual(after["provenance"], self.row["provenance"])
        self.assertEqual(after["logical_key"], self.row["logical_key"])
        self.assertEqual([location for location in after["locations"] if location["provider"] != "local"],
                         self.row["locations"])
        self.assertTrue(self.restore()[1]["ok"])
        self.assertEqual(len(self.plan().specs), 1)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_fresh_same_size_remote_mismatch_keeps_the_restored_copy(self):
        self.restore()
        result = offloads._run_offload(self.plan(), offloads._ProofTransport({self.key: b"X" * len(self.data)}))
        self.assertEqual(result["status_counts"]["review_required"], 1, result)
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(result["local_bytes_freed"], 0)
