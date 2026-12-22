"""Signed, resumable byte evidence without touching an incomplete project Git tree."""
import hashlib
import os
import ssl
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from wom_kit import archive_services as services, migration_review_control as control
from wom_kit.migration_remote_proof import MigrationProofStore
from wom_kit.operation_cancellation import OperationCancelled
from wom_kit.remote_preservation_proof import PreservationVerifier
from test_v0428_object_storage_restore import _KeyProvider


class MigrationRemoteProofTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.project = Path(area.name) / "project"
        self.root = self.project / "archive"
        self.root.mkdir(parents=True)
        (self.project / ".git").mkdir()
        self.local = Path(area.name) / "local-state"
        self.local.mkdir()
        known = patch.object(control, "_local_state_root", return_value=self.local)
        known.start()
        self.addCleanup(known.stop)
        self.body = b"proof contents"
        self.oid = "sha256:" + hashlib.sha256(self.body).hexdigest()
        self.etag = '"test-version"'
        self.get_status = self.head_status = 200
        self.calls = []
        self.transport = services._S3CompatibleTransport(endpoint_host="test.invalid", bucket="example-bucket",
            access_key_id="test", secret_access_key="test", region="auto", send=self.send)

    def send(self, *, method, headers, **kwargs):
        self.calls.append(method)
        if method == "HEAD":
            if self.head_status != 200:
                return {"status": self.head_status}
            if headers.get("if-match", self.etag) != self.etag:
                return {"status": 412}
            return {"status": 200, "headers": {"etag": self.etag, "content-length": str(len(self.body))}}
        return {"status": self.get_status, "headers": {"etag": self.etag}, "body": self.body}

    def verifier(self, provider="r2", *, durable=True, retry=False):
        store = MigrationProofStore(self.root, project=self.project, provider=provider, key_provider=_KeyProvider()) if durable else None
        return PreservationVerifier(self.transport, store_ref="test-store", execution_sha256="test", proof_store=store,
                                    retry_transient_reads=retry)

    def verify(self, verifier):
        return verifier.verify(key="private-object", object_id=self.oid, size=len(b"proof contents"), require_current=True)

    def test_head_and_get_failures_record_the_failing_step_without_inventing_bytes(self):
        verifier = self.verifier(durable=False)
        self.head_status = 503
        self.assertEqual(self.verify(verifier), {"state": "verification_unavailable", "reason": "head_http_error",
                                                "http_status": 503})
        self.assertEqual(verifier.metrics()["full_get_count"], 0)
        self.head_status = 200
        self.get_status = 504
        self.assertEqual(self.verify(verifier), {"state": "verification_unavailable", "reason": "get_http_error",
                                                "http_status": 504})
        self.assertEqual((verifier.metrics()["full_get_count"], verifier.metrics()["full_get_bytes"],
                          verifier.metrics()["unmeasured_read_count"]), (1, 0, 1))
        self.get_status = 200
        self.assertEqual(self.verify(verifier)["state"], "verified_match")
        self.head_status = 403
        self.assertEqual(self.verify(verifier), {"state": "verification_unavailable",
                         "reason": "conditional_head_http_error", "http_status": 403})
        self.assertEqual(verifier.metrics()["proof_reuse_count"], 0)
        self.assertEqual(verifier.metrics()["full_get_bytes"], len(self.body))

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_partial_timeout_discards_digest_and_rechecks_from_byte_zero(self, sleep):
        def response(*parts):
            stream = MagicMock(status=200, headers={"content-length": str(len(self.body)), "etag": self.etag})
            stream.__enter__.return_value = stream
            stream.read.side_effect = [*parts, b""]
            return stream

        with patch.object(services.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = [
                response(), response(b"incorrect", TimeoutError("private details")),
                response(), response(self.body),
            ]
            self.transport._send = services._default_urllib_sender()
            verifier = self.verifier(durable=False, retry=True)
            result = self.verify(verifier)
        self.assertEqual(result["state"], "verified_match")
        self.assertEqual(result["proof"]["sha256"], self.oid[7:])
        self.assertEqual(self.transport.transfer_observation()["request_counts"], {"HEAD": 2, "GET": 2})
        self.assertEqual((verifier.full_get_count, verifier.full_get_bytes, verifier.unmeasured_read_count),
                         (2, len(self.body), 1))
        self.assertEqual(verifier.metrics()["read_retry_count"], 1)
        sleep.assert_called_once()

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_conditional_retries_are_bounded_and_keep_last_failure(self, sleep):
        verifier = self.verifier(durable=False, retry=True)
        self.assertEqual(self.verify(verifier)["state"], "verified_match")
        with patch.object(self.transport, "_send", side_effect=[
            TimeoutError("private detail"), {"status": 503}, {"status": 504},
        ]) as request:
            result = self.verify(verifier)
        self.assertEqual(result, {
            "state": "verification_unavailable", "reason": "conditional_head_http_error", "http_status": 504,
            "retry_history": [{"provider_reason": "conditional_head_transport_error"},
                              {"provider_reason": "conditional_head_http_error", "http_status": 503}],
        })
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(verifier.conditional_head_count, 3)
        self.assertEqual(verifier.proof_reuse_count, 0)
        self.assertEqual([call.kwargs["headers"]["if-match"] for call in request.call_args_list], [self.etag] * 3)
        self.assertEqual(verifier.full_get_count, 1)

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_get_slowdown_then_denial_does_not_reuse_a_partial_response(self, sleep):
        verifier = self.verifier(durable=False, retry=True)
        metadata = {"status": 200, "headers": {"content-length": str(len(self.body))}}
        with patch.object(self.transport, "_send", side_effect=[
            metadata, {"status": 429, "headers": {"retry-after": "1"}},
            metadata, {"status": 403, "body": b"private error"},
        ]):
            result = self.verify(verifier)
        self.assertEqual(result, {"state": "verification_unavailable", "reason": "get_http_error",
                                 "http_status": 403, "retry_history": [
                                     {"provider_reason": "get_http_error", "http_status": 429}]})
        sleep.assert_called_once_with(1)
        self.assertEqual(verifier.proofs, {})
        self.assertEqual((verifier.full_get_count, verifier.full_get_bytes), (2, 0))

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_nontransient_unknown_and_server_wait_above_bound_are_never_retried(self, sleep):
        verifier = self.verifier(durable=False, retry=True)
        for response in ({"status": 403}, {"status": 404}, {"status": 412},
                         {"status": 429, "headers": {"retry-after": "120"}},
                         {"status": 503, "headers": {"retry-after": "invalid"}}):
            with self.subTest(response=response), patch.object(self.transport, "_send", return_value=response) as send:
                self.assertNotEqual(self.verify(verifier)["state"], "verified_match")
                send.assert_called_once()
        with patch.object(services.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError("private"))
            self.transport._send = services._default_urllib_sender()
            self.assertEqual(self.verify(verifier), {"state": "verification_unavailable", "reason": "head_transport_error"})
            opener.return_value.open.assert_called_once()
        self.assertEqual(verifier.read_retry_count, 0)
        sleep.assert_not_called()

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_changed_condition_uses_one_fresh_full_verification_and_no_transient_retry(self, sleep):
        verifier = self.verifier(durable=False, retry=True)
        self.assertEqual(self.verify(verifier)["state"], "verified_match")
        self.calls.clear()
        self.etag = '"changed"'
        self.body = b"x" * len(self.body)
        self.assertEqual(self.verify(verifier)["state"], "checksum_mismatch")
        self.assertEqual(self.calls, ["HEAD", "HEAD", "GET"])
        self.assertEqual(verifier.read_retry_count, 0)
        self.head_status = 404
        self.calls.clear()
        self.assertEqual(self.verify(verifier), {"state": "absent", "http_status": 404})
        self.assertEqual(self.calls, ["HEAD"])
        sleep.assert_not_called()

    @patch("wom_kit.remote_preservation_proof.time.sleep")
    def test_presence_timeout_can_recover_but_cancellation_stops_before_reissuing(self, sleep):
        verifier = self.verifier(durable=False, retry=True)
        with patch.object(self.transport, "_send", side_effect=[
            {"status": 0, "transport_error": True}, {"status": 200, "headers": {"content-length": "4"}},
        ]):
            response, history = verifier.read_presence(key="private", heartbeat=lambda: None)
        self.assertEqual(response["size"], 4)
        self.assertEqual(history, [{"provider_reason": "head_transport_error"}])
        sleep.reset_mock()

        def heartbeat():
            if sleep.called:
                raise OperationCancelled()

        with patch.object(self.transport, "_send", return_value={"status": 503}) as send:
            with self.assertRaises(OperationCancelled):
                verifier.read_presence(key="private", heartbeat=heartbeat)
            send.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows authenticated local store")
    def test_new_run_uses_one_conditional_head_and_replaces_proof_after_change(self):
        first = self.verifier()
        self.assertEqual(self.verify(first)["method"], "whole_get")
        self.assertEqual(first.metrics()["proof_write_count"], 1)
        blob, = self.local.rglob("*.bin")
        self.assertNotIn(b"private-object", blob.read_bytes())
        self.assertEqual(list(self.root.iterdir()), [])
        second = self.verifier()
        self.calls.clear()
        self.assertEqual(self.verify(second)["method"], "conditional_head")
        self.assertEqual(self.calls, ["HEAD"])
        self.assertEqual((second.metrics()["proof_reuse_count"], second.metrics()["proof_reuse_bytes"],
                          second.metrics()["full_get_bytes"]), (1, len(self.body), 0))
        self.etag = '"new-version"'
        self.assertEqual(self.verify(second)["method"], "whole_get")
        self.assertEqual(list(self.local.rglob("*.bin")), [blob])
        self.assertEqual(self.verify(self.verifier())["method"], "conditional_head")
        self.etag = '"different-bytes"'
        self.body = b"x" * len(self.body)
        result = self.verify(self.verifier())
        self.assertEqual(result["state"], "checksum_mismatch")

    @unittest.skipUnless(os.name == "nt", "Windows authenticated local store")
    def test_corrupt_cross_provider_and_weak_records_cannot_authorize_reuse(self):
        base = self.verifier()
        proof = self.verify(base)["proof"]
        blob, = self.local.rglob("*.bin")
        copied = self.verifier(provider="different")
        binding = copied._binding("private-object", self.oid, len(self.body))
        _, other_path = copied.proof_store._location(binding)
        other_path.parent.mkdir(parents=True, exist_ok=True)
        other_path.write_bytes(blob.read_bytes())
        self.assertIsNone(copied.proof_store.load(binding))
        self.assertEqual(self.verify(copied)["method"], "whole_get")
        blob.write_bytes(b"broken cache")
        self.assertIsNone(base.proof_store.load(proof["binding"]))
        self.assertEqual(self.verify(self.verifier())["method"], "whole_get")
        self.etag = 'W/"weak"'
        self.assertEqual(self.verify(self.verifier())["method"], "whole_get")
        self.assertEqual(self.verify(self.verifier())["method"], "whole_get")

    @unittest.skipUnless(os.name == "nt", "Windows authenticated local store")
    def test_inside_project_or_interrupted_atomic_save_leaves_no_new_authority(self):
        self.verify(self.verifier())
        blob, = self.local.rglob("*.bin")
        original = blob.read_bytes()
        self.etag = '"second"'
        with patch.object(services, "write_bytes_atomic", side_effect=OSError("simulated storage interruption")):
            verifier = self.verifier()
            self.assertEqual(self.verify(verifier)["method"], "whole_get")
            self.assertEqual(verifier.metrics()["proof_write_failure_count"], 1)
        self.assertEqual(blob.read_bytes(), original)
        self.assertEqual(self.verify(self.verifier())["method"], "whole_get")
        with patch.object(control, "_local_state_root", return_value=self.project):
            verifier = self.verifier()
            self.assertEqual(self.verify(verifier)["method"], "whole_get")
            self.assertEqual(verifier.metrics()["proof_write_failure_count"], 1)
        self.assertFalse((self.project / "WOM").exists())
