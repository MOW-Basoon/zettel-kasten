"""Synthetic migration records can protect specific paths without blocking unrelated staging."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wom_kit import activity_cleanup as activity
from wom_kit import migration_adoption_batch as adoption
from wom_kit import migration_location_preparation as locations
from wom_kit import migration_offload as migration
from wom_kit.staged_migration_evidence import journal_paths, protected_paths


class StagedMigrationDependencies(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="wom-staged-dependencies-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base / "archive"
        self.staging = self.root / "staging"
        self.staging.mkdir(parents=True)
        (self.root / "archive.yml").write_text(
            "archive_id: archive:personal:synthetic\narchive_type: personal\n", encoding="utf8")
        source = base / "migration"
        source.mkdir()
        self.key_map = self.staging / "keys.jsonl"
        self.key_map.write_bytes(b"")
        self.other = self.staging / "pending.txt"
        self.other.write_bytes(b"pending")
        self.ready = self._copy(source / "ready.txt", b"ready")
        self.pending = [self._copy(source / name, b"pending") for name in ("pending.txt", "second.txt")]
        self.local = self._copy(source / "local.txt", b"local")
        self.matches = [self.ready, *self.pending, self.local]
        self.old_hold = source / "protected.txt"
        self.old_hold.write_bytes(b"protected")
        self.expected = {Path(item["path"]) for item in self.matches} | {self.old_hold, self.key_map}
        self.scope = {
            "schema": "wom-kit/migration-offload-review/v1",
            "archive_id": "archive:personal:synthetic", "folder": str(source),
            "folder_state": activity._directory_state(source), "selection": "all_sessions",
            "batch_key_map": str(self.key_map), "batch_key_map_sha256": migration._key_map_sha256(self.key_map),
        }
        self.inventory = {
            "folder": str(source), "matches": self.matches, "missing_local_objects": 0,
            "held": [{"path": str(self.old_hold), "size": 9, "reason": "protected_file"}],
            "batch_git_evidence": {"project": str(base)},
            "remote_outcomes": {"verified_match": 4}, "remote_verified_count": 4, "remote_verified_bytes": 24,
        }
        self.documents = {}

    @staticmethod
    def _copy(path, data):
        path.write_bytes(data)
        state = activity.file_state(path)
        return dict(path=str(path), state=state, size=len(data), object_id="sha256:" + state["sha256"],
                    remote_key="objects/" + state["sha256"])

    def save(self, root, digest, name, document, **kwargs):
        self.assertEqual(root, self.root)
        self.assertEqual(digest, activity.digest(document))
        self.documents[name, digest] = deepcopy(document)

    def load(self, digest, name):
        doc = self.documents.get((name, digest))
        if doc is None or activity.digest(doc) != digest:
            raise ValueError("invalid synthetic control")
        return deepcopy(doc)

    def selection(self, name):
        record = {
            "schema": "wom-kit/migration-offload-verified/v1", "scope": self.scope,
            "review_sha256": activity.digest([self.scope, self.inventory]), "inventory": self.inventory,
            "adoption_required": {item["object_id"]: item["remote_key"] for item in self.inventory["matches"]},
        }
        parent = activity.digest(record)
        self.save(self.root, parent, name, record)
        return parent, record

    def reviewed(self):
        parent, record = self.selection("selection")
        inventory = record["inventory"]
        count = len(inventory["matches"])
        size = sum(item["size"] for item in inventory["matches"])
        return {
            "schema": record["schema"], "ok": True, "state": "remote_review_complete",
            "selection_sha256": parent, "deletion_performed": False, "remote_io": {},
            "migration_folder": {
                "verified_count": count, "verified_bytes": size, "held_count": 1, "held_bytes": 9,
                "held_reasons": {"protected_file": 1}, "missing_local_object_count": 0,
                "remote_outcomes": {"verified_match": count},
                "remote_verified_count": count, "remote_verified_bytes": size,
            },
            "managed_folder": {"separate_copy_count": 0, "separate_copy_bytes": 0, "selected_bytes": 0},
        }

    def partial(self, *, per_object=False, prior_cleanup=False):
        parent, record = self.selection("batch-selection")
        pending_id = self.pending[0]["object_id"]
        failure = {"stage": "location_registration_content", "reason_code": "remote_unavailable",
                   "item_ref": adoption.item_reference(parent, pending_id)}
        outcome = {"registered_ids": {self.ready["object_id"]}, "verified_existing_ids": set(),
                   "held": {pending_id: failure["reason_code"]}, "item_refs": [failure],
                   "metrics": {}, "progress_checkpoint_sha256": activity.digest("progress")}
        # Exercise the report and child selection producers, replacing external observations only.
        held = [] if prior_cleanup else [{**self.local, "reason": "migration_local_copy_changed"}]
        scope = (None, self.inventory["batch_git_evidence"])
        remaining = self.matches[:-1] if prior_cleanup else self.matches
        counts = {"present_with_recorded_identity_size_mtime": len(remaining)}
        if prior_cleanup:
            counts.update(absent_after_recorded_cleanup=1, absent_after_recorded_cleanup_bytes=self.local["size"])
        previous = (remaining, [], counts)
        args = SimpleNamespace(dry_run=True, reviewed_by="person:test")
        inputs = self.root, args, None, record, parent, record["adoption_required"]
        with (patch.object(locations, "_current_scope", return_value=scope),
              patch.object(locations, "_previous_cleanup", return_value=previous),
              patch.object(locations, "_inspect_copies", return_value=([self.ready, *self.pending], held)),
              patch.object(adoption, "prepare_locations", return_value=outcome),
              patch.object(migration, "_pending_locations", return_value={pending_id: "pending"}),
              patch.object(locations.control, "save", self.save)):
            args.expected_manifest_sha256 = locations.prepare(*inputs)["plan_sha256"]
            args.dry_run = False
            result = locations.prepare(*inputs)
        self.assertEqual(result["state"], "migration_locations_partially_ready")
        self.assertEqual(result["held_copy_count"], 2 if prior_cleanup else 3)
        if per_object:
            # Earlier releases emitted one remote failure per object, even for several physical copies.
            local = [row for row in result["failed_items"] if row["stage"] == "local_copy_review"]
            result["failed_items"] = [failure, *local]
            self.resign(result)
        return result

    def resign(self, payload):
        payload.pop("location_report_sha256")
        ref = activity.digest(payload)
        self.save(self.root, ref, "location-report", payload)
        payload["location_report_sha256"] = ref

    def test_tracked_approval_with_only_held_copies_returns_the_preview_selection(self):
        # The approved command can return a dry-run result with no writer
        # and no parent selection. Use the producer's exact return value.
        remote = {"service": "s3", "endpoint_host": "test.invalid", "bucket": "demo", "region": "auto"}
        self.scope.pop("batch_key_map")
        self.scope.pop("batch_key_map_sha256")
        self.scope.update(store="demo", provider="cloudflare-r2", remote=remote,
                          credential_refs=["fixture-access", "fixture-secret"])
        self.inventory.pop("batch_git_evidence")
        self.inventory["matches"] = []
        digest, record = self.selection("selection")
        args = SimpleNamespace(apply_migration=digest, store_ref="demo", provider_kind="cloudflare-r2",
                               endpoint_host="test.invalid", bucket="demo", region="auto",
                               access_key_id_ref="fixture-access", secret_access_key_ref="fixture-secret",
                               approve=True, dry_run=False)
        with (patch.object(migration.services, "require_existing_archive_root", return_value=self.root),
              patch.object(migration, "_require_private_path"),
              patch.object(migration.single_control, "read", return_value=None),
              patch.object(migration.cleanup, "_load_signed", return_value=record)):
            result = migration.cleanup_selection(self.root, args, None)
        self.assertEqual(result["state"], "verified_selection")
        self.assertEqual(result["held_count"], 1)
        self.assertNotIn("parent_selection_sha256", result)
        self.assertEqual(journal_paths(self.root, result, self.load), {self.old_hold})
        self.documents.clear()
        with self.assertRaises(ValueError):
            journal_paths(self.root, result, self.load)

    def test_completed_batch_with_remaining_items_protects_original_scope(self):
        partial = self.partial()
        report = {"schema": locations.CLEANUP_SCHEMA, "state": "complete", "ok": True,
                  "selection_sha256": partial["ready_selection_sha256"],
                  "parent_selection_sha256": partial["parent_selection_sha256"],
                  "cleanup_summary": {"remaining_copy_count": 3}}
        self.assertEqual(journal_paths(self.root, report, self.load), self.expected)
        self.assertEqual(journal_paths(self.root, {"state": "no_offload_targets"}, self.load), set())

    def test_held_copy_and_key_map_are_protected_but_an_unrelated_twin_is_not(self):
        paths = protected_paths(self.root, self.reviewed(), self.load)
        self.assertEqual(paths, self.expected)
        self.assertNotIn(self.other, paths)

    def test_single_review_protects_its_own_key_map(self):
        self.scope.pop("batch_key_map")
        self.scope.pop("batch_key_map_sha256")
        self.scope.update(single_copy_key_map=str(self.key_map), selection=self.ready["object_id"])
        self.inventory.pop("batch_git_evidence")
        self.inventory.update(matches=[self.ready], single_copy_evidence={"candidate": self.ready["path"]},
                              remote_outcomes={"verified_match": 1}, remote_verified_count=1, remote_verified_bytes=5)
        self.assertEqual(protected_paths(self.root, self.reviewed(), self.load),
                         {Path(self.ready["path"]), self.old_hold, self.key_map})

    def test_partial_registration_protects_each_copy_for_both_failure_formats(self):
        for per_object in (False, True):
            with self.subTest(per_object=per_object):
                payload = self.partial(per_object=per_object)
                self.assertEqual(len(payload["failed_items"]), 2 if per_object else 3)
                self.assertEqual(protected_paths(self.root, payload, self.load), self.expected)

    def test_a_replacement_after_recorded_cleanup_is_still_a_protected_path(self):
        payload = self.partial(prior_cleanup=True)
        self.assertEqual(protected_paths(self.root, payload, self.load), self.expected)

    def test_signed_report_cannot_rebind_a_ready_selection_to_another_parent(self):
        payload = self.partial()
        child = self.load(payload["ready_selection_sha256"], "batch-selection")
        child["parent_selection_sha256"] = activity.digest("other parent")
        payload["ready_selection_sha256"] = activity.digest(child)
        self.save(self.root, payload["ready_selection_sha256"], "batch-selection", child)
        self.resign(payload)
        with self.assertRaises(ValueError):
            protected_paths(self.root, payload, self.load)

    def test_signed_report_must_cover_the_unresolved_physical_copies(self):
        payload = self.partial()
        payload["failed_items"].pop()
        self.resign(payload)
        with self.assertRaises(ValueError):
            protected_paths(self.root, payload, self.load)

    def test_remote_review_counts_and_byte_totals_are_bound_to_the_selection(self):
        for field in ("verified_count", "verified_bytes", "held_count", "held_bytes"):
            with self.subTest(field=field):
                payload = self.reviewed()
                payload["migration_folder"][field] += 1
                with self.assertRaises(ValueError):
                    protected_paths(self.root, payload, self.load)

    def test_a_missing_control_cannot_release_the_other_paths(self):
        payload = self.partial()
        for name, field in (("batch-selection", "parent_selection_sha256"),
                            ("batch-selection", "ready_selection_sha256"),
                            ("location-report", "location_report_sha256")):
            key = name, payload[field]
            with self.subTest(field=field):
                missing = self.documents.pop(key)
                with self.assertRaises(ValueError):
                    protected_paths(self.root, payload, self.load)
                self.documents[key] = missing

    def test_output_must_match_its_stored_report(self):
        payload = self.partial()
        with self.assertRaises(ValueError):
            protected_paths(self.root, {**payload, "failed_items": []}, self.load)

    def test_another_archives_selection_cannot_narrow_the_hold(self):
        self.scope["archive_id"] = "archive:personal:another"
        with self.assertRaises(ValueError):
            protected_paths(self.root, self.reviewed(), self.load)

    def test_a_malformed_held_path_cannot_be_ignored(self):
        for path in ("relative.txt", str(self.old_hold.parent / ".." / "other.txt")):
            with self.subTest(path=path):
                self.inventory["held"][0]["path"] = path
                with self.assertRaises(ValueError):
                    protected_paths(self.root, self.reviewed(), self.load)
