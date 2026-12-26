"""Index scans hold a directory, never an old file generation."""

from __future__ import annotations

import os
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wom_kit import archive_services as services


class IndexObservationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = []
        for folder, name in (("zettels", "a"), ("zettels", "b"), ("inbox", "c"), ("zettels", "d")):
            path = self.root / folder / f"{name}.md"
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"# {name}\n", encoding="utf-8")
            self.paths.append(path)

    def test_each_byte_and_generation_matches_the_standalone_reader_in_order(self):
        expected = [
            (services.archive_relative_path(path, self.root),
             services.archive_index_stable_file_snapshot(self.root, path, max_bytes=1024))
            for path in self.paths
        ]
        original = services._activity_group_bound_directory_chain
        opened, live = [], []

        @contextmanager
        def observe(root, target):
            self.assertFalse(live)
            with original(root, target) as binding:
                opened.append(target.name)
                live.append(target)
                try:
                    yield binding
                finally:
                    live.pop()

        with patch.object(services, "_activity_group_bound_directory_chain", observe):
            rows = list(services._index_zettel_observations(self.root, self.paths))
        self.assertEqual(rows, expected)
        self.assertFalse(live)
        if os.name == "nt":
            self.assertEqual(opened, ["zettels", "inbox", "zettels"])
        else:
            self.assertEqual(opened, ["zettels", "zettels", "inbox", "zettels"])

    def test_standalone_snapshot_keeps_the_ordinary_bound_reader_contract(self):
        original = services._hold_activity_group_evidence_file
        reads = []

        def observed(root, path, *, max_bytes):
            reads.append((root, path, max_bytes))
            return original(root, path, max_bytes=max_bytes)

        path = self.paths[0]
        with patch.object(services, "_hold_activity_group_evidence_file", observed):
            snapshot = services.archive_index_stable_file_snapshot(self.root, path, max_bytes=2048)
        self.assertEqual(reads, [(self.root, path, 2048)])
        self.assertEqual(snapshot["raw"], path.read_bytes())

    def test_sibling_body_is_read_afresh_and_disappearance_is_not_ignored(self):
        with closing(services._index_zettel_observations(self.root, self.paths)) as rows:
            next(rows)
            self.paths[1].write_bytes(b"new body")
            self.assertEqual(next(rows)[1]["raw"], b"new body")
            self.paths[2].unlink()
            with self.assertRaisesRegex(services.ArchiveServiceError,
                                        "archive_index_zettel_generation_unavailable"):
                next(rows)

    def test_permission_error_closes_parent_without_a_second_read(self):
        original = services._hold_activity_group_evidence_file
        visited = []

        def read(root, path, **kwargs):
            visited.append(path)
            if path == self.paths[1]:
                raise PermissionError("missing access")
            return original(root, path, **kwargs)

        with patch.object(services, "_hold_activity_group_evidence_file", read):
            with self.assertRaisesRegex(services.ArchiveServiceError,
                                        "archive_index_zettel_generation_unavailable"):
                list(services._index_zettel_observations(self.root, self.paths))
        self.assertEqual(visited, self.paths[:2])
        self.paths[0].parent.rename(self.root / "released")

    def test_parent_traversal_rejected_before_opening_the_chain(self):
        path = self.root / "zettels" / ".." / "inbox" / "c.md"
        with patch.object(services, "_activity_group_bound_directory_chain") as open_chain:
            with self.assertRaisesRegex(services.ArchiveServiceError,
                                        "archive_index_zettel_generation_unavailable"):
                list(services._index_zettel_observations(self.root, [path]))
            open_chain.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows directory handle binding")
    def test_wrong_parent_root_and_closed_chain_are_unusable(self):
        path = self.paths[0]

        def check_rejected(root, target, binding):
            with self.assertRaisesRegex(OSError, "activity_group_evidence_file_unsafe"):
                with services._hold_activity_group_evidence_file(
                    root, target, max_bytes=1024, _windows_parent=binding,
                ):
                    self.fail("an invalid directory binding allowed a read")

        with services._activity_group_bound_directory_chain(self.root, path.parent) as binding:
            check_rejected(self.root, self.paths[2], binding)
            check_rejected(path.parent, path, binding)
        check_rejected(self.root, path, binding)

    @unittest.skipUnless(os.name == "nt", "Windows directory handles deny delete sharing")
    def test_parent_cannot_be_replaced_until_cancellation(self):
        before = self.paths[0].parent
        after = self.root / "released"
        with closing(services._index_zettel_observations(self.root, self.paths)) as rows:
            next(rows)
            with self.assertRaises(OSError):
                before.rename(after)
        before.rename(after)
        self.assertTrue((after / self.paths[0].name).is_file())
