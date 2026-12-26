"""The paired review must preserve Git protections while its own log grows."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_captured_copy_git as fixtures
from wom_kit import archive_cli
from wom_kit import captured_copy_git as pairs
from wom_kit import migration_batch_change_guard as change
from wom_kit.legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError, _delete_exact_approved_file


@unittest.skipUnless(os.name == "nt", "Windows directory notifications")
class PairedGitProgressTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.CapturedCopyGitTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.case = fixture
        self.root = fixture.fixture.root
        self.project = fixture.marker.parent
        self.item = fixture.covered()
        self.source = fixture.fixture.source
        self.path = Path(self.item["path"])
        self.before = self.path.read_bytes()
        self.signed = fixture.review(self.item)["pair_git_evidence"]
        self.log = self.project / "logs" / "local-review.jsonl"
        args = SimpleNamespace(command="object-storage-offload", progress=False, progress_log=self.log)
        self.progress, self.exact = archive_cli._object_storage_restore_progress_hooks(args)
        self.addCleanup(self.progress.close)

    def report(self):
        self.exact(SimpleNamespace(public_document=lambda: {
            "stage": "item_started", "mode": "apply", "completed_items": 0, "total_items": 2,
        }))

    def test_armed_guard_accepts_own_live_progress_only(self):
        with pairs.operation(self.progress) as review:
            writer = pairs.writer_scope(self.root, self.source, self.signed)
            with pairs.deletion_guard(self.root, self.source, self.item, writer) as check:
                self.report()
                os.fsync(self.progress._exclusive_log_handle.fileno())
                check()
                self.assertFalse(self.case.check(writer, self.item)["held"])
                _delete_exact_approved_file(self.source, self.path, self.item["state"], expected_streams=[],
                                            revalidate_deletion=check)
        self.assertEqual(review.failure, {})
        self.assertFalse(self.path.exists())
        self.assertEqual(json.loads(self.log.read_text("utf8"))["stage"], "exact-operation-item_started")

    def test_unbound_log_during_local_check_never_inherits_previous_callback(self):
        with pairs.operation(self.progress) as before:
            writer = pairs.writer_scope(self.root, self.source, self.signed)
        with pairs.operation(None) as review:
            with pairs.deletion_guard(self.root, self.source, self.item, writer) as check:
                self.report()
                os.fsync(self.progress._exclusive_log_handle.fileno())
                held = self.case.check(writer, self.item)["held"]
                self.assertEqual(held[0]["reason"], "migration_git_review_evidence_changed")
                with self.assertRaises(LegacyCleanupBoundDeleteError):
                    check()
        self.assertEqual(before.failure, {})
        self.assertEqual(review.failure, {"git_check_phase": "change_detection",
                                          "git_change_kind": "project_file", "git_event_action": "modified"})
        self.assertEqual(self.before, self.path.read_bytes())

    def test_real_index_lock_aborts_and_reports_without_a_path(self):
        with pairs.operation(self.progress) as review:
            with pairs.deletion_guard(self.root, self.source, self.item, self.signed) as check:
                self.report()
                os.fsync(self.progress._exclusive_log_handle.fileno())
                (self.root / ".git" / "index.lock").write_bytes(b"busy")
                with self.assertRaises(LegacyCleanupBoundDeleteError) as blocked:
                    check()
        self.assertEqual(blocked.exception.code, "migration_git_review_evidence_changed")
        self.assertEqual(review.failure, {"git_check_phase": "before_deletion",
                                          "git_change_kind": "git_index", "git_event_action": "added"})
        self.assertEqual(blocked.exception.git_diagnostic, review.failure)
        self.assertEqual(self.before, self.path.read_bytes())

    def test_project_log_rename_invalidates_watch(self):
        with pairs.operation(self.progress) as review:
            with pairs.deletion_guard(self.root, self.source, self.item, self.signed) as check:
                self.progress.close()
                self.log.rename(self.log.with_suffix(".previous"))
                self.log.write_bytes(b"other")
                with self.assertRaises(LegacyCleanupBoundDeleteError):
                    check()
        self.assertEqual(review.failure["git_change_kind"], "progress_log_changed")
        self.assertEqual(self.before, self.path.read_bytes())


class PairedDiagnosticTests(unittest.TestCase):
    def test_allowlist_rejects_non_strings_unknown_keys_and_private_values(self):
        good = {"git_check_phase": "baseline_comparison", "git_change_kind": "scope_unavailable"}
        self.assertEqual(change.public_git_diagnostic(good), good)
        for bad in (None, [], {}, {"git_change_kind": "scope_unavailable"},
                    {**good, "git_check_phase": ["watch_start"]},
                    {**good, "private": "notes"}, {**good, "git_event_action": "private"},
                    {**good, "git_change_kind": "git_metadata/project"}):
            self.assertEqual(change.public_git_diagnostic(bad), {})

    def test_baseline_and_arming_failures_are_distinguished_without_details(self):
        root = Path.cwd()
        with pairs.operation(None) as review, patch.object(
                pairs, "_checked_group", side_effect=OSError("sensitive project path")):
            with self.assertRaises(LegacyCleanupBoundDeleteError):
                pairs.writer_scope(root, root, {})
            self.assertEqual(review.failure, {"git_check_phase": "baseline_comparison",
                                              "git_change_kind": "scope_unavailable"})
        with pairs.operation(None) as review, patch.object(
                pairs, "_checked_group", return_value=SimpleNamespace(source=root)), patch.object(
                    change, "BatchGuard", side_effect=OSError("sensitive project path")):
            with self.assertRaises(LegacyCleanupBoundDeleteError):
                with pairs.deletion_guard(root, root, {}, {}):
                    self.fail("unavailable watch allowed deletion")
            self.assertEqual(review.failure, {"git_check_phase": "watch_start",
                                              "git_change_kind": "watch_unavailable"})
