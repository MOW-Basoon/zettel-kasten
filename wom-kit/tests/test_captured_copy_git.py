"""Synthetic Git scope and handle-bound deletion checks for capture pairs."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_migration_offload as fixtures
from wom_kit import activity_cleanup as activity
from wom_kit import captured_copy_git as pairs
from wom_kit import migration_offload as migration
from wom_kit.legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError, _delete_exact_approved_file


class CapturedCopyGitTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.MigrationOffloadTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        _, self.marker, self.copy, _ = f.owner_review_fixture(with_outer_repository=False)
        # Match the canonical paths used by the command, including Windows 8.3 temp roots.
        f.root, f.source = f.root.resolve(), f.source.resolve()
        self.marker, self.copy = self.marker.resolve(), self.copy.resolve()
        f.git(f.root, "init", "-q")
        f.git(f.root, "add", "--", ".gitignore", "archive.yml")
        f.git(f.root, "commit", "-qm", "Synthetic archive")

    @staticmethod
    def item(path):
        state = activity.file_state(path)
        return {"path": str(path), "object_id": "sha256:" + state["sha256"], "state": state,
                "size": state["size"], "remote_key": "originals/" + path.stem,
                "reason": "protected_provenance", "formal_capture": True, "remote_check_only": True}

    def review(self, *items, related=()):
        f = self.fixture
        inventory = migration.protect_local_references(f.root, {
            "folder": str(f.source), "matches": [], "held": list(items),
        })
        pairs.classify(f.root, f.source, inventory, related)
        self.assertEqual(inventory["matches"], [])
        self.assertEqual(inventory["held"], list(items))
        return inventory

    def check(self, signed, *items):
        f = self.fixture
        checked = migration.protect_local_references(f.root, {
            "folder": str(f.source), "matches": list(items), "held": [],
        })
        pairs.reconsider(f.root, f.source, signed, checked)
        return checked

    def covered(self):
        f = self.fixture
        f.source = f.source.rename(f.root / "imported")
        return self.item(f.source / self.copy.name)

    def test_disjoint_archive_needs_installed_pin_and_exact_worktree_scope(self):
        f = self.fixture
        item = self.item(self.copy)
        initial = self.review(item)
        self.assertNotIn("pair_git_evidence", initial)
        gaps = initial["pair_git_review"]["scope"]["gaps"]
        self.assertIn("installed_pin_or_covering_worktree_required", [gap["reason"] for gap in gaps])
        f.pinned_project(self.marker.parent, version="0.4.73", mirror_pin=False)
        missing = self.marker.parent / "unavailable"
        self.assertNotIn("pair_git_evidence", self.review(item, related=[missing]))
        inventory = self.review(item, related=[f.root])
        signed = inventory["pair_git_evidence"]
        self.assertEqual(signed["related_worktrees"], [str(f.root)])
        self.assertEqual(signed["project"], str(self.marker.parent))
        self.assertEqual(inventory["pair_git_review"]["eligible_count"], 1)
        self.assertFalse(self.check(signed, {**item, "remote_state": "verified_match"})["held"])
        self.assertEqual(list(self.marker.iterdir()), [])

    def test_nonempty_headless_marker_remains_held_even_under_normal_archive(self):
        item = self.covered()
        (self.marker / "index").write_bytes(b"unresolved history")
        inventory = self.review(item)
        self.assertNotIn("pair_git_evidence", inventory)
        self.assertEqual(inventory["pair_git_review"]["eligible_count"], 0)
        self.assertTrue(inventory["pair_git_review"]["scope"]["gaps"])
        checked = self.check(None, item)
        self.assertEqual(checked["held"][0]["reason"], "migration_git_inventory_unavailable")

    def test_only_reviewed_untracked_copy_can_pass_and_other_holds_survive(self):
        f = self.fixture
        item = self.covered()
        tracked = self.item(f.source / "owned.txt")
        f.git(f.root, "add", "--", "imported/owned.txt")
        inventory = self.review(item, tracked)
        self.assertEqual(inventory["pair_git_review"]["held_reasons"], {"migration_git_review_tracked": 1})
        signed = inventory["pair_git_evidence"]
        checked = self.check(signed, item, tracked)
        self.assertEqual([row["path"] for row in checked["matches"]], [item["path"]])
        self.assertEqual(checked["held"][0]["path"], tracked["path"])
        self.assertEqual(checked["held"][0]["reason"], "migration_git_review_tracked")
        with self.assertRaises(LegacyCleanupBoundDeleteError):
            pairs.revalidate(f.root, f.source, tracked, signed)
        held = [{**item, "reason": reason} for reason in
                ("local_path_dependency", "local_alternate_streams", "protected_by_draft")]
        checked = {"matches": [], "held": held.copy()}
        pairs.reconsider(f.root, f.source, signed, checked)
        self.assertEqual(checked, {"matches": [], "held": held})

    def test_losing_empty_marker_cannot_downgrade_to_normal_git_check(self):
        f = self.fixture
        item = self.covered()
        signed = self.review(item)["pair_git_evidence"]
        self.assertIsNone(pairs.writer_scope(f.root, f.source, None))
        self.marker.rename(self.marker.parent / "former-empty-marker")
        self.assertNotIn("pair_git_evidence", self.review(item))
        self.assertFalse(self.check(None, item)["held"])
        checked = self.check(signed, item)
        self.assertEqual(checked["matches"], [])
        self.assertEqual(checked["held"][0]["reason"], "migration_git_review_evidence_changed")
        with self.assertRaises(LegacyCleanupBoundDeleteError):
            pairs.revalidate(f.root, f.source, item, signed)
        self.assertTrue(Path(item["path"]).exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound deletion and change notifications")
    def test_guard_rolls_back_pending_delete_on_index_change(self):
        f = self.fixture
        item = self.covered()
        signed = self.review(item)["pair_git_evidence"]
        path = Path(item["path"])
        before = path.read_bytes()
        writer = pairs.writer_scope(f.root, f.source, signed)
        with pairs.deletion_guard(f.root, f.source, item, writer) as check_git:
            self.assertFalse(self.check(writer, item)["held"])
            calls = []

            def change_index():
                calls.append(1)
                if len(calls) == 2:
                    (f.root / ".git" / "index.lock").write_bytes(b"pending")
                check_git()

            with self.assertRaises(LegacyCleanupBoundDeleteError):
                _delete_exact_approved_file(f.source, path, item["state"], expected_streams=[],
                                            revalidate_deletion=change_index)
        self.assertEqual(len(calls), 2)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.check(writer, item)["held"][0]["reason"], "migration_git_review_evidence_changed")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound deletion and change notifications")
    def test_guard_permits_exact_safe_copy_and_preserves_other_files(self):
        f = self.fixture
        item = self.covered()
        other = self.item(f.source / "owned.txt")
        signed = self.review(item, other)["pair_git_evidence"]
        with patch.object(pairs.batch_git, "checked_group", wraps=pairs.batch_git.checked_group) as scans:
            writer = pairs.writer_scope(f.root, f.source, signed)
            with pairs.deletion_guard(f.root, f.source, item, writer) as check_git:
                self.assertFalse(self.check(writer, item)["held"])
                _delete_exact_approved_file(f.source, Path(item["path"]), item["state"], expected_streams=[],
                                            revalidate_deletion=check_git)
            self.assertEqual(scans.call_count, 2)
            # A fresh index entry between objects must defeat any earlier untracked result.
            f.git(f.root, "add", "--", "imported/owned.txt")
            with self.assertRaises(LegacyCleanupBoundDeleteError):
                with pairs.deletion_guard(f.root, f.source, other, writer):
                    self.fail("A stale graph authorized another file.")
            self.assertEqual(scans.call_count, 3)
        self.assertFalse(Path(item["path"]).exists())
        self.assertTrue((f.source / "owned.txt").is_file())
        self.assertEqual(list(self.marker.iterdir()), [])
