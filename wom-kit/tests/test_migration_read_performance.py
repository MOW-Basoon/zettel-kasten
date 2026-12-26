"""Content-neutral fast paths for migration inventory and owner evidence."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from wom_kit import activity_cleanup as activity
from wom_kit import archive_services as services
from wom_kit import migration_batch_git_review as batch_git
from wom_kit import migration_offload as migration
from wom_kit import migration_project_evidence as git
from wom_kit import object_storage_restore as restore


class MigrationReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.inner = self.project / "archive"
        self.inner.mkdir()
        self.source = self.inner / "copy"
        self.source.mkdir()

    def test_empty_ancestor_is_only_an_early_hold(self):
        empty = self.project / ".git"
        empty.mkdir()
        admin = self.inner / ".git"
        admin.mkdir()
        (admin / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        with patch.object(migration, "_worktree_tracked_files") as inspect:
            with self.assertRaisesRegex(migration.MigrationOffloadError, "migration_git_inventory_unavailable"):
                migration._tracked_files(self.source)
            inspect.assert_not_called()
        self.assertEqual(list(empty.iterdir()), [])
        (empty / "index").write_bytes(b"unknown")
        with patch.object(migration, "_worktree_tracked_files", return_value={self.source}) as inspect:
            self.assertEqual(migration._tracked_files(self.source), {self.source})
            self.assertEqual([call.args[0] for call in inspect.call_args_list], [self.inner, self.project])

    def test_small_file_does_not_request_a_megabyte_or_trust_size(self):
        class Reader(io.BytesIO):
            def read(self, size=-1):
                requested.append(size)
                return super().read(size)

        path = self.source / "small"
        for content in (b"", b"x" * 65, b"x" * (1024 * 1024 + 1)):
            requested = []
            calls = []
            with patch.object(Path, "open", return_value=Reader(content)):
                self.assertEqual(restore._hash_file(path, heartbeat=lambda: calls.append(1), size_hint=65),
                                 (hashlib.sha256(content).hexdigest(), len(content)))
            self.assertTrue(requested and max(requested) < 1024 * 1024)
            self.assertEqual(len(calls), len(requested) - 1)
        digest = hashlib.sha256(b"safe").hexdigest()
        target = self.inner / restore._logical_key("sha256:" + digest)
        target.parent.mkdir(parents=True)
        target.write_bytes(b"evil")
        self.assertEqual(restore._destination_state(self.inner, "sha256:" + digest, 4,
                                                   heartbeat=lambda: None), "conflict")
        self.assertEqual(activity.file_state(target)["sha256"], hashlib.sha256(b"evil").hexdigest())

    def test_swapped_physical_copy_is_held(self):
        path = self.source / "matching"
        other = self.source / "other"
        for file in (path, other):
            file.write_bytes(b"identical")
        opener = Path.open
        with patch.object(Path, "open", lambda current, *args: opener(other, *args)):
            with self.assertRaisesRegex(activity.ActivityCleanupError, "activity_cleanup_file_changed"):
                activity.file_state(path)

    def test_independent_owners_are_isolated_and_reduced_in_order(self):
        first = self.inner
        second = self.project / "owner"
        second.mkdir()
        groups = batch_git.Group(self.project, self.source)
        barrier = threading.Barrier(2, timeout=10)
        finished = threading.Event()
        rows = [(root, root, {}) for root in (first, second)]

        def inspect(worktree, index, candidate, row, local):
            self.assertIsNot(local, groups)
            local.worktrees.add(worktree)
            row["index"] = worktree.name
            barrier.wait()
            if worktree == first:
                self.assertTrue(finished.wait(10))
                raise ValueError("migration_git_review_administration")
            finished.set()
            return {"head": "stable"}

        with patch.object(git, "_worktree_layout", side_effect=lambda root, _: (root, root, root / "index")), \
             patch.object(git, "_check_owner", side_effect=inspect):
            results = git._owner_observations(rows, self.source, groups)
        self.assertEqual(results[0][2], "migration_git_review_administration")
        self.assertIsNone(results[1][2])
        self.assertEqual(results[1][1]["head"], "stable")
        self.assertEqual([r[3].worktrees for r in results], [{first}, {second}])
        self.assertEqual([row["index"] for _, _, row in rows], [first.name, second.name])
        self.assertEqual(groups.worktrees, set())

    def test_linked_worktrees_and_deadlines_stay_on_caller_thread(self):
        worktrees = [self.inner, self.source]
        common = self.project
        for separate, budget in ((False, None), (True, {"budget_seconds": 1})):
            seen = []
            probes = [(root, root if separate else common, {}) for root in worktrees]

            def layout(root, _):
                seen.append(threading.current_thread())
                return root, root if separate else common, root / "index"

            with patch.object(services, "_wom_kit_git_probe_budget_summary", return_value=budget), \
                 patch.object(git, "_worktree_layout", side_effect=layout), \
                 patch.object(git, "_check_owner", side_effect=OSError("unreadable")):
                results = git._owner_observations(probes, self.source, batch_git.Group(self.project, self.source))
            self.assertEqual(seen, [threading.current_thread()] * 2)
            self.assertEqual([row[2] for row in results], ["unreadable"] * 2)

    def test_change_after_first_owner_finishes_is_still_held(self):
        admin = self.inner / ".git"
        admin.mkdir()
        index = admin / "index"
        index.write_bytes(b"one")
        identity = activity._directory_state(admin)["identity"]
        owner = {"admin_identity": identity, "common_identity": identity,
                 "index": git._index_stamp(index)}
        git._check_final_layout((admin, admin), owner)
        with (admin / "index.lock").open("xb"):
            with self.assertRaises(ValueError):
                git._check_final_layout((admin, admin), owner)
        (admin / "index.lock").unlink()
        index.write_bytes(b"another version")
        with self.assertRaises(ValueError):
            git._check_final_layout((admin, admin), owner)

    def test_same_worktree_paths_do_not_mask_a_changed_head(self):
        def observe(head):
            raw = b"worktree " + os.fsencode(self.inner) + b"\0HEAD " + head + b"\0branch refs/heads/main\0\0"
            with patch.object(git, "_git", return_value=(0, raw)):
                return git._registered_roots(self.inner)
        first = observe(b"a" * 40)
        second = observe(b"b" * 40)
        self.assertEqual(first[:2], second[:2])
        self.assertNotEqual(first, second)

    def test_cancelled_probe_never_produces_an_eligible_result(self):
        probes = [(root, root, {}) for root in (self.inner, self.source)]
        with patch.object(git, "_worktree_layout", side_effect=git.OperationCancelled):
            with self.assertRaises(git.OperationCancelled):
                git._owner_observations(probes, self.source, batch_git.Group(self.project, self.source))
