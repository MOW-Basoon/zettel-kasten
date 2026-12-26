"""Letter 202: targeted remote retries must not relax any local-copy hold."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_migration_offload as migration_tests
import test_v0421_lifecycle_batches_exact_approval as approval_tests
from wom_kit import migration_offload as migration, migration_review_control as control
from wom_kit import migration_verification as review, object_storage_restore as restore
from wom_kit.remote_preservation_proof import ProofStore


class MigrationVerificationTests(unittest.TestCase):
    _write = staticmethod(migration_tests.MigrationOffloadTests._write)
    run_command = migration_tests.MigrationOffloadTests.run_command

    def setUp(self):
        migration_tests.MigrationOffloadTests.setUp(self)
        self.flags, self.transport = migration_tests.MigrationOffloadTests.verification_transport(
            self, declared_matches=True)
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.external = Path(area.name)
        known = patch.object(control, "_local_state_root", return_value=self.external)
        known.start()
        self.addCleanup(known.stop)
        self.body = b"declared original"
        self.oid = "sha256:" + hashlib.sha256(self.body).hexdigest()
        self.key = "originals/declared"
        self.conditionals = []
        self.version = '"version-one"'
        self.unreadable = set()
        whole = self.transport.head_object

        def get(*, key, presence_only):
            if key in self.unreadable:
                return {"presence_state": "unavailable", "reason": "get_http_error", "http_status": 403}
            return {**whole(key=key, presence_only=presence_only), "whole_get_etag": self.version}

        def conditional(*, key, etag):
            self.conditionals.append((key, etag))
            return {"state": "unchanged" if etag == self.version else "changed", "etag": self.version,
                    "size": len(self.body if key == self.key else b"owned original")}

        self.transport.head_object = get
        self.transport.head_object_if_match = conditional

    def record_restore_proof(self):
        spec = SimpleNamespace(receipt_relative="private/test", receipt_generation=1,
                               remote_key=self.key, object_id=self.oid, size_bytes=len(self.body))
        plan = SimpleNamespace(archive_root=self.root, store_ref=self.store_ref, mode=restore.MODE_VERIFY_ONLY,
                               concurrent=False, specs=[spec])
        writer = restore._Writer(plan, self.transport, execution_sha256="sha256:" + "a" * 64)
        check = restore._verify_remote_stream(plan, spec, writer.verifier, heartbeat=lambda: None)
        self.assertEqual(check[-1], "get_rehash_whole_object")
        self.assertEqual(writer.verifier.proof_write_count, 1)
        self.transport.reads.clear()

    def preview(self, *extra, only=None):
        code, result = self.run_command("--dry-run", *self.flags, *extra, only=only)
        self.assertEqual(code, 0, result)
        return result

    def approve(self, preview, only=None):
        code, result = self.run_command("--approve", "--reviewed-by", "person:test", *self.flags,
            "--expected-manifest-sha256", preview["plan_sha256"], only=only)
        self.assertEqual(code, 0, result)
        self.assertFalse(result["deletion_performed"])
        return result

    def test_restore_proof_survives_no_selection_and_no_writable_archive(self):
        self.record_restore_proof()
        marker = self.root.parent / ".git"
        marker.mkdir()
        (marker / "objects").mkdir()
        with patch.object(ProofStore, "load", side_effect=AssertionError("dry run must not open proofs")):
            preview = self.preview(only=self.oid)
        budget = preview["remote_read_budget"]
        self.assertEqual((budget["proof_storage"], budget["proof_candidate_count"]), ("read_only", 1))
        self.assertTrue(budget["proof_storage_reason"])
        self.assertFalse(budget["proof_candidates_authenticated"])
        self.assertEqual(budget["expected_full_read_bytes_if_candidates_unchanged"], 0)
        self.assertEqual(budget["maximum_full_read_bytes"], len(self.body))
        self.assertEqual(self.conditionals, [])
        result = self.approve(preview, only=self.oid)
        self.assertEqual(self.transport.reads, [])
        self.assertEqual(self.conditionals, [(self.key, self.version)])
        self.assertEqual(result["remote_io"]["proof_reuse_count"], 1)
        self.assertEqual(result["remote_io"]["full_get_bytes"], 0)
        self.assertEqual(result["migration_folder"]["remote_verified_count"], 1)
        self.assertEqual(result["migration_folder"]["verified_count"], 0)
        self.assertIsNone(result["selection_sha256"])
        self.assertEqual((self.source / "declared.txt").read_bytes(), self.body)

    def test_plain_text_budget_and_missing_validator_are_explicit(self):
        (self.root.parent / ".git").mkdir()
        self.version = 'W/"weak"'
        code, text = self.run_command("--dry-run", *self.flags, only=self.oid, output_format="text")
        self.assertEqual(code, 0, text)
        self.assertIn("Objects without writable proof storage: 1", text)
        self.assertIn(f"read {len(self.body)} bytes", text)
        preview = self.preview(only=self.oid)
        code, text = self.run_command("--approve", *self.flags, "--reviewed-by", "person:test",
            "--expected-manifest-sha256", preview["plan_sha256"], only=self.oid, output_format="text")
        self.assertEqual(code, 0, text)
        self.assertIn("Missing strong validator: 1", text)
        self.assertIn("New proofs saved: 0", text)
        self.assertNotIn(self.oid[7:], text)

    def test_corrupt_and_changed_proofs_require_a_whole_get(self):
        self.record_restore_proof()
        (self.root.parent / ".git").mkdir()
        self.version = '"changed"'
        changed = self.approve(self.preview(only=self.oid), only=self.oid)
        self.assertEqual(changed["remote_io"]["proof_reuse_count"], 0)
        self.assertEqual(changed["remote_io"]["full_get_bytes"], len(self.body))
        self.assertEqual(changed["remote_io"]["proof_storage"], "read_only")
        self.assertEqual(changed["remote_io"]["proof_write_skipped_count"], 1)
        self.assertEqual(changed["remote_io"]["proof_write_failure_count"], 0)
        saved, = (self.root / "profiles/local/remote-byte-proofs").rglob("*.json")
        saved.write_bytes(b"corrupt")
        self.conditionals.clear()
        corrupt = self.approve(self.preview(only=self.oid), only=self.oid)
        self.assertEqual(corrupt["remote_io"]["full_get_bytes"], len(self.body))
        self.assertEqual(self.conditionals, [])

    def test_private_index_and_only_retry_then_batch_revalidates_both(self):
        destination = self.external / "private.json"
        preview = self.preview("--private-plan-output", str(destination))
        self.assertTrue(preview["private_plan_written"])
        index = json.loads(destination.read_bytes())
        self.assertEqual(index["plan_sha256"], preview["plan_sha256"])
        self.assertEqual(self.transport.reads, [])
        self.unreadable.add(self.key)
        checked = self.approve(preview)
        metrics = checked["remote_io"]
        self.assertEqual(metrics["retry_plan_sha256"], index["plan_sha256"])
        number, = [item["item_number"] for item in index["items"] if item["object_id"] == self.oid]
        self.assertEqual(metrics["retry_item_ranges"], [[number, number]])
        self.assertEqual(metrics["retry_unique_object_bytes"], len(self.body))
        for private in (self.oid[7:], self.key, str(destination), "declared.txt"):
            self.assertNotIn(private, json.dumps([preview, checked]))
        self.unreadable.clear()
        self.transport.reads.clear()
        retry = self.approve(self.preview(only=self.oid), only=self.oid)
        self.assertEqual(self.transport.reads, [(self.key, False)])
        self.assertEqual(retry["remote_io"]["proof_write_count"], 1)
        self.assertNotIn("retry_item_ranges", retry["remote_io"])
        again = self.preview()
        self.assertEqual(again["remote_read_budget"]["expected_full_read_bytes_if_candidates_unchanged"], 0)
        self.assertEqual(self.approve(again)["remote_io"]["proof_reuse_count"], 2)
        self.assertEqual(self.transport.reads, [(self.key, False)])

    def test_private_index_refuses_existing_and_source_paths(self):
        existing = self.external / "existing.json"
        existing.write_bytes(b"preserve me")
        (self.external / ".git").mkdir()
        for path in (existing, self.root / "no.json", self.source / "no.json",
                     self.external / ".git" / "no.json", self.external / "existing.json:index"):
            code, result = self.run_command("--dry-run", *self.flags, "--private-plan-output", str(path))
            self.assertNotEqual(code, 0, result)
        self.assertEqual(existing.read_bytes(), b"preserve me")
        self.assertFalse((self.root / "no.json").exists())
        self.assertFalse((self.source / "no.json").exists())
        self.assertFalse((self.external / ".git" / "no.json").exists())
        self.assertFalse(self.transport.reads)

    def test_duplicate_copies_and_equal_sizes_have_unique_retry_numbers(self):
        items = [{"object_id": str(i).zfill(5), "size": 7} for i in range(1148)]
        inventory = {"matches": [*items, *items], "held": []}
        failed = [{**item, "remote_state": "verification_unavailable"} for item in items[1:]]
        report = review.retry_report(inventory, [*failed, *failed], "plan")
        self.assertEqual(report["retry_item_ranges"], [[2, 1148]])
        self.assertEqual(report["retry_unique_object_bytes"], 1147 * 7)

    @unittest.skipUnless(os.name == "nt", "Windows private migration storage")
    def test_pair_scope_can_revalidate_restore_and_persist_only_outside_project(self):
        self.record_restore_proof()
        (self.root.parent / ".git").mkdir()
        inventory = {"held": [{"object_id": self.oid, "remote_key": self.key, "size": len(self.body),
                                "remote_check_only": True, "reason": "protected_provenance",
                                "formal_capture": True}], "matches": [], "folder": str(self.source)}

        def check():
            metrics = {}
            reviewed = migration.verify_inventory(self.root, inventory, provider="cloudflare-r2",
                store_ref=self.store_ref, remote_binding=self.transport.preservation_binding(),
                transport=self.transport, execution_sha256="sha256:" + "b" * 64, persist_proofs=False,
                key_provider=approval_tests._KeyProvider(), io_metrics=metrics)
            self.assertEqual(reviewed["matches"], [])
            self.assertEqual(metrics["proof_storage"], "private_migration")
            return metrics

        self.assertEqual(check()["proof_reuse_count"], 1)
        self.version = '"updated"'
        self.assertEqual(check()["proof_write_count"], 1)
        blob, = self.external.rglob("*.bin")
        self.assertNotIn(self.key.encode("utf-8"), blob.read_bytes())
        self.assertEqual(check()["proof_reuse_count"], 1)
        self.assertEqual(self.transport.reads, [(self.key, False)])

    @unittest.skipUnless(os.name == "nt", "Windows private migration storage")
    def test_unresolved_pair_never_writes_in_project_or_for_unrelated_objects(self):
        marker = self.root.parent / ".git"
        marker.mkdir()
        (marker / "objects").mkdir()
        formal = {"object_id": self.oid, "remote_key": self.key, "size": len(self.body),
                  "remote_check_only": True, "reason": "protected_provenance", "formal_capture": True}
        unrelated = {"object_id": "sha256:" + hashlib.sha256(b"owned original").hexdigest(),
                     "remote_key": "originals/owned", "size": len(b"owned original"),
                     "remote_check_only": True, "reason": "migration_git_inventory_unavailable"}
        inventory = {"held": [formal, unrelated], "matches": [], "folder": str(self.source)}

        def run():
            metrics = {}
            checked = migration.verify_inventory(self.root, inventory, provider="cloudflare-r2",
                store_ref=self.store_ref, remote_binding=self.transport.preservation_binding(),
                transport=self.transport, execution_sha256="sha256:" + "c" * 64, persist_proofs=False,
                key_provider=approval_tests._KeyProvider(), io_metrics=metrics)
            self.assertEqual(checked["matches"], [])
            self.assertEqual(checked["remote_verified_count"], 2)
            return metrics

        for unsafe in (self.root, self.source, self.root.parent):
            with patch.object(control, "_local_state_root", return_value=unsafe):
                metrics = run()
                self.assertEqual(metrics["proof_storage"], "read_only")
                self.assertEqual(metrics["proof_storage_reason"], "paired_control_inside_project")
                self.assertEqual(metrics["proof_write_skipped_count"], 2)
                self.assertFalse((unsafe / "WOM").exists())
        first = run()
        self.assertEqual((first["proof_write_count"], first["proof_write_skipped_count"]), (1, 1))
        second = run()
        self.assertEqual((second["proof_reuse_count"], second["full_get_bytes"]), (1, len(b"owned original")))
