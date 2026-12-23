"""Private, phase-aware Git diagnostics and migration progress regressions."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wom_kit import archive_cli, migration_batch_change_guard as change, operation_cancellation
from wom_kit import migration_location_preparation as prep, migration_progress as stages
from wom_kit import activity_cleanup as activity


class MigrationDiagnostics(unittest.TestCase):
    def test_public_diagnostics_never_echo_untrusted_exceptions(self):
        for phase in ("baseline_comparison", "watch_start", "change_detection", "before_deletion"):
            detail, private = change.diagnostic(phase, OSError("private file name"))
            self.assertEqual(detail["git_check_phase"], phase)
            self.assertNotIn("private", str(detail))
            self.assertIsNone(private)
        detail, _ = change.diagnostic("watch_start", ValueError("migration_git_review_change_monitor_limit"))
        self.assertEqual(detail["git_change_kind"], "watch_limit")

    def test_estimates_report_count_and_size_uncertainty_without_projecting_outliers(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "progress.jsonl"
            with patch.object(archive_cli.time, "monotonic", side_effect=[0, 0, 100, 110]):
                callback = archive_cli._make_stage_progress_callback(False, label="test", progress_log_path=log)
                try:
                    callback("migration_location_registration", stages.ByteProgress("start", 0, 10000), 0, 100)
                    callback("migration_location_registration", stages.ByteProgress("check", 9980, 10000), 80, 100)
                    callback("migration_location_registration", stages.ByteProgress("done", 10000, 10000), 100, 100)
                finally:
                    callback.close()
            start, check, done = map(json.loads, log.read_text(encoding="utf-8").splitlines())
            self.assertEqual((check["checked_bytes"], check["total_bytes"]), (9980, 10000))
            self.assertEqual([row["eta"] for row in (start, check, done)],
                             ["warming_up", "variable_item_sizes", "0.0s"])
            self.assertEqual(stages.ByteProgress("check", 50, 100).eta(50, 100, 90), "90.0s")

    def test_cancelled_report_search_is_not_treated_as_missing_evidence(self):
        with patch.object(prep.control, "location_report_refs", side_effect=operation_cancellation.OperationCancelled):
            with self.assertRaises(operation_cancellation.OperationCancelled):
                prep._prior_failures(None, "parent", "child", {"matching"}, None)

    def test_no_attribution_from_wrong_ambiguous_or_altered_private_reports(self):
        valid = {"schema": prep.CLEANUP_SCHEMA, "parent_selection_sha256": "parent", "selection_sha256": "child",
                 "failed_items": [{"item_ref": "matching", "reason_code": "old_reason"}]}
        reports = [valid, {**valid, "other": 1}, {**valid, "selection_sha256": "other"},
                   {**valid, "parent_selection_sha256": "other"}, {**valid, "failed_items": []}]
        store = {activity.digest(doc): doc for doc in reports}
        refs = list(store)
        store["tampered"] = valid
        for choices in ([refs[0], refs[1]], [*refs[2:], "tampered"], []):
            with patch.object(prep.control, "location_report_refs", return_value=choices), patch.object(
                    prep.control, "read", side_effect=lambda root, ref, name: store[ref]):
                self.assertIsNone(prep._prior_failures(None, "parent", "child", {"matching"}, None))


@unittest.skipUnless(os.name == "nt", "Windows directory change notifications")
class MigrationWatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = self.project = Path(temporary.name).resolve()
        self.journal = project / "journal.jsonl"
        self.journal.write_bytes(b"initial")
        (project / ".git").mkdir()
        aliases = SimpleNamespace(directory_stamps={}, bindings={}, project_stamps={})
        self.group = SimpleNamespace(project=project, admins=set(), aliases=aliases, worktrees=set(),
                                     source=project / "copies")
        active = SimpleNamespace(operation_kind="object_storage_offload", journal_path=self.journal)
        token = operation_cancellation.ACTIVE.set((active, None))
        self.addCleanup(operation_cancellation.ACTIVE.reset, token)
        existing = project / "progress.jsonl"
        existing.write_bytes(b"previous")
        self.callback = archive_cli._make_stage_progress_callback(False, label="test", progress_log_path=existing)
        self.log = self.callback.log_path
        self.assertEqual(self.log.name, "progress.jsonl.1")
        self.assertEqual(existing.read_bytes(), b"previous")
        self.addCleanup(self.callback.close)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(change, "_config_paths", return_value=set()))
        self.guard = stack.enter_context(change.BatchGuard(self.group, progress=self.callback))
        self.guard.seal(self.group)

    def test_journal_and_exclusive_progress_append_allowed_but_foreign_log_retains_batch(self):
        for i in range(3):
            self.callback("migration-local-cleanup", "check", i, 4)
            with self.journal.open("ab") as handle:
                handle.write(b"heartbeat")
            self.guard.check()
        foreign = self.project / "other-progress.jsonl"
        foreign.write_bytes(b"unbound")
        with self.assertRaises(ValueError):
            self.guard.check()
        self.assertEqual(self.guard.failure[0]["git_change_kind"], "project_file")
        self.assertEqual(self.guard.failure[1], foreign)
        with self.assertRaises(ValueError):
            self.guard.check(self.project / "candidate")

    def test_replaced_progress_log_is_not_exempt(self):
        self.callback.close()
        self.log.rename(self.project / "old.jsonl")
        self.log.write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            self.guard.check()
        self.assertEqual(self.guard.failure[0]["git_change_kind"], "progress_log_changed")

    def test_real_index_change_reaches_private_review(self):
        path = self.project / ".git" / "index"
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.guard.check(self.project / "candidate")
        self.assertEqual(self.guard.failure[0]["git_check_phase"], "before_deletion")
        self.assertEqual(self.guard.failure[0]["git_change_kind"], "git_index")
        self.assertEqual(self.guard.failure[1], path)
