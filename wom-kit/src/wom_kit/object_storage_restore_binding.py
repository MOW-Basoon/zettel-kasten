"""Authenticate the physical managed file created by a verified ledger restore."""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

from . import archive_services as services
from . import object_storage_cleanup as cleanup
from . import object_storage_restore as restore


LEDGER_SOURCE = "prehashed_external_objet_ledger"
# Snapshot and provider-recovery writers rely on their local originals.
OFFLOADABLE_PROVENANCE_SOURCES = frozenset({"b4_local_objet_capture", "tiro_lossless_recovery_bundle_capture"})


def provenance_sources(group):
    sources = set()
    for row in group:
        provenance = row.get("provenance")
        sources.add(str(provenance.get("source") or "") if isinstance(provenance, dict) else "")
    return sources


def ledger_row(group):
    if len(group) == 1 and isinstance(group[0].get("provenance"), dict):
        row = group[0]
        provenance = row["provenance"]
        store_kind = provenance.get("store_kind")
        digest = str(row.get("object_id", "")).removeprefix("sha256:")
        if (provenance.get("source") == LEDGER_SOURCE and isinstance(store_kind, str)
                and store_kind in services.PREHASHED_OBJET_LEDGER_STORE_KINDS
                and re.fullmatch("[a-f0-9]{64}", digest)
                and row.get("logical_key") == f"objects/external/prehashed/{store_kind}/{digest[:2]}/{digest}"):
            return row
    return None


def physical_identity(path):
    info = restore._plain_regular_file_info(path)
    if info is None or not info.st_ino or not info.st_dev or info.st_nlink != 1:
        return None
    return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "birthtime_ns": getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else None}


def _relative(receipt_relative):
    return "profiles/local/exact-operations/restored-managed-copies/" + Path(receipt_relative).name


def private_record_available(root, receipt_relative):
    from .operator_feedback_body import _require_effective_gitignore
    try:
        relative = _relative(receipt_relative)
        services.archive_internal_path(root, relative)
        _require_effective_gitignore(root, relative)
    except (services.ArchiveServiceError, ValueError, RuntimeError, OSError):
        return False
    return True


def _document(root, receipt_relative, receipt, row, identity):
    return {"schema_version": "wom-kit/restored-managed-copy/v0.1",
            "archive_identity": cleanup._archive_identity(root),
            "object_id": receipt["object_id"], "managed_path": restore._logical_key(receipt["object_id"]),
            "source_logical_key_sha256": restore._sha(row["logical_key"]),
            "receipt_relative": receipt_relative, "receipt_sha256": restore._sha(receipt),
            "provenance_sha256": restore._sha(row["provenance"]), "physical_identity": identity}


def _protected_source(root, destination):
    # A profile entry can still name the physical source even if its public
    # inventory was removed. Do not silently interpret malformed entries as empty.
    bindings = services.load_source_bindings(root).get("sources")
    if not isinstance(bindings, list) or not all(
        isinstance(item, dict) and isinstance(item.get("source_id"), str) and isinstance(item.get("root_ref"), str)
        for item in bindings
    ):
        return True
    if services.local_path_inside_registered_source_root(root, destination):
        return True
    profile = services.archive_internal_path(root, services.SOURCE_ROOTS_LOCAL_PROFILE)
    try:
        profile.lstat()
    except FileNotFoundError:
        return False
    from .exact_operation_manifest import _read_plain_file
    raw = _read_plain_file(profile, max_bytes=8 * 1024 * 1024, heartbeat=lambda: None)
    doc = services.load_approval_yaml_without_duplicate_keys(raw.decode("utf-8-sig"))
    if not isinstance(doc, dict) or not isinstance(doc.get("sources"), dict):
        return True
    for item in doc["sources"].values():
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return True
        source = Path(item["path"])
        if not source.is_absolute() or destination.is_relative_to(source.resolve()):
            return True
    return False


def record(root, spec, receipt, row, promoted_identity):
    if not promoted_identity or receipt["restore_status"] != restore.STATUS_BYTES_RESTORED:
        return False
    try:
        destination = services.archive_internal_path(root, spec.local_relative)
        if physical_identity(destination) != promoted_identity:
            return False
        document = _document(root, spec.receipt_relative, receipt, row, promoted_identity)
        relative = _relative(spec.receipt_relative)
        cleanup._save_signed(root, relative, document)
        return cleanup._load_signed(root, relative) == document
    except (services.ArchiveServiceError, KeyError, TypeError, ValueError, RuntimeError, OSError, yaml.YAMLError):
        return False


def read(root, row, *, object_id, size, provider, store, remote_key, expected_identity=None):
    """An inaccessible receipt, altered provenance, or replacement is never authority."""
    try:
        local = [item for item in restore._locations(row) if item.get("provider") == "local"]
        logical_key = restore._logical_key(object_id)
        # A ledger's logical key identifies the external source. Only the active
        # local location below identifies the managed file produced by restore.
        if (len(local) != 1 or local[0].get("path") != logical_key
                or local[0].get("availability") != "available"):
            return None
        relative = local[0].get("restore_receipt_ref")
        if not isinstance(relative, str) or not relative.startswith(restore.RECEIPT_ROOT + "/"):
            return None
        # Validate the entire reference before reading it, including its digest and filename.
        suffix = relative.removeprefix(restore.RECEIPT_ROOT + "/")
        if not re.fullmatch(re.escape(object_id.removeprefix("sha256:")) + r"\.[a-f0-9]{16}\.json", suffix):
            return None
        receipt, _ = cleanup._read(root, relative)
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("remote_verification"), dict)
                or receipt.get("schema_version") != restore.RECEIPT_SCHEMA
                or receipt.get("object_id") != object_id or receipt.get("size_bytes") != size
                or receipt.get("provider_kind") != provider or receipt.get("store_ref") != store
                or receipt.get("remote_key_sha256") != restore._sha(remote_key)
                or receipt.get("remote_source_kind") != restore.REMOTE_SOURCE_WOM_UPLOADED
                or receipt.get("mode") != restore.MODE_RESTORE
                or receipt.get("restore_status") != restore.STATUS_BYTES_RESTORED
                or receipt.get("remote_verification", {}).get("state") != "verified_match"):
            return None
        destination = services.archive_internal_path(root, logical_key)
        if _protected_source(root, destination):
            return None
        identity = expected_identity if expected_identity is not None else physical_identity(destination)
        if not identity:
            return None
        expected = _document(root, relative, receipt, row, identity)
        if cleanup._load_signed(root, _relative(relative)) == expected:
            return restore._sha(expected)
    except (services.ArchiveServiceError, KeyError, TypeError, ValueError, RuntimeError, OSError, yaml.YAMLError):
        pass
    return None
