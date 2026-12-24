"""Open one verified remote Objet through an ephemeral SigV4 GET URL.

The signed URL is a bearer credential: it goes directly to the browser adapter,
never to stdout, receipts, exception text or a durable file. The existing exact
approval/session permission gate controls this egress. Signing is local; the
fresh whole-byte proof uses the existing authenticated S3 data plane.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
import re
import secrets
import stat
import webbrowser

from . import archive_services as services
from . import object_storage_cleanup as cleanup
from . import migration_review_control as user_control
from .exact_operation_manifest import exact_operation_writer_lock
from .operation_cancellation import OperationCancelled
from .operation_target_leases import TargetLeases
from .operator_feedback_body import _BodyContractError, _require_effective_gitignore

PLAN_SCHEMA = "wom-kit/object-storage-open-plan/v1"
RESULT_SCHEMA = "wom-kit/object-storage-open-result/v1"
DEFAULT_TTL_SECONDS = 900
_BROWSER_DELIVERY = {
    "delivery": "browser",
    "wom_managed_local_copy_created": False,
    "browser_cache_cleanup_guaranteed": False,
    "temporary_copy_policy": (
        "WOM passes a short-lived link directly to the browser. "
        "Browser downloads and cached copies can remain after the link expires."
    ),
}
INLINE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp",
                                "application/pdf", "audio/mpeg", "audio/ogg", "video/mp4", "video/webm"})


class ObjectStorageOpenError(services.ArchiveServiceError):
    def __init__(self, code="object_storage_open_invalid"):
        self.code = code if re.fullmatch(r"[a-z_]{1,96}", str(code)) else "object_storage_open_invalid"
        super().__init__(self.code)


def _prepare(root, *, object_id, store_ref, ttl_seconds, provider_kind, remote_binding):
    if (not isinstance(object_id, str) or not cleanup.OID.fullmatch(object_id)
            or type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 86400
            or provider_kind not in {"cloudflare-r2", "generic-s3"}):
        raise ObjectStorageOpenError()
    cleanup._store(store_ref)
    cleanup._binding(remote_binding)
    path = services.archive_internal_path(root, "objects/manifests/files.jsonl")
    try:
        if path.stat().st_size > cleanup.MAX_DOCUMENT:
            raise ObjectStorageOpenError()
        raw = path.read_bytes()
        rows = [cleanup._json(line) for line in raw.splitlines() if line.strip()]
    except Exception:
        raise ObjectStorageOpenError("object_storage_open_manifest_unreadable") from None
    candidates = []
    selected_sizes = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ObjectStorageOpenError("object_storage_open_manifest_invalid")
        if row.get("object_id") != object_id:
            continue
        size = row.get("size_bytes")
        if type(size) is int and size >= 0:
            selected_sizes.add(size)
        for location in row.get("locations", []) or []:
            if (isinstance(location, dict) and location.get("provider") == "object_storage"
                    and location.get("store_ref") == store_ref and location.get("provider_kind") == provider_kind
                    and location.get("availability") == "wom_uploaded"
                    and location.get("provider_confirmation_by_wom_kit") is True
                    and location.get("remote_key_verified") is True):
                key = cleanup._key(location.get("remote_key"))
                if type(size) is not int or size < 0:
                    raise ObjectStorageOpenError("object_storage_open_identity_missing")
                candidate = {"remote_key": key, "object_id": object_id, "size": size}
                mime = row.get("mime")
                if isinstance(mime, str) and mime in INLINE_MEDIA_TYPES:
                    candidate["inline_media_type"] = mime
                if candidate not in candidates:
                    candidates.append(candidate)
    if not candidates and len(selected_sizes) == 1:
        from .object_storage_restore import _pending_adoption_hints

        if _pending_adoption_hints(root, {object_id: next(iter(selected_sizes))},
                                   provider_kind=provider_kind, store_ref=store_ref):
            raise ObjectStorageOpenError("object_storage_open_adoption_projection_pending")
    if len(candidates) != 1:
        raise ObjectStorageOpenError("object_storage_open_remote_location_ambiguous" if candidates else "object_storage_open_remote_location_missing")
    target = candidates[0]
    cleanup.assert_remote_available(root, store_ref=store_ref, remote_key=target["remote_key"], object_id=object_id)
    from .object_storage_setup_registration import validate_object_storage_setup_evidence
    setup = validate_object_storage_setup_evidence(root, provider_kind=provider_kind, store_ref=store_ref)
    # Setup registration binds the selected store. Live identity is checked by
    # the credential resolver/transport and the full GET, not a declared URL.
    binding = {"schema": PLAN_SCHEMA, "archive_identity_sha256": cleanup._archive_identity(root),
               "manifest_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(), "target": target,
               "provider_kind": provider_kind, "store_ref": store_ref, "ttl_seconds": ttl_seconds, "remote_binding": remote_binding,
               "setup_evidence_sha256": cleanup._digest(setup.public_document()), "delivery": "browser"}
    return target, binding


def plan_open(archive_root, *, object_id, store_ref, remote_binding, ttl_seconds=DEFAULT_TTL_SECONDS, provider_kind="cloudflare-r2"):
    root = cleanup._root(archive_root)
    target, binding = _prepare(root, object_id=object_id, store_ref=store_ref, ttl_seconds=ttl_seconds, provider_kind=provider_kind, remote_binding=remote_binding)
    return {"schema": PLAN_SCHEMA, "ok": True, "blockers": [], "state": "ready", "plan_sha256": cleanup._digest(binding),
            "ttl_seconds": ttl_seconds, **_BROWSER_DELIVERY, "whole_get_required": True,
            "private_values_echoed": False, "signed_url_returned": False}


def presign_get(transport, *, key, ttl_seconds, now=None, inline_media_type=None):
    """SigV4 query authentication using the existing transport's signing helpers.

    Only this local adapter accesses signing material. It accepts the already
    resolved transport, never a path/token reference or a provider control API.
    """
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 86400:
        raise ObjectStorageOpenError("object_storage_open_ttl_invalid")
    cleanup._key(key)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ObjectStorageOpenError("object_storage_open_time_invalid")
    now = now.astimezone(timezone.utc)
    try:
        remote = cleanup._binding(transport.preservation_binding())
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        scope = services._sigv4_scope(amz_date, remote["region"], remote["service"])
        query = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": transport._access_key_id + "/" + scope,
                 "X-Amz-Date": amz_date, "X-Amz-Expires": str(ttl_seconds), "X-Amz-SignedHeaders": "host"}
        if inline_media_type in INLINE_MEDIA_TYPES:
            query["response-content-type"] = inline_media_type
            query["response-content-disposition"] = "inline"
        uri = services._sigv4_canonical_uri(remote["bucket"] + "/" + key)
        block, signed = services._sigv4_canonical_headers({"host": remote["endpoint_host"]})
        canonical = services._sigv4_canonical_request("GET", uri, services._sigv4_query_encode(query), block, signed, services.SIGV4_UNSIGNED_PAYLOAD)
        string_to_sign = services._sigv4_string_to_sign(amz_date, scope, canonical)
        signing_key = services._sigv4_signing_key(transport._secret_access_key, amz_date[:8], remote["region"], remote["service"])
        query["X-Amz-Signature"] = services._sigv4_signature(signing_key, string_to_sign)
        return "https://" + remote["endpoint_host"] + uri + "?" + services._sigv4_query_encode(query)
    except Exception:
        raise ObjectStorageOpenError("object_storage_open_signing_failed") from None


def _receipt_relative(digest):
    return "profiles/local/remote-open/" + digest[7:] + ".json"


def _receipt_location(root, documents):
    try:
        for document in documents:
            _require_effective_gitignore(root, _receipt_relative(cleanup._digest(document)))
        return None
    except _BodyContractError as error:
        if error.code != "feedback_body_request_not_ignored" or os.name != "nt":
            raise
    # In a project with an empty Git marker we cannot establish a private
    # archive destination. Keep its audit outside that entire project.
    for parent in (root, *root.parents):
        marker = parent / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 1024:
            with os.scandir(marker) as entries:
                if next(entries, None) is None:
                    return parent
        break
    raise ObjectStorageOpenError("object_storage_open_receipt_unavailable")


def _save_receipt(root, project, digest, name, document, key_provider):
    if name == "open-result":
        if project is not None:
            pending = user_control.read(root, digest, "open-intent", key_provider=key_provider)
        else:
            pending = cleanup._load_signed(root, _receipt_relative(digest), key_provider)
        if cleanup._digest(pending) != digest:
            raise ObjectStorageOpenError("object_storage_open_receipt_unavailable")
    if project is not None:
        user_control.save(root, digest, name, document, outside=project, key_provider=key_provider)
    else:
        relative = _receipt_relative(cleanup._digest(document))
        cleanup._save_signed(root, relative, document, key_provider)
        if cleanup._load_signed(root, relative, key_provider) != document:
            raise ObjectStorageOpenError("object_storage_open_receipt_unavailable")


def execute_open_approved(archive_root, *, object_id, store_ref, remote_binding, expected_plan_sha256, reviewed_by,
                          exact_human_approval_claim, expected_exact_approval_plan_sha256,
                          expected_exact_approval_target_binding_sha256, transport_factory,
                          ttl_seconds=DEFAULT_TTL_SECONDS, provider_kind="cloudflare-r2",
                          deliver=None, signer=None, key_provider=None, now=None, heartbeat=lambda: None):
    root = cleanup._root(archive_root)
    cleanup._authorize(root, operation="object_storage_open", reviewed_by=reviewed_by,
                       exact_human_approval_claim=exact_human_approval_claim, expected_plan_sha256=expected_plan_sha256,
                       expected_exact_approval_plan_sha256=expected_exact_approval_plan_sha256,
                       expected_exact_approval_target_binding_sha256=expected_exact_approval_target_binding_sha256)
    target, binding = _prepare(root, object_id=object_id, store_ref=store_ref, ttl_seconds=ttl_seconds, provider_kind=provider_kind, remote_binding=remote_binding)
    if cleanup._digest(binding) != expected_plan_sha256:
        raise ObjectStorageOpenError("object_storage_open_plan_changed")
    with TargetLeases(root, [("object", object_id)], heartbeat=heartbeat):
        with exact_operation_writer_lock(root):
            target, fresh = _prepare(root, object_id=object_id, store_ref=store_ref, ttl_seconds=ttl_seconds, provider_kind=provider_kind, remote_binding=remote_binding)
            if cleanup._digest(fresh) != expected_plan_sha256:
                raise ObjectStorageOpenError("object_storage_open_plan_changed")
        transport = transport_factory()
        if transport.preservation_binding() != remote_binding:
            raise ObjectStorageOpenError("object_storage_open_remote_binding_changed")
        status, _etag = cleanup._proof(transport, target)
        if status != "verified":
            return {"schema": RESULT_SCHEMA, "ok": False, "state": "review_required", "reason_codes": [status],
                    "private_values_echoed": False, "signed_url_returned": False}
        heartbeat()
        signing_time = now or datetime.now(timezone.utc)
        if signing_time.tzinfo is None:
            raise ObjectStorageOpenError("object_storage_open_time_invalid")
        options = {"key": target["remote_key"], "ttl_seconds": ttl_seconds, "now": signing_time}
        if signer is None and "inline_media_type" in target:
            options["inline_media_type"] = target["inline_media_type"]
        url = (signer or presign_get)(transport, **options)
        # No arbitrary URL scheme enters the browser even when an adapter is injected.
        from urllib.parse import urlsplit
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != transport.preservation_binding()["endpoint_host"]:
            raise ObjectStorageOpenError("object_storage_open_signing_failed")
        expires = (signing_time + timedelta(seconds=ttl_seconds)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        base = {"plan_sha256": expected_plan_sha256, "object_id": object_id, "expires_at": expires,
                "ttl_seconds": ttl_seconds, "signed_url_retained": False, "remote_bytes_verified": True}
        intent = {**base, "schema": "wom-kit/object-storage-open-intent/v1", "attempt_id": secrets.token_hex(16)}
        digest = cleanup._digest(intent)
        receipts = {opened: {**base, "schema": "wom-kit/object-storage-open-receipt/v1",
                             "intent_sha256": digest, "opened": opened} for opened in (True, False)}
        public = {"schema": RESULT_SCHEMA, **_BROWSER_DELIVERY, "expires_at": expires, "ttl_seconds": ttl_seconds,
                  "remote_bytes_verified": True, "signed_url_returned": False, "private_values_echoed": False}
        try:
            with exact_operation_writer_lock(root):
                project = _receipt_location(root, (intent, *receipts.values()))
                _save_receipt(root, project, digest, "open-intent", intent, key_provider)
        except OperationCancelled:
            raise
        except (OSError, ValueError, RuntimeError, services.ArchiveServiceError):
            return {**public, "ok": False, "state": "receipt_unavailable", "receipt_recorded": False,
                    "browser_dispatched": False}
        try:
            delivered = bool((deliver or webbrowser.open)(url))
        except Exception:
            delivered = False
        finally:
            del url
        state = "browser_opened" if delivered else "browser_delivery_failed"
        try:
            with exact_operation_writer_lock(root):
                _save_receipt(root, project, digest, "open-result", receipts[delivered], key_provider)
        except OperationCancelled:
            raise
        except (OSError, ValueError, RuntimeError, services.ArchiveServiceError):
            return {**public, "ok": False, "state": state + "_receipt_unconfirmed", "receipt_recorded": False,
                    "browser_dispatched": True}
        return {**public, "ok": delivered, "state": state, "receipt_recorded": True, "browser_dispatched": True}
