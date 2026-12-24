"""Letter 200. Verification reads and browser delivery never authorize local removal."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_object_storage_adoption as adopting
import test_object_storage_cleanup_open as opening
import test_v0428_object_storage_restore as fixture
import test_v0429_object_storage_offload as offloading
from wom_kit import archive_services as services
from wom_kit import object_storage_adoption as adoption
from wom_kit import object_storage_open as remote
from wom_kit import object_storage_offload as offload
from wom_kit import object_storage_restore as restore


class ManagedEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="wom-remote-")
        self.addCleanup(temp.cleanup)
        self.root = fixture._build_root(Path(temp.name))
        self.outputs = []
        self.native = fixture._Native()
        self.key_provider = fixture._KeyProvider()
        for dependency in (
            patch.object(fixture.windows, "_CtypesTaskDialogNative", return_value=self.native),
            patch.object(fixture.broker, "_production_key_provider", return_value=self.key_provider),
            patch.dict(os.environ, {"WOM_TEST_RESTORE_AK": "AKIAEXAMPLE", "WOM_TEST_RESTORE_SK": "s" * 40}),
        ):
            dependency.start()
            self.addCleanup(dependency.stop)
        (self.root / ".gitignore").write_bytes(b"/profiles/local/\n")
        self.raw = b"synthetic remote bytes for interrupted adoption"
        self.row = fixture._row(self.raw, locations=[
            {"provider": "object_storage", "availability": "declared_uploaded"}])
        self.oid = self.row["object_id"]
        self.key = "original/" + self.row["sha256"]
        self.select = dict(provider_kind=fixture.PROVIDER, store_ref=fixture.STORE, only=self.oid)
        self.open_select = dict(object_id=self.oid, store_ref=fixture.STORE, remote_binding=opening.BINDING)
        self.dest = fixture._dest(self.root, self.raw)
        self.transport = opening.MemoryTransport({self.key: self.raw})

    def adoption_plan(self):
        fixture._write_rows(self.root, [self.row])
        key_map = adopting.ObjectStorageFormalAdoptionPlanTests._write_map(
            self.root.parent, [{"sha256": self.row["sha256"], "remote_key": self.key}])
        return adoption.plan_object_storage_formal_adoption(self.root, key_map_path=key_map, store_ref=fixture.STORE)

    def adopt(self):
        plan = self.adoption_plan()
        with adopting.exact_operation_writer_lock(self.root) as lock:
            result = adoption._apply_with_store(
                plan, adopting._authority(), adopting._MemoryHeadTransport({self.key: len(self.raw)}),
                adopting.FileExactOperationCheckpointStore(self.root, writer_lock=lock),
                resume=False, progress_hook=None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["manifest_location_updates"], 1)

    def verify_plan(self):
        return restore.plan_object_storage_restore(self.root, mode=restore.MODE_VERIFY_ONLY, **self.select)

    def test_producer_pending_location_is_only_a_hint_for_this_store(self):
        previous = fixture._remote(self.raw)
        previous["store_ref"] = "storage:account:historical"
        self.row["locations"].append(previous)
        plan = self.adoption_plan()
        self.assertEqual(self.verify_plan().public_document()["other_store_evidence_count"], 1)
        receipt = adoption._create_receipt(plan, plan.specs[0])
        preview = self.verify_plan().public_document()
        self.assertEqual(preview["verify_target_count"], 0)
        self.assertEqual(preview["remote_evidence_missing_count"], 1)
        self.assertEqual(preview["pending_adoption_hint_count"], 1)
        self.assertEqual(preview["missing_without_adoption_hint_count"], 0)
        self.assertFalse(preview["remote_absence_checked"])
        self.assertIn(restore.ADOPTION_RECOVERY_PREVIEW, preview["next_safe_actions"])
        self.assertNotIn(self.key, json.dumps(preview))
        with self.assertRaisesRegex(remote.ObjectStorageOpenError, "adoption_projection_pending"):
            remote.plan_open(self.root, **self.open_select)
        self.assertEqual(restore._pending_adoption_hints(
            self.root, {self.oid: len(self.raw)}, provider_kind=fixture.PROVIDER, store_ref="storage:other:test"), set())
        receipt["size_bytes"] += 1
        (self.root / plan.specs[0].receipt_relative).write_text(json.dumps(receipt), encoding="utf8")
        self.assertEqual(self.verify_plan().public_document()["missing_without_adoption_hint_count"], 1)
        with self.assertRaisesRegex(remote.ObjectStorageOpenError, "remote_location_missing"):
            remote.plan_open(self.root, **self.open_select)

    def test_real_projection_verifies_rechecks_and_restores_without_receipt_collision(self):
        self.adopt()
        self.transport.head_object_if_match = lambda key, etag: {
            "state": "unchanged", "size": len(self.raw), "etag": etag}
        first = self.verify_plan()
        preview = first.public_document()
        self.assertEqual(preview["presence_size_target_count"], 1)
        self.assertEqual(preview["full_read_budget_bytes"], len(self.raw))
        self.assertEqual(preview["pending_adoption_hint_count"], 0)
        result = fixture._run(first, self.transport)
        self.assertTrue(result["all_selected_bytes_verified"], result)
        self.assertFalse(self.dest.exists())
        self.assertEqual(result["verification_reads"]["proof_write_count"], 1, result)
        retained = self.root / first.specs[0].receipt_relative
        original = retained.read_bytes()
        second = self.verify_plan()
        result = fixture._run(second, self.transport)
        self.assertEqual(result["verification_reads"]["proof_reuse_count"], 1)
        self.assertEqual(result["provider_get_call_count"], 0)
        self.assertEqual(restore._read_receipt(second, second.specs[0])["remote_verification"]["verification_kind"],
                         "authenticated_whole_get_revalidated")
        self.transport.head_object_if_match = lambda **kwargs: {"state": "changed"}
        self.transport.objects[self.key] = b"Z" * len(self.raw)
        changed = fixture._run(self.verify_plan(), self.transport)
        self.assertEqual(changed["remote_review_counts"]["remote_checksum_mismatch"], 1)
        self.assertFalse(changed["all_selected_bytes_verified"])
        self.assertFalse(self.dest.exists())
        real = restore.plan_object_storage_restore(self.root, **self.select)
        result = fixture._run(real, fixture._MemoryTransport({self.key: self.raw}))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.dest.read_bytes(), self.raw)
        self.assertEqual(retained.read_bytes(), original)

    def test_conflicting_local_bytes_do_not_block_private_remote_verification(self):
        self.adopt()
        fixture._write_local(self.root, self.raw).write_bytes(b"keep this conflict")
        self.assertEqual(restore.plan_object_storage_restore(self.root, **self.select).counts["local_conflict_count"], 1)
        check = self.verify_plan()
        self.assertEqual(check.counts["local_conflict_count"], 0)
        self.assertTrue(fixture._run(check, self.transport)["all_selected_bytes_verified"])
        self.assertEqual(self.dest.read_bytes(), b"keep this conflict")

    def test_browser_after_formal_adoption_has_no_managed_copy_or_retained_url(self):
        self.adopt()
        plan = remote.plan_open(self.root, **self.open_select)
        self.assertFalse(plan["browser_cache_cleanup_guaranteed"])
        dispatched = []
        result = opening.CleanupOpenTests.approved(
            self, remote.execute_open_approved, plan, operation="object_storage_open", **self.open_select,
            signer=lambda *args, **kwargs: "https://synthetic.invalid/sensitive",
            deliver=lambda url: dispatched.append(url) or True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(dispatched), 1)
        self.assertFalse(result["wom_managed_local_copy_created"])
        self.assertEqual(self.transport.calls, [("FULL_GET", self.key)])
        self.assertFalse(self.dest.exists())
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertNotIn(self.key, json.dumps(result))

    def test_missing_size_mismatch_and_unavailable_are_distinct(self):
        self.adopt()
        self.transport.objects.clear()
        missing = fixture._run(self.verify_plan(), self.transport)
        self.assertEqual(missing["remote_review_counts"]["remote_absent"], 1)
        self.assertFalse(missing["all_selected_bytes_verified"])
        self.transport.objects[self.key] = b"short"
        mismatch = fixture._run(self.verify_plan(), self.transport)
        self.assertEqual(mismatch["remote_review_counts"]["remote_size_mismatch"], 1)
        args = [*fixture.RestoreCliTests.base_args(self), "--verify-only"]
        run = fixture.RestoreCliTests.run_cli
        code, preview = run(self, *args, "--dry-run")
        self.assertEqual(code, 0, preview)
        send, calls = fixture._sink_sender(b"private provider response", status=403)
        with patch.object(services, "_default_urllib_sender", return_value=send):
            code, result = run(self, *args, "--approve", "--reviewed-by", fixture.REVIEWER,
                               "--expected-manifest-sha256", preview["plan_sha256"])
        self.assertEqual(code, 1, result)
        self.assertEqual([call["method"] for call in calls], ["HEAD"])
        self.assertEqual(result["cause_code"], "object_storage_restore_remote_unavailable", result)
        self.assertEqual(result["effects_state"], "unknown")
        self.assertNotIn("private provider response", json.dumps(result))
        self.assertFalse(self.dest.exists())

    def test_stale_index_blocks_restore_before_consent_but_allows_verification(self):
        self.adopt()
        run = fixture.RestoreCliTests.run_cli
        args = fixture.RestoreCliTests.base_args(self)
        code, preview = run(self, *args, "--dry-run")
        self.assertEqual(code, 0, preview)
        with patch.object(services, "require_archive_manifest_index_mutation_authority",
                          side_effect=services.ArchiveServiceError("archive_index_rebuild_required")):
            for option in [["--dry-run"], ["--approve", "--reviewed-by", fixture.REVIEWER,
                                          "--expected-manifest-sha256", preview["plan_sha256"]]]:
                code, result = run(self, *args, *option)
                self.assertEqual(code, 1, result)
                self.assertIn("archive_index_rebuild_required", result["reason_codes"])
                self.assertIn("archive index", result["next_safe_actions"][0])
            code, preview = run(self, *args, "--dry-run", "--verify-only")
            self.assertEqual(code, 0, preview)
            self.assertEqual(preview["verify_target_count"], 1)
            self.assertEqual(self.native.calls, 0)
            self.assertFalse(self.dest.exists())

    def test_cli_hashes_stream_then_uses_only_same_bucket_authenticated_proof(self):
        self.adopt()
        observe, calls = fixture._sink_sender(self.raw)
        conditional = []

        def send(**kwargs):
            response = observe(**kwargs)
            response["headers"]["etag"] = '"synthetic-version"'
            conditional.append(kwargs["headers"].get("if-match"))
            return response

        def execute(bucket):
            args = [*fixture.RestoreCliTests.base_args(self), "--verify-only"]
            args[args.index("--bucket") + 1] = bucket
            run = fixture.RestoreCliTests.run_cli
            previous = len(calls)
            code, preview = run(self, *args, "--dry-run")
            self.assertEqual(code, 0, preview)
            self.assertEqual(len(calls), previous)
            self.assertEqual(preview["remote_read_budget"]["maximum_full_read_bytes"], len(self.raw))
            code, result = run(self, *args, "--approve", "--reviewed-by", fixture.REVIEWER,
                               "--expected-manifest-sha256", preview["plan_sha256"])
            self.assertEqual(code, 0, result)
            self.assertTrue(result["all_selected_bytes_verified"])
            return result["verification_reads"]

        with patch.object(services, "_default_urllib_sender", return_value=send):
            self.assertEqual(execute("private-bucket")["full_get_count"], 1)
            self.assertEqual(execute("private-bucket")["proof_reuse_count"], 1)
            self.assertEqual(execute("different-private-bucket")["full_get_count"], 1)
        self.assertEqual([call["method"] for call in calls], ["HEAD", "GET", "HEAD", "HEAD", "GET"])
        self.assertEqual(conditional, [None, None, '"synthetic-version"', None, None])
        self.assertTrue(all(call["sink_path"] is None for call in calls))
        self.assertNotIn(self.key, "".join(self.outputs))
        self.assertNotIn("synthetic-version", "".join(self.outputs))
        self.assertFalse(self.dest.exists())

    def test_interrupted_verification_resumes_unfinished_objects_and_reports_entire_selection(self):
        other = b"another synthetic object"
        rows = [fixture._row(raw, locations=[fixture._remote(raw)]) for raw in (self.raw, other)]
        fixture._write_rows(self.root, rows)
        plan = restore.plan_object_storage_restore(
            self.root, provider_kind=fixture.PROVIDER, store_ref=fixture.STORE,
            mode=restore.MODE_VERIFY_ONLY, scope=fixture.ObjectScope("all_sessions"))
        objects = {row["locations"][0]["remote_key"]: raw for row, raw in zip(rows, (self.raw, other))}
        transport = opening.MemoryTransport(objects)
        observe = transport.head_object

        def stall_second(*, key, presence_only=False):
            if key == plan.specs[1].remote_key:
                return {"present": False, "presence_state": "unavailable", "http_status": 403}
            return observe(key=key, presence_only=presence_only)

        with patch.object(transport, "head_object", side_effect=stall_second):
            with self.assertRaises(fixture.ExactOperationManifestError):
                fixture._run(plan, transport)
        original = self.root / plan.specs[0].receipt_relative
        retained = original.read_bytes()
        saved = restore.load_object_storage_restore_plan(self.root, manifest_sha256=plan.manifest.manifest_sha256)
        result = fixture._run(saved, transport, resume=True)
        self.assertEqual(original.read_bytes(), retained)
        self.assertEqual(result["provider_get_call_count"], 1)
        self.assertTrue(result["all_selected_bytes_verified"])
        self.assertEqual(result["whole_byte_match_count"], 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertFalse(any(fixture._dest(self.root, raw).exists() for raw in (self.raw, other)))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_same_store_authenticated_verify_proof_can_be_conditionally_rechecked_for_capture(self):
        self.row = offloading._aged_row(self.raw)
        self.row["locations"] = [fixture._local(self.raw), fixture._remote(self.raw, key=self.key)]
        fixture._write_rows(self.root, [self.row])
        fixture._write_local(self.root, self.raw)
        self.assertTrue(fixture._run(self.verify_plan(), self.transport)["all_selected_bytes_verified"])
        self.transport.head_object_if_match = lambda key, etag: {
            "state": "unchanged", "size": len(self.raw), "etag": etag}
        plan = offload.plan_object_storage_offload(self.root, **self.select)
        result = offloading._run_offload(plan, self.transport)
        self.assertEqual(result["provider_get_call_count"], 0)
        self.assertEqual(result["provider_conditional_head_call_count"], 1)
        self.assertEqual(result["local_bytes_freed"], len(self.raw))
        self.assertEqual(self.transport.calls, [("FULL_GET", self.key)])
        self.assertFalse(self.dest.exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound exact removal")
    def test_formal_capture_offload_open_restore_twice_keeps_immutable_receipts(self):
        self.row = offloading._aged_row(self.raw)
        self.row["locations"] = [fixture._local(self.raw),
                                 {"provider": "object_storage", "availability": "declared_uploaded"}]
        fixture._write_local(self.root, self.raw)
        self.adopt()
        saved = {}
        for _ in range(2):
            delete_plan = offload.plan_object_storage_offload(self.root, **self.select)
            self.assertEqual(len(delete_plan.specs), 1, delete_plan.public_document())
            proof = offloading._ProofTransport({self.key: self.raw})
            deleted = offloading._run_offload(delete_plan, proof)
            self.assertEqual(deleted["provider_get_call_count"], 1, deleted)
            self.assertEqual(deleted["local_bytes_freed"], len(self.raw))
            self.assertFalse(self.dest.exists())
            self.assertEqual(proof.delete_calls, 0)
            open_plan = remote.plan_open(self.root, **self.open_select)
            result = opening.CleanupOpenTests.approved(
                self, remote.execute_open_approved, open_plan, operation="object_storage_open", **self.open_select,
                signer=lambda *args, **kwargs: "https://synthetic.invalid/sensitive", deliver=lambda url: True)
            self.assertTrue(result["ok"], result)
            self.assertFalse(self.dest.exists())
            plan = restore.plan_object_storage_restore(self.root, **self.select)
            result = fixture._run(plan, fixture._MemoryTransport({self.key: self.raw}))
            self.assertTrue(result["ok"], result)
            self.assertEqual(self.dest.read_bytes(), self.raw)
            for operation in [delete_plan, plan]:
                receipt = self.root / operation.specs[0].receipt_relative
                self.assertNotIn(receipt, saved)
                saved[receipt] = receipt.read_bytes()
        self.assertEqual(len(saved), 4)
        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
