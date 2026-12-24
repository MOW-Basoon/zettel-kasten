"""Reconcile a formal HEAD receipt left between a write and its checkpoint."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_object_storage_adoption as fixtures
from test_v0421_lifecycle_batches_exact_approval import _KeyProvider
from wom_kit import archive_cli, exact_human_approval_windows as windows
from wom_kit import exact_human_approval_workflow as workflow
from wom_kit import object_storage_adoption as adoption
from wom_kit import object_storage_restore as restore
from wom_kit.object_storage_scope import ObjectScope

REVIEWER = "person:operator"


class _Dialog:
    calls = 0

    def show(self, **kwargs):
        self.calls += 1
        return (windows.APPROVE_BUTTON_ID, True)


class AdoptionRecoveryTests(unittest.TestCase):
    count = 6
    boundary = 4
    literal = False

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.literal = self.literal or self._testMethodName == "test_original_mapping_required"
        fixture = fixtures.ObjectStorageFormalAdoptionPlanTests()
        self.root = fixture._root(parent)
        self.store = "storage:account:test"
        rows = [
            fixture._row(
                f"sample-{i:05d}".encode(), logical_key=f"local/{i}",
                mime="application/octet-stream",
                locations=[{"provider": "object_storage", "availability": "declared_uploaded"}],
            )
            for i in range(self.count)
        ]
        fixture._write_rows(self.root, rows)
        self.original_ids = tuple(sorted(row["object_id"] for row in rows))
        mapping = [
            {"sha256": row["sha256"], "remote_key": "confidential/" + (
                f"file-{i}.bin" if self.literal else row["sha256"]
            )}
            for i, row in enumerate(rows)
        ]
        self.map = fixture._write_map(parent, mapping)
        self.transport = fixtures._MemoryHeadTransport({
            item["remote_key"]: row["size_bytes"] for item, row in zip(mapping, rows)
        })
        self.bucket = "zettel-kasten-object-storage-adoption-objets"
        self.endpoint = "private.example.invalid"
        self.transport.preservation_binding = lambda: {
            "service": "s3", "endpoint_host": self.endpoint,
            "bucket": self.bucket, "region": "auto",
        }
        self.dialog = _Dialog()
        stack.enter_context(patch.object(windows, "_CtypesTaskDialogNative", return_value=self.dialog))
        stack.enter_context(patch.object(workflow, "_production_key_provider", return_value=_KeyProvider()))
        stack.enter_context(patch.object(
            archive_cli, "_object_storage_preservation_transport_factory", return_value=lambda: self.transport,
        ))
        self.args = ["object-storage-adopt-existing", str(self.root), "--formal-adoption", "--format", "json",
                     "--endpoint-host", self.endpoint, "--bucket", self.bucket]
        self.inputs = ["--key-map", str(self.map), "--store-ref", self.store]
        code, preview = self.invoke("--dry-run", *self.inputs)
        self.assertEqual(code, 0, preview)
        self.manifest = preview["plan_sha256"]
        self.args += ["--expected-manifest-sha256", self.manifest, "--reviewed-by", REVIEWER]
        self.extra = ["--key-map", str(self.map)] if self.literal else []

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = archive_cli.main([*self.args, *args])
        for canary in ("confidential/", "private-cause", str(self.map), self.store):
            self.assertNotIn(canary, out.getvalue() + err.getvalue())
        return code, json.loads(out.getvalue())

    def interrupt(self):
        # Return unavailable on the independent read of the just-written receipt.
        real = self.transport.head_object

        def head(**kwargs):
            reply = real(**kwargs)
            if self.transport.head_calls == self.boundary * 2:
                raise OSError("private-cause")
            return reply

        with patch.object(self.transport, "head_object", head):
            code, result = self.invoke("--approve", *self.inputs)
        self.assertEqual(code, 1)
        self.assertEqual(self.dialog.calls, 1)
        self.assertEqual(self.transport.head_calls, self.boundary * 2, result)
        self.receipts = sorted((self.root / adoption.RECEIPT_ROOT).glob("*.json"))
        self.assertEqual(len(self.receipts), self.boundary)
        self.checkpoint, = list((self.root / "profiles/local/exact-operations").rglob("*.jsonl"))
        self.assertEqual(len(self.checkpoint.read_bytes().splitlines()), (self.boundary - 1) * 3 + 1)
        return result

    def test_resume_after_independent_verification_interruption(self):
        failure = self.interrupt()
        self.assertEqual(failure["effects_state"], "unknown")
        self.assertEqual(failure["cause_code"], "object_storage_adoption_remote_unavailable")
        self.assertEqual(failure["cause_stage"], "domain_writer")
        self.assertIn("--recovery-status", " ".join(failure["next_safe_actions"]))
        before = {p: p.read_bytes() for p in [self.checkpoint, *self.receipts]}
        code, status = self.invoke("--dry-run", "--recovery-status", *self.extra)
        self.assertEqual(code, 0, status)
        self.assertEqual(self.transport.head_calls, self.boundary * 2)
        self.assertTrue(status["resume_supported"])
        self.assertFalse(status["writes_performed"])
        self.assertEqual(status["journal_verified_count"], self.boundary - 1)
        self.assertEqual(status["verified_receipt_count"], self.boundary)
        self.assertEqual(status["receipt_pending_journal_count"], 1)
        self.assertEqual(status["unconfirmed_count"], self.count - self.boundary)
        self.assertEqual(status["projected_count"], 0)
        self.assertEqual(status["pending_projection_count"], self.boundary)
        self.assertEqual(failure["progress_summary"]["verified_receipt_count"], self.boundary)
        self.assertIn("--resume", " ".join(status["next_safe_actions"]))
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        code, result = self.invoke("--approve", "--resume", "--store-ref", self.store, *self.extra)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["formal_adoption_count"], self.count)
        self.assertEqual(self.transport.head_calls, self.boundary * 3 + (self.count - self.boundary) * 2)
        self.assertEqual(self.transport.put_calls, 0)
        self.assertEqual(self.dialog.calls, 1)
        self.assertFalse(result["content_hash_verified"])
        for path in self.receipts:
            self.assertEqual(path.read_bytes(), before[path])
        self.assertTrue(self.checkpoint.read_bytes().startswith(before[self.checkpoint]))
        records = (self.root / "objects/manifests/files.jsonl").read_text(encoding="utf8").splitlines()
        self.assertEqual(len(records), self.count)
        for row in map(json.loads, records):
            owned = [loc for loc in row["locations"] if loc.get("store_ref") == self.store]
            self.assertEqual(len(owned), 1)
            self.assertIs(owned[0]["byte_verification_by_wom_kit"], False)
        verify = restore.plan_object_storage_restore(
            self.root, store_ref=self.store, mode=restore.MODE_VERIFY_ONLY,
            scope=ObjectScope("object_list", self.original_ids),
        )
        self.assertEqual(verify.counts["verify_target_count"], self.count)
        self.assertEqual(verify.counts["remote_evidence_missing_count"], 0)
        self.assertEqual(
            {spec.object_id for spec in verify.specs},
            set(self.original_ids),
        )
        code, _ = self.invoke("--approve", "--resume", "--store-ref", self.store, *self.extra)
        self.assertEqual(code, 1)
        self.assertEqual(self.dialog.calls, 1)

    def test_original_mapping_required(self):
        failure = self.interrupt()
        self.assertIn("--key-map", failure["next_safe_actions"][0])
        check = ("--dry-run", "--recovery-status")
        code, result = self.invoke(*check)
        self.assertEqual(code, 1)
        self.assertEqual(result["cause_code"], "object_storage_adoption_original_key_map_required")
        self.assertEqual(self.invoke(*check, *self.extra)[0], 0)
        self.map.write_bytes(self.map.read_bytes() + b"\n")
        code, result = self.invoke(*check, *self.extra)
        self.assertEqual(code, 1)
        self.assertEqual(result["cause_code"], "object_storage_adoption_key_map_invalid")
        self.assertEqual(self.transport.head_calls, self.boundary * 2)

    def test_wrong_reviewer_or_store_and_damaged_receipt_or_journal_fail_closed(self):
        self.interrupt()
        check = ("--dry-run", "--recovery-status")
        self.assertEqual(self.invoke(*check, "--reviewed-by", "person:other")[0], 1)
        self.assertEqual(self.invoke("--approve", "--resume", "--store-ref", "storage:account:other")[0], 1)
        receipt = self.receipts[-1]
        original = receipt.read_bytes()
        doc = json.loads(original)
        doc["byte_verification_by_wom_kit"] = 0  # not a JSON boolean
        receipt.write_text(json.dumps(doc), encoding="utf8")
        code, result = self.invoke(*check)
        self.assertEqual(code, 1)
        self.assertEqual(result["cause_code"], "object_storage_adoption_receipt_conflict")
        receipt.write_bytes(original)
        checkpoint = self.checkpoint.read_bytes()
        self.checkpoint.write_bytes(b"{}\n" + checkpoint)
        self.assertEqual(self.invoke(*check)[0], 1)
        self.assertEqual(self.invoke("--approve", "--resume", "--store-ref", self.store)[0], 1)
        self.assertEqual(self.transport.head_calls, self.boundary * 2)
        self.assertEqual(self.dialog.calls, 1)
        self.assertEqual(self.transport.put_calls, 0)

    def test_mismatched_registered_bucket_does_not_contact_provider(self):
        self.interrupt()
        code, result = self.invoke("--approve", "--resume", "--store-ref", self.store, "--bucket", "other")
        self.assertEqual(code, 1)
        self.assertEqual(result["cause_code"], "object_storage_adoption_setup_evidence_mismatch")
        self.assertEqual(self.transport.head_calls, self.boundary * 2)
        self.assertEqual(self.dialog.calls, 1)
        self.assertEqual(self.transport.put_calls, 0)

    def test_existing_receipt_cannot_authorize_projection_after_object_disappears(self):
        self.interrupt()
        prior_manifest = (self.root / "objects/manifests/files.jsonl").read_bytes()
        self.transport.objects.clear()
        code, result = self.invoke("--approve", "--resume", "--store-ref", self.store)
        self.assertEqual(code, 1)
        self.assertEqual(result["cause_code"], "object_storage_adoption_remote_missing")
        self.assertEqual((self.root / "objects/manifests/files.jsonl").read_bytes(), prior_manifest)
        self.assertEqual(self.transport.put_calls, 0)
        self.assertEqual(self.dialog.calls, 1)
