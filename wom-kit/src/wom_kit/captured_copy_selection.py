"""Private review of formal pairs when the project cannot host a selection."""
from __future__ import annotations

import os
from pathlib import Path

from . import activity_cleanup as activity
from . import migration_review_control as control
from . import object_storage_cleanup as cleanup

SCHEMA = "wom-kit/captured-copy-review/v1"


def captures(inventory):
    return [item for item in inventory["held"] if item.get("formal_capture")]


def _outside(folder):
    # A failed inventory may not have proved even the project root. Never
    # place controls in a source or one of its enclosing repositories.
    outside = Path(folder).resolve(strict=True)
    for parent in outside.parents:
        if os.path.lexists(parent / ".git"):
            outside = parent
    return outside


def preview(root, inventory, persist):
    items = captures(inventory)
    if not items:
        return {}
    reason = None
    storage = "archive_private"
    if inventory.get("single_copy_requested"):
        reason = "standalone_git_review_cannot_release_formal_capture"
    elif not persist:
        storage = "windows_user_encrypted"
        try:
            _, path = control._location(root, "sha256:" + "0"*64, "paired-selection")
            if path.is_relative_to(_outside(inventory["folder"])) or path.is_relative_to(root.resolve()):
                reason = "paired_control_inside_project"
        except (OSError, RuntimeError, ValueError):
            reason = "paired_control_unavailable"
    return {"paired_review": {
        "formal_copy_count": len(items), "formal_copy_bytes": sum(item["size"] for item in items),
        "selection_storage": None if reason else storage, "selection_blocker": reason,
        "requires_verified_match": True, "requires_registered_location": True,
        "requires_present_managed_copy": True, "standalone_removal_allowed": False,
        "git_review_required": bool(inventory.get("git_protection")),
    }}


def issue(root, scope, inventory, review_digest, archive_digest):
    """Issue no standalone authority, even in a mixed legacy/capture batch."""
    items = captures(inventory)
    if not items:
        return None, None
    if archive_digest:
        return archive_digest, None
    reason = preview(root, inventory, False)["paired_review"]["selection_blocker"]
    if reason:
        return None, reason
    if not any(item.get("remote_state") == "verified_match" for item in items):
        return None, "no_verified_formal_copy"
    subset = {"held": items, "matches": [], "git_protection": inventory.get("git_protection")}
    if denied := inventory.get("pair_git_denied"):
        subset["pair_git_denied"] = denied
    if signed := inventory.get("pair_git_evidence"):
        subset["pair_git_evidence"] = signed
    document = {"schema": SCHEMA, "scope": scope, "review_sha256": review_digest, "inventory": subset}
    if len(activity.encoded(document)) + 128 > cleanup.MAX_DOCUMENT:
        return None, "paired_selection_too_large"
    digest = activity.digest(document)
    try:
        control.save(root, digest, "paired-selection", document, outside=_outside(scope["folder"]))
    except (ValueError, RuntimeError, OSError, cleanup.ObjectStorageCleanupError):
        return None, "paired_control_unavailable"
    return digest, None


def load(root, digest):
    """Only the paired preview and its exact writer may consume this record."""
    from . import migration_offload as migration

    directory = migration._selection_directory(digest)
    relative = directory + "/selection.json"
    from .archive_services import archive_internal_path
    if os.path.lexists(archive_internal_path(root, relative)):
        migration._require_private_path(root, relative)
        record = cleanup._load_signed(root, relative)
        schema = "wom-kit/migration-offload-verified/v1"
    else:
        record = control.read(root, digest, "paired-selection", optional=True)
        schema = SCHEMA
    if (not record or record.get("schema") != schema or activity.digest(record) != digest
            or record.get("parent_selection_sha256")):
        raise migration.MigrationOffloadError("migration_scope_invalid")
    scope = record["scope"]
    if schema == SCHEMA and (record["inventory"]["matches"] or not captures(record["inventory"])):
        raise migration.MigrationOffloadError("migration_scope_invalid")
    if schema == SCHEMA or "pair_key_map" in scope:
        if migration._key_map_sha256(activity._safe_path(scope["pair_key_map"])) != scope["pair_key_map_sha256"]:
            raise migration.MigrationOffloadError("migration_selection_scope_changed")
    return record


class PairReceipts:
    def __init__(self, root, record, directory):
        self.root = root
        self.directory = directory
        self.outside = _outside(record["scope"]["folder"]) if record["schema"] == SCHEMA else None

    def completed(self, token):
        return self._read(token, "done")

    def intent(self, token):
        return self._read(token, "intent")

    def _read(self, token, phase):
        if self.outside:
            return control.read(self.root, token, "paired-" + phase, optional=True)
        from .archive_services import archive_internal_path
        relative = self.directory + "/paired-" + token[7:] + "-" + phase + ".json"
        if os.path.lexists(archive_internal_path(self.root, relative)):
            return cleanup._load_signed(self.root, relative)
        return None

    def save(self, token, phase, receipt):
        if self.outside:
            control.save(self.root, token, "paired-" + phase, receipt, outside=self.outside)
        else:
            relative = self.directory + "/paired-" + token[7:] + "-" + phase + ".json"
            cleanup._save_signed(self.root, relative, receipt)
