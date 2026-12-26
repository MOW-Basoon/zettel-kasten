"""Whole-byte preservation proofs, bound to the response that supplied the bytes.

An ETag is a validator, never a content checksum. Persisted proofs are MAC-bound
with the existing archive key and are usable only after a conditional HEAD.
Missing/legacy/weak proofs require a streamed GET; no local object is restored.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import random
import re
import socket
import time
import urllib.error
from pathlib import Path

DOMAIN = b"wom-kit/remote-preservation-proof/v1\0"
SCHEMA = "wom-kit/remote-preservation-proof/v1"
# Bindings name the storage endpoint, bucket and region. Keep them under the
# private Git-ignored profile boundary; v0.4.38 proofs under receipts/ are not
# read (they are only an optimization and a fresh GET replaces them).
ROOT = "profiles/local/remote-byte-proofs"

_REMOTE_FAILURES = frozenset({"conditional_head_transport_error", "conditional_head_http_error",
    "conditional_head_validator_unavailable", "head_transport_error", "head_http_error",
    "get_transport_error", "get_http_error", "full_read_transport_error"})

_TRANSIENT_HTTP = (408, 429, 500, 502, 503, 504)
_MAX_READ_RETRIES = 2


def transient_read_exception(error):
    """Connection interruptions only. TLS, bad URLs and arbitrary I/O failures stay held."""
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return isinstance(error, (TimeoutError, ConnectionError, http.client.IncompleteRead))


def _retry_detail(result):
    if not isinstance(result, dict) or result.get("read_retryable") is False:
        return None
    wait = result.get("retry_after_seconds", 0)
    if type(wait) is not int or not 0 <= wait <= 2:
        return None
    reason = result.get("reason")
    if not isinstance(reason, str) or reason not in _REMOTE_FAILURES:
        return None
    status = result.get("http_status")
    if status is not None:
        if type(status) is int and status in _TRANSIENT_HTTP and reason.endswith("_http_error"):
            return {"provider_reason": reason, "http_status": status}
    elif reason.endswith("_transport_error"):
        return {"provider_reason": reason}
    return None


def _unavailable(result, reason):
    reported = result.get("reason")
    failure = {"state": "verification_unavailable", "reason":
               reported if isinstance(reported, str) and reported in _REMOTE_FAILURES else reason}
    status = result.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        failure["http_status"] = status
    return failure


def strong_etag(value):
    if isinstance(value, str) and re.fullmatch(r'"[\x21\x23-\x7e]+"', value):
        return value
    return None


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class ProofStore:
    """Private, immutable evidence. A lost key merely forces fresh byte proof."""
    def __init__(self, root, key_provider=None):
        self.root = Path(root)
        self.key_provider = key_provider
        self._claim = None
        self.capture_active_claim()

    def capture_active_claim(self):
        """Capture a fixed MAC capability for provider worker-thread callbacks.

        Context variables do not automatically cross thread boundaries. The
        captured exact claim still validates its archive and started state for
        every use, and becomes unusable after close/finalization.
        """
        from .operation_cancellation import ACTIVE_CLAIM
        from .exact_human_approval import _ClaimedExactHumanApproval
        active = ACTIVE_CLAIM.get()
        if type(active) is _ClaimedExactHumanApproval:
            active.remote_preservation_proof_mac(self.root, b"{}")
            self._claim = active

    def _mac(self, document):
        from .operation_cancellation import ACTIVE_CLAIM
        active = ACTIVE_CLAIM.get() or self._claim
        if active is not None:
            return active.remote_preservation_proof_mac(self.root, _canonical(document))
        from .exact_human_approval_workflow import _production_key_provider
        provider = self.key_provider or _production_key_provider()
        return provider.use_key(self.root,
            lambda key: hmac.new(bytes(key), DOMAIN + _canonical(document), hashlib.sha256).hexdigest(),
            create_if_missing=False)

    def _directory(self, binding):
        return ROOT + "/" + hashlib.sha256(_canonical(binding)).hexdigest()

    def load(self, binding):
        from . import archive_services as services
        directory = services.archive_internal_path(self.root, self._directory(binding))
        if not directory.exists():
            return None
        candidates = services.safe_archive_glob(directory, "*.json", self.root, recursive=False)
        for path in sorted(candidates, reverse=True):
            try:
                if path.is_symlink() or path.stat().st_size > 16384:
                    continue
                signed = json.loads(path.read_bytes())
                document, mac = signed["proof"], signed["mac"]
                if (document.get("schema") == SCHEMA and document.get("binding") == binding
                        and strong_etag(document.get("etag")) and document.get("execution_sha256")
                        and hmac.compare_digest(mac, self._mac(document))):
                    return document
            except Exception:
                continue
        return None

    def save(self, proof):
        from .object_storage_offload import _create_or_match_document
        from .operator_feedback_body import _require_effective_gitignore
        signed = {"proof": proof, "mac": self._mac(proof)}
        raw = _canonical(signed) + b"\n"
        if len(raw) > 16384:
            raise ValueError("remote_preservation_proof_too_large")
        name = hashlib.sha256(raw).hexdigest() + ".json"
        relative = self._directory(proof["binding"]) + "/" + name
        # Refuses (and the caller keeps only the in-run proof) unless the private
        # boundary is provably ignored and the path is untracked.
        _require_effective_gitignore(self.root, relative)
        _create_or_match_document(self.root, relative,
            raw, failure_code="object_storage_offload_receipt_conflict")


class ExecutionTransport:
    """Explicit single-run scope shared by composed official child writers."""
    def __init__(self, transport):
        import uuid
        self.transport = transport
        self.preservation_execution_token = "sha256:" + hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        self.preservation_execution_proofs = {}
    def __getattr__(self, name):
        attribute = getattr(self.transport, name)
        if callable(attribute) and re.match(r"(put|get|head|delete|list|copy)_", name):
            # v0.4.59 (letter 180): provider time in the activity work timing.
            from .work_timing import timed
            return timed("provider_request")(attribute)
        return attribute


class PreservationVerifier:
    """One execution's cache; lifetime must not cross an execution boundary."""
    def __init__(self, transport, *, store_ref, execution_sha256, proof_store=None, retry_transient_reads=False):
        self.transport = transport
        self.store_ref = store_ref
        self.execution_sha256 = getattr(transport, "preservation_execution_token", execution_sha256)
        self.proof_store = proof_store
        shared = getattr(transport, "preservation_execution_proofs", None)
        self.proofs = shared if isinstance(shared, dict) else {}
        self.retry_transient_reads = retry_transient_reads
        self.read_progress = None
        self.read_retry_count = 0
        self.presence_head_count = 0
        self.get_count = 0
        self.conditional_head_count = 0
        self.full_get_count = 0
        self.full_get_bytes = 0
        self.unmeasured_read_count = 0
        self.proof_reuse_count = 0
        self.proof_reuse_bytes = 0
        self.proof_write_count = 0
        self.proof_write_failure_count = 0
        self.same_execution_reuse_count = 0

    def metrics(self):
        """GET bodies and validator reuses, independent of physical copy counts.

        Incomplete downloads may have transferred bytes; never attribute their
        advertised full size to observed traffic.
        """
        return {"full_get_count": self.full_get_count, "full_get_bytes": self.full_get_bytes,
                "read_retry_count": self.read_retry_count,
                "unmeasured_read_count": self.unmeasured_read_count,
                "conditional_head_count": self.conditional_head_count, "proof_reuse_count": self.proof_reuse_count,
                "proof_reuse_bytes": self.proof_reuse_bytes, "proof_write_count": self.proof_write_count,
                "proof_write_failure_count": self.proof_write_failure_count,
                "same_execution_reuse_count": self.same_execution_reuse_count}

    def _binding(self, key, object_id, size):
        remote = getattr(self.transport, "preservation_binding", lambda: None)()
        binding = {"remote": remote, "store_ref": self.store_ref, "key": key, "object_id": object_id, "size": size}
        scope = getattr(self.proof_store, "scope_binding", None)
        if scope is not None:
            binding["migration_scope"] = scope
        return binding

    @staticmethod
    def _body_bytes(result):
        if (not isinstance(result, dict) or result.get("whole_get_attempted") is False
                or result.get("presence_state") == "absent"):
            return None
        if result.get("whole_get_attempted") is True:
            measured = result.get("whole_get_body_bytes")
            return measured if type(measured) is int and measured >= 0 else None
        if (type(result.get("size")) is int and result["size"] >= 0 and result.get("present") is True
                and result.get("verification_state") in (None, "complete")
                and isinstance(result.get("checksum_sha256"), str)
                and re.fullmatch("[a-f0-9]{64}", result["checksum_sha256"])):
            # The older transport contract likewise supplies a whole-body digest.
            return result["size"]
        return None

    def _measure_get(self, result):
        if result.get("whole_get_attempted") is False or result.get("presence_state") == "absent":
            return
        measured = self._body_bytes(result)
        if measured is not None or result.get("whole_get_attempted") is True:
            self.full_get_count += 1
        if measured is not None:
            self.full_get_bytes += measured
        else:
            self.unmeasured_read_count += 1

    def _read(self, operation, call, heartbeat, history):
        from .archive_services import _object_storage_backoff_ms
        from .operation_cancellation import OperationCancelled
        from .object_storage_preservation import _call_with_heartbeat

        report = self.read_progress

        def attempt():
            try:
                return report.observe(call) if report else call()
            except OperationCancelled:
                raise
            except Exception as error:
                if transient_read_exception(error):
                    return {"reason": operation + "_transport_error", "presence_state": "unavailable"}
                return None

        while True:
            if operation == "conditional_head":
                self.conditional_head_count += 1
            elif operation == "head":
                self.presence_head_count += 1
            else:
                self.get_count += 1
            if report:
                start = report.attempt(operation, len(history))
            result = _call_with_heartbeat(attempt, heartbeat=heartbeat)
            if report:
                report.received(start, self._body_bytes(result))
            if not self.retry_transient_reads or len(history) >= _MAX_READ_RETRIES:
                return result
            detail = _retry_detail(result)
            if detail is None:
                return result
            # The transport performs HEAD + streamed GET as one verification.
            # Discard the interrupted digest and start a new observation.
            if operation == "full_read":
                self._measure_get(result)
            if report:
                report.backoff(len(history) + 1)
            delay = _object_storage_backoff_ms(len(history), random.random) / 1000
            time.sleep(max(delay, result.get("retry_after_seconds", 0)))
            heartbeat()
            history.append(detail)
            self.read_retry_count += 1

    def read_presence(self, *, key, heartbeat):
        history = []
        result = self._read("head", lambda: self.transport.head_object(key=key, presence_only=True),
                            heartbeat, history)
        return result, history

    def verify(self, *, key, object_id, size, heartbeat=lambda: None, require_current=False):
        if (not isinstance(object_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", object_id)
                or type(size) is not int or size < 0):
            return {"state": "verification_unavailable"}
        binding = self._binding(key, object_id, size)
        token = hashlib.sha256(_canonical(binding)).hexdigest()
        # Revalidate against remote mutation without downloading the bytes again.
        cached = self.proofs.get(token)
        from_this_instance = cached is not None
        if cached is None and self.proof_store is not None and binding["remote"]:
            cached = self.proof_store.load(binding)
        conditional = getattr(self.transport, "head_object_if_match", None)
        history = []
        if cached is not None and strong_etag(cached.get("etag")) and conditional:
            check = self._read("conditional_head", lambda: conditional(key=key, etag=cached["etag"]),
                               heartbeat, history)
            if not isinstance(check, dict):
                check = {}
            if self.retry_transient_reads and check.get("http_status") == 404:
                return {"state": "absent", "http_status": 404, **({"retry_history": history} if history else {})}
            if (check.get("state") == "unchanged" and type(check.get("size")) is int
                    and check["size"] == size and check.get("etag") == cached["etag"]):
                self.proofs[token] = cached
                self.proof_reuse_count += 1
                self.proof_reuse_bytes += size
                return {"state": "verified_match", "method": "conditional_head", "proof": cached}
            if check.get("state") != "changed":
                failure = _unavailable(check, "conditional_head_unavailable")
                if history:
                    failure["retry_history"] = history
                return failure
        elif not require_current and from_this_instance and cached.get("execution_sha256") == self.execution_sha256:
            # No validator available: reuse only in this explicit execution.
            self.same_execution_reuse_count += 1
            return {"state": "verified_match", "method": "same_execution", "proof": cached}
        result = self._read("full_read", lambda: self.transport.head_object(key=key, presence_only=False),
                            heartbeat, history)
        outcome = self.accept(key=key, object_id=object_id, size=size, result=result)
        if history and outcome["state"] != "verified_match":
            outcome["retry_history"] = history
        return outcome

    def accept(self, *, key, object_id, size, result):
        """Record a just-completed whole GET from an existing upload writer."""
        binding = self._binding(key, object_id, size)
        token = hashlib.sha256(_canonical(binding)).hexdigest()
        if not isinstance(result, dict):
            self.unmeasured_read_count += 1
            return _unavailable({}, "full_read_unavailable")
        self._measure_get(result)
        if result.get("presence_state") == "absent" and result.get("present") is False:
            if self.retry_transient_reads and result.get("http_status") == 404:
                return {"state": "absent", "http_status": 404}
            return {"state": "absent"}
        if result.get("presence_state") != "present" or result.get("present") is not True:
            return _unavailable(result, "head_unavailable")
        if type(result.get("size")) is not int or result.get("verification_state") not in (None, "complete"):
            return _unavailable(result, "full_read_incomplete")
        if result["size"] != size:
            return {"state": "size_mismatch"}
        checksum = result.get("checksum_sha256")
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            return _unavailable(result, "full_read_checksum_unavailable")
        if not hmac.compare_digest(checksum, object_id[7:]):
            return {"state": "checksum_mismatch"}
        proof = {"schema": SCHEMA, "binding": binding, "sha256": checksum, "size": size,
                 "etag": strong_etag(result.get("whole_get_etag")), "execution_sha256": self.execution_sha256}
        self.proofs[token] = proof
        if self.proof_store is not None and binding["remote"] and proof["etag"]:
            try:
                self.proof_store.save(proof)
                self.proof_write_count += 1
            except Exception:
                # Failure to retain an optimization cannot invent cached proof.
                # The just-completed full GET is still valid for this execution.
                self.proof_write_failure_count += 1
        return {"state": "verified_match", "method": "whole_get", "proof": proof}


class RecordingTransport:
    """Retain the upload writer's own whole-GET evidence without a second GET."""
    def __init__(self, transport, verifier, expected):
        self.transport, self.verifier, self.expected = transport, verifier, expected
    def __getattr__(self, name):
        return getattr(self.transport, name)
    def head_object(self, *, key, presence_only=False):
        result = self.transport.head_object(key=key, presence_only=presence_only)
        if not presence_only and key in self.expected:
            oid, size = self.expected[key]
            self.verifier.accept(key=key, object_id=oid, size=size, result=result)
        return result


class PreservationQueryAdapter:
    def __init__(self, verifier):
        self.verifier = verifier
    def query(self, *, remote_key, expected_size, expected_sha256, heartbeat):
        from .object_storage_preservation import ObjectStorageRemoteQueryResult
        state = self.verifier.verify(key=remote_key, object_id="sha256:" + expected_sha256,
            size=expected_size, heartbeat=heartbeat)["state"]
        return ObjectStorageRemoteQueryResult(state,
            state not in {"absent", "verification_unavailable"},
            state in {"checksum_mismatch", "verified_match"}, state == "verified_match")
