"""Synthetic staged copies and native NTFS streams. No external storage requests."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wom_kit import archive_cli, cleanup_stream_guard as guard, operation_control, staged_cleanup as staged
import test_preserved_staged_cleanup as staging
import test_v03317_staged_cleanup_evidence as evidence


def _mark(path, name="Zone.Identifier"):
    stream = Path(str(path) + ":" + name)
    stream.write_bytes(b"[ZoneTransfer]\r\nZoneId=3\r\nPrivateSyntheticMarker")
    return stream


@unittest.skipUnless(os.name == "nt", "Native Windows ADS")
class StreamPreflightTests(unittest.TestCase):
    def setUp(self):
        self.fixture = staging.PreservedStagingTests("setUp")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_preview_holds_target_streams_even_if_identical_streams_exist_elsewhere(self):
        f = self.fixture
        first, second, third, _ = f.three
        zone = _mark(first[0])
        other = _mark(first[2])
        custom = _mark(second[0], "PrivateSyntheticStream")
        retained = _mark(third[2])
        with first[0].open("rb"):
            plan = f.plan()
        result = staged._public(plan)
        self.assertEqual(result["held_reasons"], {guard.ZONE: 1, guard.NAMED: 1})
        self.assertEqual(result["planned_copy_count"], 2)
        self.assertEqual(result["planned_local_bytes_freed"], 22)
        self.assertEqual(result["remote_requests"], 0)
        self.assertNotIn("PrivateSynthetic", str(result))
        self.assertNotIn(str(first[0]), str(result))
        self.assertNotIn("잠금", str(result["failed_items"]))
        applied = f.apply(plan)
        self.assertEqual(applied["held_reasons"], result["held_reasons"])
        self.assertEqual(applied["deleted_count"], 2)
        self.assertEqual(sum(name == "staged-intent" for _, name in f.documents), 2)
        self.assertEqual(zone.read_bytes(), other.read_bytes())
        self.assertEqual(custom.read_bytes(), retained.read_bytes())

    def test_exclusive_body_lock_does_not_hide_zone_metadata(self):
        path = self.fixture.three[0][0]
        zone = _mark(path)
        api = staged.bound._windows_api()
        handle = api.create_file(
            staged.bound._windows_extended_path(path), api.GENERIC_READ, 0,
            None, api.OPEN_EXISTING, api.FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        self.assertNotIn(handle, (None, api.invalid_handle))
        try:
            with self.assertRaises(PermissionError):
                path.read_bytes()
            self.assertEqual(guard.stream_hold_reason(path), guard.ZONE)
            self.assertEqual(staged._public(self.fixture.plan())["held_reasons"], {guard.ZONE: 1})
        finally:
            staged.bound._windows_close(handle)
        self.assertIn(b"PrivateSynthetic", zone.read_bytes())

    def test_late_stream_or_unavailable_inventory_stops_before_intent(self):
        f = self.fixture
        plan = f.plan()
        first = f.three[0][0]
        zone = _mark(first)
        with patch.object(guard.bound, "_windows_stream_names", side_effect=OSError("PrivateSynthetic")):
            report = staged._public(f.plan())
            self.assertEqual(report["held_reasons"], {guard.UNKNOWN: 4})
            self.assertNotIn("PrivateSynthetic", str(report))
        with first.open("rb"):
            applied = f.apply(plan)
        self.assertEqual(applied["held_reasons"], {guard.ZONE: 1})
        self.assertEqual(sum(name == "staged-intent" for _, name in f.documents), 3)
        self.assertIn(b"PrivateSynthetic", zone.read_bytes())
        self.assertEqual(staged._review(f.root, plan)["recorded_deleted_count"], 3)

    def test_restore_needs_managed_body_before_staged_replay(self):
        f = self.fixture
        plan = f.plan()
        self.assertEqual(f.apply(plan)["deleted_count"], 4)
        path, managed, migration = f.three[0]
        managed.rename(managed.with_suffix(".unavailable"))
        args = SimpleNamespace(
            archive_root=f.root, preserved_staged="staging/incoming", restore_item=1, dry_run=True,
            retained_migration_folder=None, expected_plan_sha256=None, private_plan_output=None,
            staged_selection_sha256=staged.digest(plan), deferred=None, status=False,
            reconcile=False, rebind_access_key_id_ref=None, rebind_secret_access_key_ref=None,
            destination=None,
        )
        approve = Mock()
        with patch.object(staged, "_scope", return_value=(f.root, f.folder)):
            result = staged.run(args, None, approve)
        approve.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason_codes"], ["staged_cleanup_managed_restore_required"])
        self.assertIn("object-storage-restore --dry-run", result["next_safe_actions"][0])
        self.assertNotIn(str(managed), str(result))
        self.assertFalse(path.exists())
        managed.write_bytes(migration.read_bytes())
        request = staged._recovery(f.root, plan, 1)
        restored = staged._restore(f.root, plan, request, "tester", f.claim)
        self.assertTrue(restored["ok"])
        self.assertEqual(path.read_bytes(), migration.read_bytes())


class StreamReportsTests(unittest.TestCase):
    def test_standalone_inspection_and_operation_status_include_hold(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = evidence.StagedCleanupEvidenceV03317Tests()._apply_fixture(
                Path(temp).resolve(), derived_bytes=None, include_plain_item=True,
                batch_id="staged-stream-inventory",
            )
            root = fixture["archive_root"]
            if os.name == "nt":
                _mark(root / fixture["staged_paths"][0])
            events = []
            report = staged.services.staged_cleanup_check(
                root, fixture["staged_relative"], progress_callback=lambda *event: events.append(event),
            )
            self.assertTrue(report["ok"], report)
            self.assertIn(("verify", "rechecking_staged_tree", None, None), events)
            self.assertTrue(any(e[1] == "rechecking_staged_evidence" and e[2] == e[3] for e in events))
            self.assertEqual(events[-1], ("verify", "done", None, None))
            if os.name == "nt":
                self.assertFalse(report["safe_to_cleanup"])
                self.assertEqual(report["summary"]["deferred"], 1)
                self.assertEqual(report["summary"]["preserved"], 1)
                projected = operation_control._safe_staged_cleanup_domain_projection(report)
                self.assertEqual(projected["reason_codes"], [guard.ZONE])
                self.assertNotIn("PrivateSynthetic", str(projected))
                self.assertNotIn("PrivateSynthetic", str(events))
            else:
                self.assertTrue(report["safe_to_cleanup"])
                self.assertIsNone(guard.stream_hold_reason(root / fixture["staged_paths"][0]))

    def test_recheck_resets_previous_count_and_announces_progress_without_false_zero(self):
        reporter = archive_cli.CommandProgressReporter(
            False, label="activity-cleanup", stage_order=("staged-operations", "verify", "staged-evidence"),
        )
        reporter._stderr_callback = archive_cli._make_stage_progress_callback(
            True, label="activity-cleanup", detail="compact",
        )
        self.addCleanup(reporter.close)
        output = io.StringIO()
        with redirect_stderr(output):
            reporter.progress("verify", "checking staged entry", 1148, 1148)
            reporter.progress("verify", "rechecking_staged_tree", None, None)
            with patch.object(reporter._stop, "wait", side_effect=[False, True]):
                reporter._heartbeat_loop()
            reporter.progress("verify", "rechecking_staged_evidence", 0, 2250)
            reporter.progress("verify", "rechecking_staged_evidence", 1, 2250)
        text = output.getvalue()
        self.assertIn("phase=rechecking_staged_tree", text)
        self.assertIn("phase=rechecking_staged_evidence", text)
        self.assertIn("1/2250", text)
        self.assertNotIn("1148/1148 heartbeat", text)
        self.assertNotIn("eta=0.0s", text)

    def test_last_handle_stream_rejection_is_not_reported_as_a_lock(self):
        for original, public in (
            ("legacy_cleanup_bound_alternate_data_stream", guard.NAMED),
            ("legacy_cleanup_bound_win32_stream_inventory_uncertain", guard.UNKNOWN),
            ("legacy_cleanup_bound_win32_open_uncertain", "staged_cleanup_locked_or_changed"),
        ):
            self.assertEqual(staged._observed_hold(guard.bound.LegacyCleanupBoundDeleteError(original)), public)
