"""A one-object recheck still validates the complete live manifest."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wom_kit import object_storage_preservation as storage


class ManifestRecheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "objects/manifests/files.jsonl"
        self.path.parent.mkdir(parents=True)
        cache = patch.object(storage, "_VALIDATED_MANIFEST_LINES", {})
        cache.start()
        self.addCleanup(cache.stop)
        self.target = "sha256:" + "a" * 64
        self.other = "sha256:" + "b" * 64
        self.first = self.line(self.target, "a")
        self.last = self.line(self.other, "another")
        self.path.write_bytes(self.first + self.last)

    @staticmethod
    def line(oid, path):
        return json.dumps({"object_id": oid, "sha256": oid, "size_bytes": 1,
                           "locations": [{"path": path}]}).encode() + b"\n"

    def read(self):
        return storage._read_manifest_group_for_recheck(self.root, object_id=self.target)

    def full(self):
        return storage._read_manifest_groups(self.root, progress=None)

    def test_only_unchanged_non_target_lines_skip_parsing(self):
        rows, groups = self.full()
        with patch.object(json, "loads", wraps=json.loads) as decode:
            selected = self.read()
        self.assertEqual(selected, groups[self.target])
        decode.assert_called_once_with(self.first)
        selected[0]["locations"][0]["path"] = "edited"
        self.assertEqual(rows[0]["locations"][0]["path"], "a")
        self.assertEqual(self.read(), groups[self.target])
        self.assertEqual(self.full(), (rows, groups))

    def test_non_target_change_is_strictly_checked_even_with_same_metadata(self):
        self.full()
        info = self.path.stat()
        newer = self.line(self.other, "changed")
        self.assertEqual(len(newer), len(self.last))
        self.path.write_bytes(self.first + newer)
        os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))
        with patch.object(storage, "_strict_json", wraps=storage._strict_json) as strict:
            self.assertEqual(len(self.read()), 1)
        strict.assert_called_once_with(newer)
        self.assertEqual(self.full()[0][1]["locations"][0]["path"], "changed")
        self.path.write_bytes(self.first + newer.replace(b'"size_bytes": 1', b'"size_bytes":-1'))
        os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))
        with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
            self.read()

    def test_invalid_unrelated_lines_abort_even_after_finding_the_target(self):
        self.full()
        for raw in (b"{", self.last.replace(b"{", b'{"size_bytes": 0, ', 1),
                    self.last.replace(self.other.encode(), self.target.encode(), 1),
                    self.last.replace(b'"locations": [', b'"locations": null, "extra": [')):
            with self.subTest(raw=raw):
                self.path.write_bytes(self.first + raw)
                with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
                    self.read()

    def test_duplicate_subsequent_and_normalized_target_rows_are_preserved_in_order(self):
        self.full()
        last = self.line("A" * 64, "again")
        self.path.write_bytes(self.first + self.last + self.first + last)
        for _ in range(2):
            target = self.read()
            self.assertEqual([item["locations"][0]["path"] for item in target], ["a", "a", "again"])
            self.assertEqual(target, self.full()[1][self.target])

    def test_missing_target_never_uses_the_prior_copy(self):
        self.assertEqual(len(self.read()), 1)
        self.path.write_bytes(self.last)
        self.assertEqual(self.read(), [])
        self.assertEqual(len(self.full()[0]), 1)
        for empty in (b"", b" \n"):
            self.path.write_bytes(empty)
            with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
                self.read()

    def test_cached_non_targets_still_count_towards_every_bound(self):
        self.full()
        for bound, limit in (("_MAX_MANIFEST_ROWS", 1), ("_MAX_MANIFEST_LINE_BYTES", len(self.first))):
            with patch.object(storage, bound, limit):
                with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
                    self.read()
        with patch.object(storage, "_MAX_MANIFEST_BYTES", self.path.stat().st_size), \
             patch.object(Path, "open", return_value=io.BytesIO(self.first + self.last * 2)):
            with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
                self.read()

    def test_manifest_drift_before_final_stat_aborts_the_recheck(self):
        self.full()
        original = storage._plain_regular_file
        checked = []

        def inspect(path, **kwargs):
            if checked:
                self.path.write_bytes(self.first)
            checked.append(path)
            return original(path, **kwargs)

        with patch.object(storage, "_plain_regular_file", side_effect=inspect):
            with self.assertRaisesRegex(storage.ObjectStoragePreservationError, "manifest_invalid"):
                self.read()
        self.assertEqual(checked, [self.path, self.path])
