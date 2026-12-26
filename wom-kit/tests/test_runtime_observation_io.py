"""Runtime reads must remain bounded, ordered and sensitive to changes."""
from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from wom_kit import project_runtime as runtime


class RuntimeObservationIOTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_raw_read_sizes_follow_the_open_file_and_check_eof(self):
        real_fdopen = os.fdopen
        for size in (0, 17, 1024 * 1024 + 17):
            with self.subTest(size=size):
                body = b"x" * size
                file = self.root / "payload"
                file.write_bytes(body)
                sizes = []

                def recording(*args, **kwargs):
                    self.assertEqual(kwargs.get("buffering"), 0)
                    handle = real_fdopen(*args, **kwargs)
                    read = handle.read

                    def read_some(requested):
                        sizes.append(requested)
                        return read(requested)

                    handle.read = read_some
                    return handle

                with patch.object(os, "fdopen", side_effect=recording):
                    observation = runtime._stable_regular_file_observation(
                        file, limit=2 * 1024 * 1024, collect_bytes=True
                    )
                self.assertEqual(observation, (body, hashlib.sha256(body).hexdigest(), size))
                self.assertEqual(sizes[-1], 1)
                self.assertLessEqual(max(sizes), min(size + 1, 1024 * 1024))

    def test_extra_byte_is_rejected_even_if_the_named_size_stays_constant(self):
        path = self.root / "test.bin"
        path.write_bytes(b"payload")
        real_fdopen = os.fdopen

        def appended(*args, **kwargs):
            handle = real_fdopen(*args, **kwargs)
            real_read = handle.read
            handle.read = lambda size: real_read(size) + b"x"
            return handle

        with patch.object(os, "fdopen", side_effect=appended):
            self.assertIsNone(runtime._stable_regular_file_observation(
                path, limit=1024, collect_bytes=False
            ))

    def test_workers_observe_every_file_once_and_yield_in_input_order(self):
        rows = []
        for name in ("a", "B", "c", "D", "e", "F", "g", "H", "i"):
            file = self.root / name
            file.write_bytes(name.encode("ascii"))
            rows.append((name, file, 1))
        expected = [(name, path, 1, hashlib.sha256(name.encode("ascii")).hexdigest(), 1)
                    for name, path, _ in rows]
        for parallel in (True, False):
            with self.subTest(parallel=parallel):
                with patch.object(runtime, "_sha256_file", wraps=runtime._sha256_file) as reader:
                    with runtime._runtime_file_observations(iter(rows), parallel=parallel) as stream:
                        self.assertEqual(list(stream), expected)
                self.assertCountEqual([call.args[0] for call in reader.call_args_list],
                                      [row[1] for row in rows])

    def test_worker_failure_stops_before_next_batch_and_joins_readers(self):
        pending = [(str(n), self.root / str(n), 0) for n in range(24)]
        started = []
        ended = []
        gate = threading.Barrier(4, timeout=20)

        def observe(path, **kwargs):
            started.append(path)
            try:
                gate.wait()
                if path == pending[0][1]:
                    raise runtime.ProjectRuntimeError("project_runtime_file_unreadable_or_changed")
                return "synthetic", 0
            finally:
                ended.append(path)

        with patch.object(runtime, "_sha256_file", side_effect=observe):
            with self.assertRaisesRegex(runtime.ProjectRuntimeError, "unreadable_or_changed"):
                with runtime._runtime_file_observations(iter(pending), parallel=True) as stream:
                    list(stream)
        self.assertCountEqual(started, [row[1] for row in pending[:4]])
        self.assertCountEqual(ended, started)

    def test_large_payload_rechecks_generation_after_file_reads(self):
        for n in range(67):
            (self.root / f"{n:03}.bin").write_bytes(b"synthetic")
        hash_file = runtime._sha256_file

        def mutate(path, **kwargs):
            result = hash_file(path, **kwargs)
            if path.name == "062.bin":
                (self.root / "unreviewed.bin").write_bytes(b"new")
            return result

        with patch.object(runtime, "_sha256_file", side_effect=mutate):
            with self.assertRaisesRegex(runtime.ProjectRuntimeError, "project_runtime_tree_changed"):
                runtime._runtime_payload_observation(self.root)

    @unittest.skipUnless(os.name == "nt", "Windows file information API")
    def test_only_api_signatures_are_shared_across_hardlink_changes(self):
        first = self.root / "payload"
        second = self.root / "other"
        first.write_bytes(b"data")
        api = runtime._windows_link_count_api()
        self.assertEqual(runtime._file_link_count(first, first.lstat()), 1)
        os.link(first, second)
        self.assertIs(runtime._windows_link_count_api(), api)
        self.assertEqual(runtime._file_link_count(first, first.lstat()), 2)
        with self.assertRaisesRegex(runtime.ProjectRuntimeError, "hardlink_unsafe"):
            runtime._candidate_inventory_snapshot(self.root)
