"""Recover a signed mixed batch after a legacy registration stopped between receipts."""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_migration_bulk_review as bulk
from wom_kit import activity_cleanup as activity
from wom_kit import archive_services, migration_adoption_batch as batch, migration_review_control as control
from wom_kit import migration_offload as migration, object_storage_adoption as adoption
from wom_kit.exact_human_approval_workflow import ExactHumanApprovalWorkflowError


@unittest.skipUnless(os.name == "nt", "Windows authenticated selection and approval")
class MigrationAdoptionBatchTests(unittest.TestCase):
    def _fixture(self):
        suite = bulk.MigrationBulkReviewTests()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        f = suite.fixture
        path = f.root / "objects/manifests/files.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            row["locations"] = [location for location in row["locations"] if location.get("store_ref") != f.store_ref]
        f._write(path, rows)
        archive_services.index_archive(f.root)
        checked, _, transport = f.remote_review(declared_matches=True)
        selection = checked["selection_sha256"]
        record = control.read(f.root, selection, "batch-selection")
        return f, path, transport, selection, record

    def test_legacy_intermediate_receipt_partial_503_fresh_subset_and_resume(self):
        f, path, transport, selection, record = self._fixture()
        scope, inventory = record["scope"], record["inventory"]
        self.assertEqual(len(inventory["matches"]), 3)
        pending = record["adoption_required"]
        self.assertEqual(len(pending), 2)
        original = path.read_bytes()
        legacy = adoption.plan_object_storage_formal_adoption(
            f.root, key_map_path=f.mapping, store_ref=scope["store"], selected_object_ids=frozenset(pending))
        first, last = legacy.specs
        default = transport.head_object

        def interrupted(*, key, presence_only):
            if key == last.remote_key and presence_only:
                return {"presence_state": "unavailable", "reason": "head_http_error", "http_status": 503}
            return default(key=key, presence_only=presence_only)

        prepare_digest = activity.digest(["prepare", selection])

        def prepare(items, progress=None, already_registered=None):
            return batch.prepare_locations(
                f.root, selection_sha256=selection, preparation_sha256=prepare_digest, scope=scope,
                inventory=inventory, pending=items, already_registered=already_registered,
                reviewer="person:test", factory=lambda: transport, progress=progress)

        events = []
        with patch.object(transport, "head_object", interrupted):
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                adoption.execute_object_storage_formal_adoption(
                    legacy, reviewer_claim="person:test", transport_factory=lambda: transport)
            self.assertEqual(path.read_bytes(), original)
            old_receipt = (f.root / first.receipt_relative).read_bytes()
            result = prepare(pending, lambda *event: events.append(event))
        self.assertEqual(result["registered_ids"], {first.object_id})
        self.assertEqual(result["held"], {last.object_id: "object_storage_adoption_remote_unavailable"})
        self.assertEqual(result["item_refs"], [{"item_ref": batch.item_reference(selection, last.object_id),
            "stage": "location_registration_head", "reason_code": "object_storage_adoption_remote_unavailable",
            "provider_reason": "head_http_error", "http_status": 503,
            "retry_history": [{"provider_reason": "head_http_error", "http_status": 503}] * 2}])
        self.assertTrue(any(event[0] == "migration_location_publication" for event in events), events)
        self.assertEqual(result["metrics"]["full_get_count"], 1)
        self.assertEqual(result["metrics"]["presence_head_count"], 4)
        self.assertEqual(result["metrics"]["read_retry_count"], 2)
        self.assertNotIn(last.remote_key, json.dumps(result["item_refs"]))
        self.assertEqual((f.root / first.receipt_relative).read_bytes(), old_receipt)
        self.assertTrue(all(Path(item["path"]).is_file() for item in inventory["matches"]))
        remaining = migration._pending_locations(f.root, pending, scope)
        self.assertEqual(remaining, {last.object_id: last.remote_key})
        transport.reads.clear()
        existing = {first.object_id: first.remote_key}
        again = prepare(remaining, already_registered=existing)
        self.assertEqual(again["registered_ids"], {last.object_id})
        self.assertEqual(again["verified_existing_ids"], {first.object_id})
        self.assertEqual(again["held"], {})
        self.assertEqual(transport.reads, [(first.remote_key, True), (first.remote_key, False),
                                           (last.remote_key, True), (last.remote_key, False)])
        review = batch._read(f.root, again["progress_checkpoint_sha256"], batch._REVIEW)
        page = batch._read(f.root, review["pages"][0], batch._PAGE)
        self.assertEqual([row["object_id"] for row in page["matched"]], [last.object_id])
        self.assertEqual([row["object_id"] for row in page["verified_existing"]], [first.object_id])
        self.assertEqual(migration._pending_locations(f.root, pending, scope), {})
        for item in inventory["matches"]:
            self.assertTrue(Path(item["path"]).is_file())
        transport.reads.clear()
        with patch.object(transport, "head_object", interrupted):
            unavailable = prepare({}, already_registered=pending)
        self.assertEqual(unavailable["registered_ids"], set())
        self.assertEqual(unavailable["verified_existing_ids"], {first.object_id})
        self.assertEqual(unavailable["held"], {last.object_id: "object_storage_adoption_remote_unavailable"})
        self.assertIsNone(unavailable["formal_result"])
        transport.reads.clear()
        with patch.object(batch, "_store", side_effect=AssertionError("empty review persisted a page")):
            done = prepare({})
        self.assertEqual(done["metrics"]["registration_objects_checked"], 0)
        self.assertIsNone(done["progress_checkpoint_sha256"])
        self.assertEqual(transport.reads, [])

    def test_same_size_different_content_and_observations_from_another_invocation(self):
        f, path, transport, selection, record = self._fixture()
        scope = record["scope"]
        pending = record["adoption_required"]
        original = path.read_bytes()
        default = transport.head_object
        target = sorted(pending)[0]

        def changed_content(*, key, presence_only):
            response = default(key=key, presence_only=presence_only)
            if key == pending[target] and not presence_only:
                response["checksum_sha256"] = "1" * 64
            return response

        actual_writer = adoption.execute_object_storage_formal_adoption
        actual_load = batch.load_for_publication
        observed = {}

        def inspect_attempt(plan, transport, attempt):
            try:
                return actual_load(plan, transport, attempt)
            except adoption.ObjectStorageAdoptionError as error:
                observed["rejection"] = error.code
                raise

        def changed_attempt(plan, **options):
            observed["plan"] = plan
            self.assertEqual({spec.object_id for spec in plan.specs}, set(pending) - {target})
            options["migration_attempt"] = b"X" * 32
            return actual_writer(plan, **options)

        with patch.object(transport, "head_object", changed_content), patch.object(
                adoption, "execute_object_storage_formal_adoption", side_effect=changed_attempt), patch.object(
                batch, "load_for_publication", side_effect=inspect_attempt):
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                batch.prepare_locations(
                    f.root, selection_sha256=selection, preparation_sha256=activity.digest(["prepare", selection]),
                    scope=scope, inventory=record["inventory"], pending=pending, reviewer="person:test",
                    factory=lambda: transport)
        self.assertEqual(observed["rejection"], "object_storage_adoption_control_invalid")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(migration._pending_locations(f.root, pending, scope), pending)
        review = batch._read(f.root, observed["plan"].migration_observation_sha256, batch._REVIEW)
        page = batch._read(f.root, review["pages"][0], batch._PAGE)
        self.assertEqual(page["held"], [{"item_ref": batch.item_reference(selection, target),
            "stage": "location_registration_content", "reason_code": "remote_checksum_mismatch"}])
        self.assertTrue(all(Path(item["path"]).is_file() for item in record["inventory"]["matches"]))

    @staticmethod
    def _plan(fixture, oids):
        return adoption.plan_object_storage_formal_adoption(
            fixture.root, key_map_path=fixture.mapping, store_ref=fixture.store_ref,
            selected_object_ids=frozenset(oids))

    def test_competing_plan_commits_between_planning_and_archive_writer_lock(self):
        f, path, transport, _, record = self._fixture()
        pending = record["adoption_required"]
        stale = adoption._fresh_revalidated(self._plan(f, pending))
        first = stale.specs[0]
        options = {"reviewer_claim": "person:test", "transport_factory": lambda: transport}
        winner = self._plan(f, [first.object_id])
        self.assertTrue(adoption.execute_object_storage_formal_adoption(winner, **options)["ok"])
        after_winner = path.read_bytes()
        # Both callers validated the old plan; only the first has published.
        with patch.object(adoption, "_fresh_revalidated", return_value=stale):
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                adoption.execute_object_storage_formal_adoption(stale, **options)
        self.assertEqual(path.read_bytes(), after_winner)
        self.assertFalse((f.root / first.receipt_relative).exists())
        self.assertTrue((f.root / winner.specs[0].receipt_relative).is_file())

    def test_interrupted_formal_control_rejects_location_published_by_another_receipt(self):
        f, path, transport, _, record = self._fixture()
        pending = record["adoption_required"]
        # Legacy standalone controls require digest-addressed provider keys.
        keys = {oid: "originals/" + oid[7:] for oid in pending}
        f._write(f.mapping, [{"sha256": oid[7:], "remote_key": key} for oid, key in keys.items()])
        original_query = transport.head_object
        lookup = {key: pending[oid] for oid, key in keys.items()}
        transport.head_object = lambda *, key, presence_only: original_query(key=lookup[key], presence_only=presence_only)
        old = self._plan(f, pending)
        first, last = old.specs
        options = {"reviewer_claim": "person:test", "transport_factory": lambda: transport}
        query = transport.head_object
        authorities = []
        assert_approved = adoption._assert_approved

        def capture(*args):
            authority = assert_approved(*args)
            authorities.append(authority)
            return authority

        def stop(*, key, presence_only):
            if key == last.remote_key:
                return {"presence_state": "unavailable"}
            return query(key=key, presence_only=presence_only)

        with patch.object(adoption, "_assert_approved", side_effect=capture), patch.object(transport, "head_object", stop):
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                adoption.execute_object_storage_formal_adoption(old, **options)
        self.assertTrue((f.root / first.receipt_relative).is_file())
        key = authorities[0]
        execution = adoption.exact_operation_execution_sha256(old.manifest, approval_authority=key)
        winner = self._plan(f, [first.object_id])
        # Interrupt this competing operation after its manifest update. It can
        # resume using its own published receipt without adding a location.
        with patch.object(adoption, "_assert_approved", side_effect=capture), patch.object(
                adoption.FileExactOperationCheckpointStore, "finalize", side_effect=OSError):
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                adoption.execute_object_storage_formal_adoption(winner, **options)
        after_winner = path.read_bytes()
        own = authorities[-1]
        current = adoption.load_object_storage_formal_adoption_plan(f.root, manifest_sha256=winner.manifest.manifest_sha256)
        recovered = adoption.resume_object_storage_formal_adoption(current, approval_id=own.approval_id,
            execution_sha256=adoption.exact_operation_execution_sha256(winner.manifest, approval_authority=own), **options)
        self.assertTrue(recovered["ok"])
        self.assertEqual(path.read_bytes(), after_winner)
        loaded = adoption.load_object_storage_formal_adoption_plan(f.root, manifest_sha256=old.manifest.manifest_sha256)
        with patch.object(adoption, "_require_publishable_location", wraps=adoption._require_publishable_location) as check:
            with self.assertRaises(ExactHumanApprovalWorkflowError):
                adoption.resume_object_storage_formal_adoption(loaded, approval_id=key.approval_id,
                                                              execution_sha256=execution, **options)
            self.assertTrue(check.called)
        self.assertEqual(path.read_bytes(), after_winner)
        self.assertFalse((f.root / last.receipt_relative).exists())
        self.assertEqual(migration._pending_locations(f.root, {first.object_id: first.remote_key}, record["scope"]), {})
