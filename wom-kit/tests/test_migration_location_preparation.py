"""An upgraded project can reuse a signed parent without approving deletion of held copies."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import test_migration_current_git_scope as fixtures
from wom_kit import archive_cli, archive_services, activity_cleanup, migration_offload


class ReconciliationTests(unittest.TestCase):
    def test_an_intent_or_access_denial_is_not_a_completed_cleanup(self):
        item = {"path": "synthetic-copy"}
        receipt = {"selection": "parent", "item": activity_cleanup.digest(item)}
        for receipts, error, expected in (
                ([receipt], PermissionError(), "migration_local_copy_unreadable"),
                ([None, receipt], FileNotFoundError(), "migration_absent_after_unconfirmed_intent"),
                ([None, None], FileNotFoundError(), "migration_absent_without_cleanup_receipt"),
                ([receipt], FileNotFoundError(), "absent_after_recorded_cleanup")):
            with self.subTest(expected=expected), patch.object(migration_offload, "_batch_receipt", side_effect=receipts), \
                    patch.object(activity_cleanup, "_safe_path", side_effect=error):
                self.assertEqual(migration_offload._batch_copy_state(None, "parent", item), (expected, None))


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

    def test_resume_distinguishes_preparation_and_last_remote_check_per_physical_copy(self):
        f = self.fixture
        duplicate = f.source / "second-declared-copy"
        duplicate.write_bytes(self.copy.read_bytes())
        parent, connection, store = self.sign_parent()
        original = store.head_object

        def prepare_failure(*, key, presence_only):
            if key == "originals/owned":
                return {"presence_state": "unavailable", "present": None, "reason": "head_http_error",
                        "http_status": 403}
            return original(key=key, presence_only=presence_only)

        with patch.object(store, "head_object", prepare_failure):
            code, prepared = self.prepare(parent, connection)
        self.assertEqual(code, 0, prepared)
        child = prepared["ready_selection_sha256"]
        code, preview = self.call(child, connection, "--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["preparation_held_count"], 1)
        self.assertEqual(preview["original_held_count"] + 1, preview["held_count"])
        calls = []

        def cleanup_failure(*, key, presence_only):
            calls.append(key)
            if len(calls) == 1:
                return original(key=key, presence_only=presence_only)
            return {"presence_state": "unavailable", "present": None, "reason": "get_http_error",
                    "http_status": 503, "private": "hidden-provider-details"}

        progress_log = self.project / "private-review" / "progress.jsonl"
        with patch.object(store, "head_object", cleanup_failure):
            code, result = self.call(child, connection, "--approve", "--reviewed-by", "person:test",
                                     "--progress-log", str(progress_log), "--expected-manifest-sha256", child)
        stages = {json.loads(line)["stage"] for line in progress_log.read_text(encoding="utf-8").splitlines()}
        self.assertTrue({"migration-git-review", "migration-copy-streams", "migration-cleanup-batch"} <= stages)
        self.assertEqual(code, 1, result)
        self.assertEqual(result["cleanup_summary"], {"original_copy_count": 3, "completed_copy_count": 1,
                         "remaining_copy_count": 2, "preparation_held_count": 1, "cleanup_held_count": 1})
        self.assertEqual(result["remote_io"]["read_retry_count"], 2)
        self.assertEqual(len(calls), 4)
        failure, = result["failed_items"]
        self.assertEqual((failure["stage"], failure["provider_reason"], failure["http_status"]),
                         ("cleanup_remote_verification", "get_http_error", 503))
        self.assertEqual(len(failure["retry_history"]), 2)
        self.assertTrue(failure["next_safe_action"])
        for private in ("hidden-provider-details", "originals/declared", str(f.source)):
            self.assertNotIn(private, json.dumps(result, ensure_ascii=False))
        text = io.StringIO()
        with redirect_stdout(text):
            archive_cli.print_object_storage_offload_result(result, "text")
        self.assertIn("준비 중 1개 + 삭제 직전 1개", text.getvalue().splitlines()[0])
        self.assertIn("get_http_error HTTP 503", text.getvalue())
        code, detail = self.call(parent, connection, "--dry-run", "--migration-location-report",
                                 result["location_report_sha256"], "--migration-item-ref", failure["item_ref"])
        self.assertEqual(code, 0, detail)
        self.assertFalse(detail["cleanup_ok"])
        self.assertEqual((detail["report_only"], detail["deleted_count"], detail["local_bytes_freed"],
                          detail["recorded_deleted_count"]), (True, 0, 0, 1))
        survivor, = [path for path in (self.copy, duplicate) if path.is_file()]
        self.assertEqual([row["path"] for row in detail["selected_item_copies"]], [str(survivor.resolve())])
        self.assertEqual(survivor.read_bytes(), b"declared original")
        self.assertEqual((f.source / "owned.txt").read_bytes(), b"owned original")
        store.reads.clear()
        previous = ["--previous-ready-selection-sha256", child]
        code, plan = self.call(parent, connection, "--prepare-migration-locations", "--dry-run", *previous)
        self.assertEqual(code, 0, plan)
        summary = plan["resume_summary"]
        self.assertEqual((summary["completed_copy_count"], summary["recheck_copy_count"],
                          summary["previous_ready_remaining_count"], summary["outside_previous_ready_count"]),
                         (1, 2, 1, 1))
        self.assertEqual(summary["previous_ready_remaining_refs"], [failure["item_ref"]])
        self.assertIsNone(summary["full_read_object_count"])
        self.assertEqual(summary["previous_failure_report_sha256"], result["location_report_sha256"])
        self.assertEqual(summary["previous_failure_reasons"], {failure["reason_code"]: 1})
        self.assertIn("--migration-location-report", summary["previous_failure_review_args"])
        self.assertIn(result["location_report_sha256"], plan["next_safe_actions"][0])
        code, prior = self.call(parent, connection, "--prepare-migration-locations", "--dry-run", *previous,
                                "--migration-item-ref", failure["item_ref"])
        self.assertEqual((code, prior["selected_item_copies"]), (0, detail["selected_item_copies"]))
        self.assertEqual(prior["failed_items"], [failure])
        from wom_kit import migration_review_control as control
        with patch.object(control, "location_report_refs", return_value=[]):
            code, unknown = self.call(parent, connection, "--prepare-migration-locations", "--dry-run", *previous,
                                      "--migration-item-ref", failure["item_ref"])
        self.assertEqual(code, 0, unknown)
        self.assertEqual(unknown["failed_items"][0]["cause_detail"], "원인 확인 불가")
        for flags in (["--dry-run", *previous], ["--prepare-migration-locations", "--dry-run",
                                                "--previous-ready-selection-sha256", parent],
                      ["--prepare-migration-locations", *previous, "--approve", "--reviewed-by", "person:test",
                       "--expected-manifest-sha256", plan["plan_sha256"]]):
            self.assertNotEqual(self.call(parent, connection, *flags)[0], 0)
        self.assertEqual(store.reads, [])
        code, resumed = self.call(parent, connection, "--prepare-migration-locations", "--approve",
                                  "--reviewed-by", "person:test", "--expected-manifest-sha256", plan["plan_sha256"])
        self.assertEqual((code, resumed.get("ready_copy_count")), (0, 2), resumed)
        ready = resumed["ready_selection_sha256"]
        code, done = self.call(ready, connection, "--approve", "--reviewed-by", "person:test",
                               "--expected-manifest-sha256", ready)
        self.assertEqual((code, done["deleted_count"], done["cleanup_summary"]["completed_copy_count"]), (0, 2, 3))
        self.assertEqual(done["cleanup_summary"]["remaining_copy_count"], 0)
        self.assertEqual(done["next_safe_actions"], [])
        store.reads.clear()
        code, plan = self.call(parent, connection, "--prepare-migration-locations", "--dry-run")
        self.assertEqual((code, plan["resume_summary"]["full_read_object_count"], store.reads), (0, 0, []))

    def test_batch_boundaries_keep_interrupted_group_and_resume_from_private_result(self):
        from wom_kit import legacy_cleanup_bound_delete as deletion
        from wom_kit import migration_review_control as control

        f = self.fixture
        for index in range(256):
            (f.source / f"duplicate-{index:03d}.txt").write_bytes(self.copy.read_bytes())
        parent, connection, store = self.sign_parent()
        code, prepared = self.prepare(parent, connection)
        self.assertEqual((code, prepared["ready_copy_count"]), (0, 258))
        ready = prepared["ready_selection_sha256"]
        items = control.read(f.root, ready, "batch-selection")["inventory"]["matches"]
        event = self.project / "other-writer.log"
        log = self.project / "private" / "review.jsonl"
        digest = deletion._windows_digest_handle
        attempted = set()
        identities = {(item["state"]["identity"]["device"], item["state"]["identity"]["inode"]) for item in items}

        def interrupt_second_group(handle, approved, *, expected_link_count):
            result = digest(handle, approved, expected_link_count=expected_link_count)
            # Both the stream verifier and the native delete verify the same
            # pending handle. Count distinct physical copies, never hash calls.
            identity = approved.device, approved.inode
            if expected_link_count == 0 and identity in identities and identity not in attempted:
                attempted.add(identity)
                if len(attempted) == 129:
                    event.write_bytes(b"external change")
            return result

        with patch.object(deletion, "_windows_digest_handle", side_effect=interrupt_second_group):
            code, result = self.call(ready, connection, "--approve", "--reviewed-by", "person:test",
                                     "--expected-manifest-sha256", ready, "--progress-log", str(log))
        self.assertEqual((code, len(attempted), result["deleted_count"]), (1, 131, 130))
        self.assertEqual(result["held_reasons"], {"migration_git_review_evidence_changed": 128})
        self.assertEqual({row["git_check_phase"] for row in result["failed_items"]}, {"before_deletion"})
        self.assertEqual({row["git_event_id"] for row in result["failed_items"]}, {"2"})
        self.assertNotIn(event.name, json.dumps(result))
        self.assertEqual([row["current"] for row in map(json.loads, log.read_text(encoding="utf-8").splitlines())
                          if row["stage"] == "migration-local-cleanup"], [0, 128, 256, 258])
        for index, item in enumerate(items):
            if 128 <= index < 256:
                self.assertEqual(activity_cleanup.file_state(item["path"]), item["state"])
            else:
                self.assertFalse(os.path.lexists(item["path"]))
        store.reads.clear()
        code, plan = self.call(parent, connection, "--prepare-migration-locations", "--dry-run",
                               "--previous-ready-selection-sha256", ready)
        summary = plan["resume_summary"]
        self.assertEqual((code, summary["previous_ready_remaining_count"]), (0, 128))
        self.assertEqual(summary["previous_failure_report_sha256"], result["location_report_sha256"])
        code, detail = self.call(parent, connection, "--dry-run", "--migration-location-report",
                                 summary["previous_failure_report_sha256"], "--migration-item-ref",
                                 summary["previous_ready_remaining_refs"][0])
        self.assertEqual((code, detail["deleted_count"]), (0, 0))
        reported = detail["selected_git_event_path"]
        self.assertEqual(reported, str(event.resolve(strict=True)))
        self.assertTrue(os.path.samefile(reported, event))
        self.assertEqual(store.reads, [])
        code, resumed = self.call(parent, connection, "--prepare-migration-locations", "--approve",
                                  "--reviewed-by", "person:test", "--expected-manifest-sha256", plan["plan_sha256"])
        self.assertEqual((code, resumed["ready_copy_count"]), (0, 128))
        retry = resumed["ready_selection_sha256"]
        code, done = self.call(retry, connection, "--approve", "--reviewed-by", "person:test",
                               "--expected-manifest-sha256", retry)
        self.assertEqual((code, done["deleted_count"], done["cleanup_summary"]["completed_copy_count"]), (0, 128, 258))
        self.assertFalse(any(os.path.lexists(item["path"]) for item in items))
        self.assertEqual(event.read_bytes(), b"external change")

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
