"""An upgraded project can reuse a signed parent without approving deletion of held copies."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import test_migration_current_git_scope as fixtures
from wom_kit import archive_cli, archive_services


@unittest.skipUnless(os.name == "nt", "requires authenticated Windows selection records and native deletion")
class MigrationLocationPreparationTests(fixtures.CurrentGitProjectFixture):
    version = "0.4.74"
    mirror_pin = False

    def call(self, selection, connection, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive_cli.main(["object-storage-offload", str(self.fixture.root),
                                     "--apply-migration", selection, "--store-ref", self.fixture.store_ref,
                                     *connection, *args, "--format", "json"])
        return code, json.loads(output.getvalue())

    def prepare(self, parent, connection):
        code, plan = self.call(parent, connection, "--prepare-migration-locations", "--dry-run")
        self.assertEqual(code, 0, plan)
        return self.call(parent, connection, "--prepare-migration-locations", "--approve",
                         "--reviewed-by", "person:test", "--expected-manifest-sha256", plan["plan_sha256"])

    def sign_parent(self):
        f = self.fixture
        f.git(f.root, "init", "-q")
        f.git(f.root, "add", "--", "archive.yml", ".gitignore")
        f.git(f.root, "commit", "-qm", "Initial archive")
        archive_services.index_archive(f.root)
        checked, connection, store = f.remote_review(declared_matches=True)
        return checked["selection_sha256"], connection, store

    def test_resume_parent_after_git_update_preserves_unknown_and_reconciles_child_deletions(self):
        f = self.fixture
        other = f.source / "another-declared-copy"
        other.write_bytes(self.copy.read_bytes())
        parent, connection, store = self.sign_parent()
        f.git(self.roots[1], "commit", "--allow-empty", "-qm", "Updated installed project evidence")
        original = store.head_object

        def unavailable(*, key, presence_only):
            if key == "originals/owned" and presence_only:
                return {"presence_state": "unknown", "present": None, "http_status": 503}
            return original(key=key, presence_only=presence_only)

        with patch.object(store, "head_object", unavailable):
            code, first = self.prepare(parent, connection)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["state"], "migration_locations_partially_ready", first)
        self.assertEqual((first["ready_copy_count"], first["held_copy_count"], first["deleted_count"]), (2, 1, 0))
        self.assertTrue(all(p.is_file() for p in (self.copy, other, f.source/"owned.txt")))
        self.assertNotIn("originals/owned", json.dumps(first))
        code, stored = self.call(parent, connection, "--dry-run", "--migration-location-report",
                                 first["location_report_sha256"])
        self.assertEqual((code, stored["failed_items"]), (0, first["failed_items"]))
        ref = stored["failed_items"][0]["item_ref"]
        code, detail = self.call(parent, connection, "--dry-run", "--migration-location-report",
                                 first["location_report_sha256"], "--migration-item-ref", ref)
        self.assertEqual(code, 0, detail)
        self.assertEqual([row["path"] for row in detail["selected_item_copies"]], [str((f.source/"owned.txt").resolve())])
        self.assertNotIn("originals/owned", json.dumps(detail))
        code, _ = self.call(parent, connection, "--dry-run", "--migration-location-report",
                            first["location_report_sha256"], "--migration-item-ref", parent)
        self.assertNotEqual(code, 0)
        child = first["ready_selection_sha256"]
        code, rejected = self.call(child, connection, "--approve", "--reviewed-by", "person:test",
                                   "--expected-manifest-sha256", parent)
        self.assertNotEqual(code, 0, rejected)
        code, done = self.call(child, connection, "--approve", "--reviewed-by", "person:test",
                               "--expected-manifest-sha256", child)
        self.assertEqual((code, done.get("deleted_count")), (0, 2), done)
        self.assertTrue((f.source/"owned.txt").exists())
        code, next_selection = self.prepare(parent, connection)
        self.assertEqual(code, 0, next_selection)
        self.assertEqual(next_selection["previous_cleanup"]["absent_after_recorded_cleanup"], 2)
        self.assertEqual((next_selection["ready_copy_count"], next_selection["held_copy_count"]), (1, 0))
        last = next_selection["ready_selection_sha256"]
        code, done = self.call(last, connection, "--approve", "--reviewed-by", "person:test",
                               "--expected-manifest-sha256", last)
        self.assertEqual((code, done.get("deleted_count")), (0, 1), done)
        code, reconciled = self.prepare(parent, connection)
        self.assertEqual((code, reconciled["state"]), (0, "migration_selection_already_cleaned"), reconciled)
        self.assertEqual(reconciled["previous_cleanup"]["absent_after_recorded_cleanup"], 3)

    def test_partial_registration_on_original_apply_requires_separate_subset_approval(self):
        f = self.fixture
        parent, connection, store = self.sign_parent()
        real_head = store.head_object

        def intermittent(*, key, presence_only):
            if key == "originals/owned" and presence_only:
                return {"presence_state": "unknown", "present": None, "http_status": 503}
            return real_head(key=key, presence_only=presence_only)

        with patch.object(store, "head_object", intermittent):
            code, result = self.call(parent, connection, "--approve", "--reviewed-by", "person:test",
                                     "--expected-manifest-sha256", parent)
        self.assertEqual((code, result.get("state")), (0, "migration_locations_partially_ready"), result)
        self.assertEqual((result["ready_copy_count"], result["held_copy_count"], result["deleted_count"]), (1, 1, 0))
        self.assertTrue(self.copy.exists() and (f.source/"owned.txt").exists())
        self.assertNotEqual(result["ready_selection_sha256"], parent)

    def test_previously_registered_location_is_held_if_no_longer_available(self):
        f = self.fixture
        parent, connection, store = self.sign_parent()
        code, first = self.prepare(parent, connection)
        self.assertEqual((code, first["ready_copy_count"]), (0, 2), first)
        real_head = store.head_object

        def unavailable(*, key, presence_only):
            if key == "originals/owned":
                return {"presence_state": "unavailable", "present": None, "http_status": 503}
            return real_head(key=key, presence_only=presence_only)

        with patch.object(store, "head_object", unavailable):
            code, next_review = self.prepare(parent, connection)
        self.assertEqual((code, next_review["pending_location_count"]), (0, 0), next_review)
        self.assertEqual((next_review["ready_copy_count"], next_review["held_copy_count"], next_review["deleted_count"]),
                         (1, 1, 0))
        self.assertTrue(self.copy.exists() and (f.source/"owned.txt").exists())
