"""Physical selection, replay and native Windows disposition for preserved staging."""
import contextlib
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from wom_kit import staged_cleanup as staged


class _Lease(contextlib.nullcontext):
    def __init__(self, *args, **kw):
        super().__init__(self)

    def verify_held(self):
        pass


class PreservedStagingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "archive"
        self.folder = self.root / "staging" / "incoming"
        self.other = self.root.parent / "external"
        self.folder.mkdir(parents=True)
        self.other.mkdir()
        self.proof = Mock()
        self.proof.review.holds = []
        self.proof.review.proofs = {}
        self.proof.check.return_value = (None, "receipt")
        self.proof.unchanged.return_value = True
        self.documents = {}
        rows, entries = [], []
        self.three = []
        for n in range(1, 5):
            body = ("synthetic-%s" % n).encode()
            oid = "sha256:" + hashlib.sha256(body).hexdigest()
            managed = staged._managed(self.root, oid)
            managed.parent.mkdir(parents=True, exist_ok=True)
            name = "local-%d.bin" % n
            group = self.folder / name, managed, self.other / ("external-%d" % n)
            for target in group:
                target.write_bytes(body)
            self.three.append(group)
            rows.append({"path": name, "object_id": oid, "status": "preserved"})
            entries.append({"reason_code": "objet_bytes_manifest_store_and_receipt_verified"})
        self.report = {"files": rows, "entries": entries, "ok": True, "blockers": []}
        self.claim = Mock()
        self.claim.public_summary.return_value = {"approval_id": "one"}

        def save(root, key, name, row, **kwargs):
            self.assertIs(type(row), dict)
            self.assertEqual(self.documents.setdefault((key, name), row), row)

        def read(root, key, name, **kwargs):
            return self.documents.get((key, name))

        patches = [
            patch.object(staged.services, "staged_cleanup_check", return_value=self.report),
            patch.object(staged.services, "read_archive_id", return_value="demo"),
            patch.object(staged, "_evidence", side_effect=lambda *a: contextlib.nullcontext(self.proof)),
            patch.object(staged.control, "save", side_effect=save),
            patch.object(staged.control, "read", side_effect=read),
            patch.object(staged, "TargetLeases", _Lease),
            patch.object(staged, "exact_operation_writer_lock", _Lease),
            patch.object(staged, "_guard", return_value=lambda: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def plan(self):
        return staged.preview(self.root, self.folder, str(self.other))

    def apply(self, plan):
        return staged._execute(self.root, plan, "tester", self.claim, None)

    def test_preserved_alone_does_not_qualify_an_item(self):
        self.three[0][2].write_bytes(b"new content")
        self.three[1][1].write_bytes(b"bad")
        self.proof.check.side_effect = lambda path, *_: (
            ("draft_path_dependency", None) if path == self.three[2][0] else (None, "proof"))
        view = staged._public(self.plan())
        self.assertEqual(view["held_count"], 3)
        self.assertEqual(view["planned_copy_count"], 1)
        self.assertEqual(view["planned_local_bytes_freed"], 11)
        self.assertEqual(view["retained"]["migration_copy_count"], 1)
        self.assertNotIn(str(self.folder), str(view))
        self.assertTrue(all(p.exists() for group in self.three for p in group))

    def test_signed_comparison_is_private_and_changed_scope_cannot_delete_a_copy(self):
        parent = staged.digest("parent")
        self.proof.review.comparison = {
            "parent_selection_sha256": parent, "operations": {"private": {"proof": "before"}},
            "state": "receipts_confirmed", "completed_copy_count": 2}
        plan = staged.preview(self.root, self.folder, str(self.other), reconcile_migration=parent)
        public = staged._public(plan)
        self.assertNotIn("private", str(public))
        self.assertNotIn(parent, str(public))
        self.assertEqual(public["migration_reconciliation"]["completed_copy_count"], 2)
        self.proof.review.comparison = {**self.proof.review.comparison, "operations": {}}
        result = self.apply(plan)
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["held_reasons"], {"staged_cleanup_evidence_changed": 4})
        self.assertTrue(all(p.exists() for group in self.three for p in group))

    def test_manifest_tamper_and_scope_change_cannot_expand_approval(self):
        plan = self.plan()
        sha = staged.digest(plan)
        self.assertEqual(staged._load(self.root, self.folder, sha), plan)
        with self.assertRaises(staged.Error):
            staged._load(self.root, self.other, sha)
        plan["items"].pop()
        with self.assertRaises(staged.Error):
            staged._load(self.root, self.folder, sha)

    def test_interrupted_operation_references_use_sealed_object_documents(self):
        from wom_kit.operation_cancellation import ACTIVE
        log = Mock(operation_ref="op1", run_id="run1", control_digest="digest1")
        token = ACTIVE.set((log, None, None))
        try:
            approval = {"plan": "one", "approval_id": "one"}
            self.assertEqual(staged._operations(self.root, approval), ())
            log.run_id = "run2"
            self.assertEqual(staged._operations(self.root, approval), (("op1", "run1", "digest1"),))
            self.assertFalse(staged.recovered(self.root, ("op1", "run1", "digest1")))
            staged._save(self.root, "one", "approval", approval)
            staged._save(self.root, "one", "result", {"staged_selection_sha256": "one"})
            self.assertTrue(staged.recovered(self.root, ("op1", "run1", "digest1")))
            log.run_id = "run3"
            self.assertEqual(staged._operations(self.root, {**approval, "approval_id": "two"}), ())
        finally:
            ACTIVE.reset(token)

    def test_derived_or_missing_evidence_and_hard_links_stay(self):
        self.report["entries"][0]["reason_code"] = "derived_text_only"
        self.proof.check.return_value = ("missing_receipt", None)
        os.link(self.three[1][0], self.other / "alias")
        view = staged._public(self.plan())
        self.assertEqual(view["held_count"], 4)
        self.assertFalse(view["ok"])
        self.assertFalse(self.documents)
        self.assertTrue(self.three[1][0].exists())

    @unittest.skipUnless(os.name == "nt", "Windows retained handles")
    def test_locked_and_changed_only_are_held_and_restore_uses_same_path(self):
        plan = self.plan()
        sha = staged.digest(plan)
        path = self.three[0][0]
        path.write_bytes(b"replacement")
        later = self.folder / "not-selected"
        later.write_bytes(b"outside")
        with self.three[1][0].open("rb"):
            result = self.apply(plan)
        self.assertEqual(result["deleted_count"], 2, result)
        self.assertEqual(result["local_bytes_freed"], 22)
        self.assertEqual([r["number"] for r in result["failed_items"]], [1, 2])
        self.assertEqual(path.read_bytes(), b"replacement")
        self.assertEqual(later.read_bytes(), b"outside")
        for n, (p, managed, migration) in enumerate(self.three, 1):
            self.assertEqual(p.exists(), n <= 2)
            self.assertEqual(managed.read_bytes(), migration.read_bytes())
        recovery = staged._recovery(self.root, plan, 3)
        staged._restore(self.root, plan, recovery, "tester", self.claim)
        self.assertEqual(self.three[2][0].read_bytes(), self.three[2][1].read_bytes())
        with self.assertRaises(staged.Error):
            staged._recovery(self.root, plan, 3)
        report = staged._review(self.root, plan)
        self.assertEqual(report["receipt_sha256"], result["receipt_sha256"])
        self.assertEqual(report["recorded_deleted_count"], 2)
        self.assertEqual(report["deleted_count"], 0)
        self.assertEqual(report["staged_selection_sha256"], sha)
        with self.assertRaises(staged.Error):
            self.apply(plan)

    @unittest.skipUnless(os.name == "nt", "Windows retained handles")
    def test_interruption_and_resumption_never_repeat_a_completed_copy(self):
        plan = self.plan()
        with patch.object(staged, "checkpoint", side_effect=[None, KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                self.apply(plan)
        self.assertFalse(self.three[0][0].exists())
        self.assertEqual(staged._review(self.root, plan)["recorded_completed_count"], 1)
        self.three[1][1].write_bytes(b"changed")
        self.three[2][2].write_bytes(b"changed")
        result = self.apply(plan)
        self.assertEqual(result["previously_completed_count"], 1)
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(result["held_count"], 2)
        self.assertTrue(self.three[1][0].is_file())
        self.assertTrue(self.three[2][0].is_file())

    @unittest.skipUnless(os.name == "nt", "Windows retained handles")
    def test_rechecked_receipts_and_ambiguous_disappearance(self):
        plan = self.plan()
        self.proof.check.return_value = (None, "different")
        self.three[0][0].unlink()
        result = self.apply(plan)
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["held_count"], 4)
        self.assertEqual(result["held_reasons"]["staged_cleanup_absent_without_done"], 1)
        self.assertEqual(result["held_reasons"]["staged_cleanup_evidence_changed"], 3)
