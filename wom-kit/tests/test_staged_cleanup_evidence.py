"""Local-only checks for the staged-copy authority and its change window."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wom_kit import archive_services as services
from wom_kit import staged_cleanup_evidence as evidence
from wom_kit import staged_cleanup as staged, operation_control as operations
from wom_kit import staged_migration_evidence as dependencies

try:
    from . import test_v03317_staged_cleanup_evidence as fixtures
except ImportError:
    import test_v03317_staged_cleanup_evidence as fixtures


class StagedCleanupEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed = tempfile.TemporaryDirectory(prefix="wom-196-capture-")
        cls.addClassCleanup(cls.seed.cleanup)
        cls.fixture = fixtures.StagedCleanupEvidenceV03317Tests()._apply_fixture(
            Path(cls.seed.name), derived_bytes=None, include_plain_item=True, batch_id="letter196",
        )

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="wom-196-evidence-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "archive"
        shutil.copytree(self.fixture["archive_root"], self.root)
        self.folder = self.root / self.fixture["staged_relative"]
        self.first, self.second = (self.root / p for p in self.fixture["staged_paths"])
        self.manifest = self.root / "objects/manifests/files.jsonl"
        self.receipt = self.root / self.fixture["applied"]["summary"]["capture_receipt_path"]
        self.oid = self.object_id(self.first)
        self.managed = self.root / "objects/sha256" / self.oid[7:9] / self.oid[7:]

    @staticmethod
    def object_id(path):
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()

    def query(self, index, path=None):
        path = path or self.first
        return index.check(path, self.object_id(path), path.stat().st_size)

    def check(self, path=None):
        with evidence.build(self.root, self.folder) as index:
            return self.query(index, path)

    def note(self, name, content):
        note = self.root / name / "sample196.md"
        note.parent.mkdir(exist_ok=True, parents=True)
        note.write_text("---\nstatus: " + ("draft" if name == "inbox" else "canonical")
                        + "\n---\n" + content + "\n", encoding="utf8")
        return note

    def test_exact_row_and_receipt_once_per_batch(self):
        with (patch.object(services, "_staged_cleanup_strict_object_manifest",
                           wraps=services._staged_cleanup_strict_object_manifest) as manifest,
              patch.object(services, "_staged_cleanup_outer_receipt_links",
                           wraps=services._staged_cleanup_outer_receipt_links) as receipts,
              evidence.build(self.root, self.folder) as index):
            first = self.query(index)
            self.assertIsNone(first[0], first)
            self.assertRegex(first[1], r"^sha256:[a-f0-9]{64}$")
            self.assertIsNone(self.query(index, self.second)[0])
            self.assertTrue(index.unchanged())
            self.assertEqual((manifest.call_count, receipts.call_count), (1, 1))
        self.assertEqual(first, self.check())
        twin = self.folder / "same-bytes-different-path.pdf"
        twin.write_bytes(self.first.read_bytes())
        self.assertEqual(self.check(twin), ("staged_capture_path_mismatch", None))

    def test_bounded_unfinished_registration_protects_only_overlapping_objects(self):
        with evidence.build(self.root, self.folder) as index:
            index.review.protected_objects.add(self.oid)
            self.assertEqual(self.query(index), ("staged_migration_dependency", None))
            self.assertIsNone(self.query(index, self.second)[0])
            self.assertTrue(index.unchanged())
        self.assertTrue(self.first.is_file() and self.second.is_file())

    def test_duplicate_manifest_and_wrong_source_cannot_authorize(self):
        rows = self.manifest.read_text(encoding="utf8").splitlines()
        matched = next(line for line in rows if self.oid in line)
        self.manifest.write_text("\n".join(rows + [matched]) + "\n", encoding="utf8")
        self.assertEqual(self.check()[0], "staged_manifest_missing_or_ambiguous")
        self.assertIsNone(self.check(self.second)[0])
        row = json.loads(matched)
        row["provenance"]["source"] = "prehashed_external_objet_ledger"
        rows[rows.index(matched)] = json.dumps(row)
        self.manifest.write_text("\n".join(rows) + "\n", encoding="utf8")
        self.assertEqual(self.check()[0], "staged_capture_path_mismatch")

    def test_other_source_capture_is_not_a_receipt_for_this_path(self):
        document = json.loads(self.receipt.read_text(encoding="utf8"))
        item = next(item for item in document["items"] if item["object_id"] == self.oid)
        item["source_staged_path"] = "staging/other.pdf"
        self.receipt.write_text(json.dumps(document), encoding="utf8")
        self.assertEqual(self.check()[0], "staged_capture_receipt_missing_or_ambiguous")
        self.assertIsNone(self.check(self.second)[0])

    def test_changes_after_indexing_are_sticky_and_scoped(self):
        with evidence.build(self.root, self.folder) as index:
            self.assertIsNone(self.query(index)[0])
            (self.folder / "unselected").write_text("new")
            self.assertTrue(index.unchanged())
            self.receipt.write_bytes(self.receipt.read_bytes() + b" ")
            self.assertFalse(index.unchanged())
            self.assertFalse(index.unchanged())

    def test_durable_references_allowed_local_draft_and_note_links_protected(self):
        self.note("zettels", f"[{self.first.name}](objet:{self.oid})")
        self.note("inbox", f"objet:{self.oid}")
        self.assertIsNone(self.check()[0])
        with evidence.build(self.root, self.folder) as index:
            self.note("inbox", f"[local](../staging%2fincoming%2f{self.first.name})")
            self.assertFalse(index.unchanged())
        self.assertEqual(self.check()[0], "staged_draft_path_dependency")
        self.assertIsNone(self.check(self.second)[0])
        self.note("zettels", "[group](../staging/incoming/)")
        self.assertEqual(self.check(self.second)[0], "local_path_dependency")

    def test_directory_notification_rechecks_notes_without_dropping_file_events(self):
        note = self.note("inbox", f"[local](../staging/incoming/{self.first.name})")
        def observe(index, action, path):
            watcher = unittest.mock.Mock()
            watcher.changes.return_value = [(action, path)]
            with patch.object(index, "_watch", watcher):
                return index.unchanged()

        with evidence.build(self.root, self.folder) as index:
            self.assertTrue(observe(index, 3, note.parent))
            self.assertEqual(self.query(index)[0], "staged_draft_path_dependency")
            self.assertIsNone(self.query(index, self.second)[0])
            self.assertFalse(observe(index, 3, note))
            self.assertFalse(observe(index, 3, note.parent))
        with evidence.build(self.root, self.folder) as index:
            self.assertFalse(observe(index, 4, note.parent))
        with evidence.build(self.root, self.folder) as index:
            self.note("inbox", f"[local](../staging/incoming/{self.second.name})")
            self.assertFalse(observe(index, 3, note.parent))
        with evidence.build(self.root, self.folder) as index:
            (note.parent / "new.md").write_text("new", encoding="utf8")
            self.assertFalse(observe(index, 3, note.parent))

    def test_wiki_alias_on_directory_protects_the_whole_subtree(self):
        for link in ("[[staging/incoming|자료]]", "[[../staging/incoming/|자료]]"):
            with self.subTest(link=link):
                self.note("zettels", link)
                with evidence.build(self.root, self.folder) as index:
                    self.assertEqual(self.query(index)[0], "local_path_dependency")
                    self.assertEqual(self.query(index, self.second)[0], "local_path_dependency")

    def test_missing_intake_plan_or_managed_copy_never_succeeds(self):
        self.managed.unlink()
        self.assertTrue(self.check()[0])
        plan = self.root / "receipts/sources/letter130.source-intake-plan.json"
        plan.write_text("{}", encoding="utf8")
        self.assertEqual(self.check(self.second)[0], "staged_source_receipt_invalid")

    def test_pending_writer_and_damaged_journal_fail_closed(self):
        with (patch.object(evidence.operations, "_bounded_operation_journal_paths", return_value=[self.root / "pending"]),
              patch.object(evidence.operations, "_read_journal", return_value=[{"terminal": False, "operation_kind": "objet_capture_batch"}])):
            self.assertEqual(self.check()[0], "staged_unfinished_operation")
        journal = self.root / evidence.operations.ARCHIVE_JOURNAL_RELATIVE / ("a" * 64 + ".jsonl")
        journal.parent.mkdir(exist_ok=True, parents=True)
        journal.write_text("broken\n")
        self.assertEqual(self.check()[0], "staged_operation_evidence_unavailable")

    def test_resume_exempts_only_previous_run_of_same_approved_operation(self):
        earlier = ("old-ref", "old-run", "old-control")
        record = dict(operation_kind="activity_cleanup", terminal=False,
                      operation_ref=earlier[0], run_id=earlier[1], control_digest=earlier[2])
        with (patch.object(evidence.operations, "_bounded_operation_journal_paths", return_value=[self.root / "pending"]),
              patch.object(evidence.operations, "_read_journal", return_value=[record]),
              patch("wom_kit.staged_cleanup.recovered", return_value=False) as recovered):
            for previous in ((), (("new-ref", *earlier[1:]),), ((earlier[0], "new-run", earlier[2]),),
                             ((*earlier[:2], "new-control"),)):
                with self.subTest(previous=previous), evidence.build(self.root, self.folder, resumed_operations=previous) as index:
                    self.assertEqual(self.query(index)[0], "staged_unfinished_operation")
            with evidence.build(self.root, self.folder, resumed_operations=(earlier,)) as index:
                self.assertIsNone(self.query(index)[0])
            recovered.reset_mock()
            recovered.return_value = True
            self.assertIsNone(self.check()[0])
            recovered.assert_called_once_with(self.root, earlier)
            recovered.reset_mock()
            record["operation_kind"] = "object_storage_offload"
            with evidence.build(self.root, self.folder, resumed_operations=(earlier,)) as index:
                self.assertEqual(self.query(index)[0], "staged_unfinished_operation")
            recovered.assert_not_called()

    def test_source_root_mount_and_unreadable_dependency_are_conservative(self):
        profile = self.root / services.SOURCE_ROOTS_LOCAL_PROFILE
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({"sources": {"origin": {"path": str(self.folder)}}}), encoding="utf8")
        self.assertEqual(self.check()[0], "local_path_dependency")
        profile.write_text("sources: [", encoding="utf8")
        self.assertEqual(self.check()[0], "staged_links_unavailable")

    def test_additional_local_locations_or_conflicting_path_claims_are_ambiguous(self):
        rows = [json.loads(line) for line in self.manifest.read_text(encoding="utf8").splitlines() if line]
        first = next(row for row in rows if row["object_id"] == self.oid)
        second = next(row for row in rows if row["object_id"] == self.object_id(self.second))
        first["locations"].append({"path": "legacy", "provider": "local", "availability": "available"})
        self.manifest.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
        self.assertEqual(self.check()[0], "staged_managed_copy_unavailable")
        first["locations"].pop()
        first["provenance"]["source_staged_path"] = second["provenance"]["source_staged_path"]
        self.manifest.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
        self.assertEqual(self.check(self.second)[0], "staged_capture_path_mismatch")

    def offload_result(self, suffix="1", *, stale=True):
        relative = ".wom-scratch/diagnostics/offload-" + suffix + ".json"
        clock = "2024-01-03T12:10:45Z" if stale else operations._utc_now()
        with patch.object(operations, "_utc_now", return_value=clock):
            journal = operations.OperationRunJournal.prepare(
                self.root, command="object-storage-offload", output_relative=relative, run_id=suffix * 32)
            journal.close()
            journal._append("heartbeat", terminal=False)
        output = self.root / relative
        data = {
            "schema": "wom-kit/migration-offload-verified/v1",
            "state": "remote_review_complete", "ok": True, "deletion_performed": False,
            "cli_execution": {"command": journal.command, "status": "completed", "run_id": journal.run_id,
                              "exit_code": 0, "result_available": True},
            "cli_output_artifact": {"command": journal.command, "path": relative, "operation": journal.metadata()},
            "operation": journal.metadata(), "operation_ref": journal.operation_ref,
        }
        output.write_text(json.dumps(data), encoding="utf8")
        return journal, output, data

    def test_bound_complete_output_removes_only_global_hold(self):
        journal, path, _ = self.offload_result()
        for query in (operations.inspect_operation, operations.recovery_plan):
            reply = query(self.root, journal.operation_ref)
            self.assertEqual(reply["terminal_source"], "complete_output_reconciliation")
            self.assertTrue(reply["result"]["binding_verified"])
            self.assertFalse(reply["result"]["domain_truth_verified"])
            self.assertNotIn(str(path), str(reply))
        before = journal.journal_path.read_bytes()
        with (patch.object(dependencies, "protected_paths", return_value={self.second}),
              evidence.build(self.root, self.folder) as index):
            self.assertEqual(index.review.holds, [])
            self.assertEqual(set(index.review.proofs), {journal.operation_ref})
            self.assertIsNone(self.query(index)[0])
            self.assertEqual(self.query(index, self.second)[0], "staged_migration_dependency")
            self.assertTrue(index.unchanged())
            tmp = path.with_suffix(".new")
            tmp.write_bytes(path.read_bytes())
            tmp.replace(path)
            self.assertFalse(index.unchanged())
        self.assertEqual(before, journal.journal_path.read_bytes())

    def test_running_and_missing_results_stop_before_hash_and_keep_refs_private(self):
        live, _, _ = self.offload_result(stale=False)
        other, out, _ = self.offload_result("2")
        out.unlink()
        with (patch.object(services, "staged_cleanup_check") as check,
              patch.object(staged, "_external_copies") as copies,
              patch.object(staged, "_snapshot") as snapshot,
              patch.object(staged.control, "save") as save):
            plan = staged.preview(self.root, self.folder, self.root.parent / "copies")
            public = staged._public(plan)
            for fn in (check, copies, snapshot, save):
                fn.assert_not_called()
        self.assertEqual(public["blocking_operation_count"], 2)
        self.assertIsNone(public["plan_sha256"])
        self.assertFalse(public["candidate_scan_performed"])
        self.assertEqual(public["planned_copy_count"], 0)
        self.assertEqual({row["operation_ref"] for row in plan["blocking_operations"]},
                         {live.operation_ref, other.operation_ref})
        for row in plan["blocking_operations"]:
            self.assertNotIn(row["operation_ref"], str(public))
            self.assertIn(row["operation_ref"], row["status_command"])
            self.assertIn("--action recovery-plan", row["recovery_plan_command"])
        self.assertNotIn(str(self.root), str(public))

    def test_invalid_binding_failure_recovery_and_incomplete_domain_cannot_release_staging(self):
        journal, output, data = self.offload_result()
        for key, value in (
                ("cli_execution", {"run_id": "e" * 32}), ("cli_execution", {"result_available": False}),
                ("cli_execution", {"error": "interrupted"}), ("cli_output_artifact", {"path": "another.json"}),
                ("operation", {"control_digest": "sha256:" + "f" * 64}), ("", {"operation_ref": "another"}),
                ("", {"outcome_requires_reconciliation": True}), ("", {"recovery_required": True}),
                ("", {"exact_human_approval_reconciliation": {"required": True}}),
                ("", {"effects_state": "unknown"}), ("", {"deleted_count": 1}),
                ("", {"ok": False, "cli_execution": {**data["cli_execution"], "exit_code": 1}})):
            with self.subTest(key=key, fields=tuple(value)):
                body = {**data, key: {**data[key], **value}} if key else {**data, **value}
                output.write_text(json.dumps(body), encoding="utf8")
                with patch.object(dependencies, "protected_paths", return_value=set()) as verify:
                    self.assertEqual(self.check()[0], "staged_unfinished_operation")
                    verify.assert_not_called()
        for raw in ("{", '{"ok":false,' + json.dumps(data)[1:], json.dumps(data)):
            output.write_text(raw, encoding="utf8")
            self.assertEqual(self.check()[0], "staged_unfinished_operation")
        output.write_text(json.dumps(data), encoding="utf8")
        with patch.object(dependencies, "protected_paths", return_value=set()):
            journal.complete(exit_code=1, result_available=False, result_ok=None)
            self.assertEqual(self.check()[0], "staged_unfinished_operation")

    def test_normal_completion_still_checks_capture_and_real_approval(self):
        journal, output, _ = self.offload_result()
        self.assertTrue(journal.complete(exit_code=0, result_available=True, result_ok=True, result_path=output))
        self.assertIsNone(self.check()[0])
        self.managed.unlink()
        self.assertIsNotNone(self.check()[0])

    def test_terminal_partial_and_failed_offloads_keep_original_dependencies(self):
        for suffix, state, ok in (("2", "migration_locations_partially_ready", True),
                                  ("3", "migration_locations_held", False)):
            journal, path, data = self.offload_result(suffix)
            data.update(state=state, ok=ok, parent_selection_sha256="sha256:" + suffix * 64)
            data["cli_execution"]["exit_code"] = int(not ok)
            path.write_text(json.dumps(data), encoding="utf8")
            self.assertTrue(journal.complete(exit_code=int(not ok), result_available=True,
                                             result_ok=ok, result_path=path))

        def protect(root, load, digest, kind, paths):
            self.assertEqual(kind, "batch-selection")
            paths.add(self.second if digest.endswith("2") else self.first)
        with patch.object(dependencies, "_selection", side_effect=protect):
            with evidence.build(self.root, self.folder) as index:
                self.assertFalse(index.review.holds)
                for candidate in (self.first, self.second):
                    self.assertEqual(self.query(index, candidate)[0], "staged_migration_dependency")
            path.write_bytes(b"{}")
            self.assertEqual(self.check()[0], "staged_unfinished_operation")

    def test_cancel_sidecars_with_or_without_journal_are_one_early_hold(self):
        journal, _, _ = self.offload_result()
        for kind in (".cancel.json", ".cancel-ack.json"):
            journal.journal_path.with_suffix(kind).write_text("{}", encoding="utf8")
        with patch.object(services, "staged_cleanup_check") as check:
            for orphan in (False, True):
                if orphan:
                    journal.journal_path.unlink()
                plan = staged.preview(self.root, self.folder, None)
                row, = plan["blocking_operations"]
                self.assertEqual(row["operation_ref"], journal.operation_ref)
                self.assertEqual(row["reason_code"], "operation_cancel_record")
                check.assert_not_called()

    def test_pending_capture_protects_internal_path_and_target_but_not_siblings(self):
        activity = evidence.activity
        identity = "pending"
        target = self.root / activity.ROOT / identity / "intent.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"{}")
        with patch.object(services, "staged_cleanup_check") as check:
            plan = staged.preview(self.root, self.folder, None)
            row, = plan["blocking_operations"]
            self.assertEqual(row["reason_code"], "unverified_local_intent")
            check.assert_not_called()
        intent = {"activity_id": identity, "items": [{"path": str(self.second)}]}
        with (patch.object(activity.Journal, "read", side_effect=lambda key: intent if key == "intent" else None),
              evidence.build(self.root, self.folder) as index):
            self.assertFalse(index.review.holds)
            self.assertEqual(index._dependencies.reason(Path("staging/incoming/activity-pending/1.txt")),
                             "staged_unfinished_operation")
            self.assertIsNone(self.query(index)[0])
            self.assertEqual(self.query(index, self.second)[0], "staged_unfinished_operation")

    def test_swapped_artifact_after_preview_prevents_any_delete(self):
        _, path, _ = self.offload_result()
        claim = unittest.mock.Mock()
        claim.public_summary.return_value = {"approval_id": "test"}
        with (patch.object(dependencies, "protected_paths", return_value=set()),
              patch.object(staged.control, "save"), patch.object(staged, "_save"),
              patch.object(staged, "_read", return_value=None), patch.object(staged, "_operations", return_value=()),
              patch.object(staged, "_guard", return_value=lambda: None), patch.object(staged, "_remove") as remove):
            preview = staged.preview(self.root, self.folder, None)
            self.assertGreater(len(preview["items"]), 0)
            tmp = path.with_suffix(".new")
            tmp.write_bytes(path.read_bytes())
            tmp.replace(path)
            result = staged._execute(self.root, preview, "tester", claim, None)
            self.assertEqual(result["deleted_count"], 0)
            self.assertFalse(result["ok"])
            remove.assert_not_called()
            self.assertTrue(self.first.exists())
