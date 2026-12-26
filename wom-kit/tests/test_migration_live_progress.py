"""Long provider waits must be visible without inventing verified bytes."""
from contextlib import redirect_stderr
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from wom_kit import archive_cli as cli, archive_services as services, migration_progress as progress
from wom_kit import object_storage_preservation as storage
from wom_kit.remote_preservation_proof import PreservationVerifier


class MigrationLiveProgressTests(unittest.TestCase):
    def test_real_worker_partial_read_stall_retry_and_reuse(self):
        key = "private-file-never-echoed"
        body = b"synthetic"
        digest = hashlib.sha256(body).hexdigest()
        start = threading.Event()
        resume = threading.Event()
        ticks = [0.0]
        attempts = []

        def get(*, key, presence_only):
            attempts.append(key)
            if len(attempts) == 1:
                services._object_storage_stream_response_digest(io.BytesIO(body[:3]))
                start.set()
                if not resume.wait(5):
                    raise AssertionError("stalled observer")
                raise TimeoutError(key)
            checksum, size = services._object_storage_stream_response_digest(io.BytesIO(body))
            return dict(present=True, presence_state="present", size=size, checksum_sha256=checksum,
                        whole_get_attempted=True, whole_get_body_bytes=size, whole_get_etag='"ok"')

        with TemporaryDirectory() as temp, redirect_stderr(io.StringIO()) as err, (
            patch.object(storage, "_REMOTE_HEARTBEAT_POLL_SECONDS", 0.01)
        ), patch.object(progress, "time", SimpleNamespace(monotonic=lambda: ticks[0])):
            path = Path(temp) / "progress.jsonl"
            emit = cli._make_stage_progress_callback(
                True, label="object-storage-offload", detail="aggregate", progress_log_path=path)
            try:
                report = progress.RemoteProgress(emit, [None, None])
                transport = SimpleNamespace(head_object=get, head_object_if_match=lambda **kw: {
                    "state": "unchanged", "size": len(body), "etag": '"ok"'})
                verifier = PreservationVerifier(transport, store_ref="synthetic", execution_sha256="test",
                                                retry_transient_reads=True)
                verifier.read_progress = report

                def pulse():
                    if start.is_set() and not resume.is_set():
                        ticks[0] += 10.1
                        report.heartbeat()
                        if ticks[0] >= 20:
                            resume.set()

                for method in ("whole_get", "conditional_head"):
                    result = verifier.verify(key=key, object_id="sha256:" + digest, size=len(body),
                                             heartbeat=pulse, require_current=True)
                    self.assertEqual(result["method"], method)
                    report.advance(len(body))
                report.finish()
            finally:
                resume.set()
                emit.close()
            log = path.read_text(encoding="utf8")
            rows = [json.loads(line) for line in log.splitlines()]
            waits = [r for r in rows if r["read_phase"] == "full_read" and r["pending_read"]]
            self.assertEqual(len(waits), 2)
            self.assertTrue(all(r["read_bytes"] == 3 and r["verified_bytes"] == r["current"] == 0
                                and r["last_progress_utc"] and r["reported_utc"] for r in waits))
            self.assertTrue(any(r["read_phase"] == "retry_wait" and r["read_retry"] == 1 for r in rows))
            self.assertIn("heartbeat", err.getvalue())
            self.assertNotIn(key, log + err.getvalue())
            self.assertEqual(len(attempts), 2)
            self.assertEqual(rows[-1]["read_bytes"], 3 + len(body))
            self.assertEqual(rows[-1]["verified_bytes"], 2 * len(body))
            self.assertFalse(rows[-1]["pending_read"])
            self.assertEqual(verifier.metrics()["proof_reuse_count"], 1)
            self.assertIsNone(progress.read_observer())

    def test_completed_legacy_body_matches_io_but_partial_size_is_never_counted(self):
        body = b"local fixture"
        digest = hashlib.sha256(body).hexdigest()
        response = {"present": True, "presence_state": "present", "size": len(body),
                    "verification_state": "complete", "checksum_sha256": digest}
        report = progress.RemoteProgress(lambda *args: None, [None, None])
        verifier = PreservationVerifier(SimpleNamespace(head_object=lambda **kw: response),
                                        store_ref="synthetic", execution_sha256="test")
        verifier.read_progress = report
        for i in range(2):
            verifier.verify(key=str(i), object_id="sha256:" + digest, size=len(body),
                            heartbeat=lambda: None, require_current=True)
            self.assertEqual(verifier.metrics()["full_get_bytes"], len(body))
            self.assertEqual(report.read_bytes, len(body))
            response.update(whole_get_attempted=True, verification_state="incomplete")

    def test_stalled_head_has_no_bytes_and_cannot_invent_an_eta(self):
        seen = []
        report = progress.RemoteProgress(lambda *a: seen.append(a), [None])
        report.attempt("conditional_head", 0)
        report.last -= 11
        report.heartbeat()
        fields = seen[-1][1].fields
        self.assertEqual(seen[-1][2:], (0, 1))
        self.assertTrue(fields["pending_read"])
        self.assertEqual(fields["read_bytes"], 0)
        self.assertIsNone(fields["last_progress_utc"])

    def test_private_inspection_and_origin_checks_cannot_join_approval(self):
        for extra in (["--inspect-pair-outcome", "sha256:" + "a" * 64],
                      ["--preserve-windows-origin"], ["--inspect-pair-outcome", "not-a-plan"]):
            for mode in ("--approve", "--dry-run"):
                args = cli.build_parser().parse_args([
                    "object-storage-offload", "unused", "--store-ref", "synthetic",
                    "--apply-migration", "sha256:" + "b" * 64, "--include-managed", mode,
                    "--expected-manifest-sha256", "sha256:" + "c" * 64, "--format", "json", *extra])
                args._domain_result_only = True
                with patch.object(cli, "_object_storage_live_transport_factory") as factory:
                    result = cli.command_object_storage_offload_result(args)
                    self.assertIn("migration_scope_invalid", result["reason_codes"])
                    factory.assert_not_called()
