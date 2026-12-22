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
