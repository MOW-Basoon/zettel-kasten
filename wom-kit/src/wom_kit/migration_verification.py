"""Migration remote read estimates, authenticated proof lookup and private retries."""
from __future__ import annotations

from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import captured_copy_selection as paired
from .migration_remote_proof import MigrationProofStore
from .remote_preservation_proof import ProofStore


def candidates(inventory):
    return [*inventory["matches"], *(item for item in inventory["held"] if item.get("remote_check_only"))]


def objects(inventory):
    # An ambiguous object/key mapping is held before reaching this review.
    unique = {item["object_id"]: item for item in candidates(inventory)}
    return [unique[oid] for oid in sorted(unique)]


class VerificationProofs:
    """Use the restore verifier's original signed binding even for read-only reviews.

    A scoped migration proof is accepted only by its original store. Never
    transfer an archive MAC into a migration scope or promote a matching size
    to a proof. Both stores still require a fresh conditional HEAD.
    """

    def __init__(self, root, inventory, *, provider, persist, key_provider=None):
        self.archive = ProofStore(root, key_provider=key_provider)
        self.scoped = None
        self.storage = "archive" if persist else "read_only"
        self.reason = None if persist else ("single_copy_review" if inventory.get("single_copy_requested")
                                            else "archive_private_profile_not_confirmed_untracked")
        self.skipped = 0
        self.formal_keys = None
        batch = inventory.get("batch_git_evidence")
        formal = paired.captures(inventory)
        if not batch and (persist or not formal or inventory.get("single_copy_requested")):
            return
        try:
            if batch:
                project = Path(batch["project"])
            else:
                # Even when Git cannot authorize removal, this is a private
                # byte proof only. The pair selection's storage checks apply.
                blocker = paired.preview(root, inventory, False)["paired_review"]["selection_blocker"]
                if blocker:
                    self.reason = blocker
                    return
                project = paired._outside(inventory["folder"])
                self.formal_keys = {(item["object_id"], item["remote_key"], item["size"]) for item in formal
                                    if item.get("remote_check_only")}
            scoped = MigrationProofStore(root, project=project, provider=provider, key_provider=key_provider)
            # A path probe only. Never decrypt, sign, or create a file on dry-run.
            _, sample = scoped._location({})
            for directory in sample.parent.parents:
                if directory.exists():
                    activity._safe_path(directory)
                    if not directory.is_dir():
                        raise ValueError("migration_byte_proof_storage_unavailable")
                    break
        except (OSError, RuntimeError, ValueError):
            self.storage = "read_only"
            self.reason = "private_migration_proof_storage_unavailable"
        else:
            self.scoped = scoped
            self.scope_binding = scoped.scope_binding
            self.storage = "private_migration"
            self.reason = None

    def _writable(self, oid, key, size):
        return self.storage != "read_only" and (self.formal_keys is None or (oid, key, size) in self.formal_keys)

    def load(self, binding):
        if self.scoped is not None:
            if binding.get("migration_scope") != self.scope_binding:
                return None
            proof = self.scoped.load(binding)
            if proof is not None:
                return proof
            binding = {key: value for key, value in binding.items() if key != "migration_scope"}
        try:
            proof = self.archive.load(binding)
        except (OSError, RuntimeError, ValueError, services.ArchiveServiceError):
            return None
        if proof and proof.get("size") == binding["size"] and proof.get("sha256") == binding["object_id"][7:]:
            return proof
        return None

    def save(self, proof):
        binding = proof["binding"]
        if not self._writable(binding["object_id"], binding["key"], binding["size"]):
            self.skipped += 1
            raise ValueError("migration_proof_read_only")
        (self.scoped or self.archive).save(proof)

    def _has_candidate(self, binding):
        # File presence is only an estimate. An absent, damaged or untrusted
        # proof never removes an object from the maximum read budget.
        try:
            if self.scoped is not None:
                _, path = self.scoped._location({**binding, "migration_scope": self.scope_binding})
                if path.is_file() and not path.is_symlink():
                    return True
            directory = services.archive_internal_path(self.archive.root, self.archive._directory(binding))
            return directory.is_dir() and any(directory.glob("*.json"))
        except (OSError, RuntimeError, ValueError, services.ArchiveServiceError):
            return False

    def budget(self, items, *, remote, store_ref):
        possible = [item for item in items if self._has_candidate({
            "remote": remote, "store_ref": store_ref, "key": item["remote_key"],
            "object_id": item["object_id"], "size": item["size"]})]
        possible_bytes = sum(item["size"] for item in possible)
        read_only = [item for item in items if not self._writable(item["object_id"], item["remote_key"], item["size"])]
        return {
            "read_only_proof_count": len(read_only),
            "read_only_proof_bytes": sum(item["size"] for item in read_only),
            "private_storage_formal_captures_only": self.formal_keys is not None,
            "proof_storage": self.storage, "proof_storage_reason": self.reason,
            "proof_candidate_count": len(possible), "proof_candidate_bytes": possible_bytes,
            "proof_candidates_authenticated": False,
            "expected_full_read_bytes_if_candidates_unchanged": sum(item["size"] for item in items) - possible_bytes,
            "missing_proof_candidate_count": len(items) - len(possible),
            "full_read_reason": "no_matching_proof_file_or_authentication_or_current_validator_failed",
        }


def private_index(root, folder, destination, digest, items):
    path = Path(destination)
    # A Windows alternate data stream can be opened as a new file on an
    # existing object. A retry index must be a separate, ordinary file.
    if (":" in path.name or any(part.rstrip(" .").casefold() == ".git" for part in path.parts)
            or path.resolve().is_relative_to(Path(folder).resolve())):
        raise activity.ActivityCleanupError("migration_scope_invalid")
    # Deliberately omit local paths, remote keys, and authentication material.
    activity.write_private_plan({"root": root, "material": {
        "schema": "wom-kit/migration-remote-retry-index/v1", "plan_sha256": digest,
        "items": [{"item_number": number, "object_id": item["object_id"], "size": item["size"]}
                  for number, item in enumerate(items, 1)]}}, destination)


def retry_report(inventory, held, digest):
    """Identify unreadable objects by 1-based inclusive runs in one private plan."""
    failed = {item["object_id"] for item in held if item.get("remote_state") == "verification_unavailable"}
    if not failed:
        return {}
    ranges = []
    size = 0
    for number, item in enumerate(objects(inventory), 1):
        if item["object_id"] in failed:
            size += item["size"]
            if ranges and ranges[-1][1] + 1 == number:
                ranges[-1][1] = number
            else:
                ranges.append([number, number])
    return {"retry_plan_sha256": digest, "retry_item_ranges": ranges,
            "retry_unique_object_count": len(failed), "retry_unique_object_bytes": size}
