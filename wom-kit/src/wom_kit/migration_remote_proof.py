"""Sealed whole-object byte proofs for migration scopes outside the project."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import migration_review_control as control
from .exact_operation_manifest import _read_plain_file, _safe_regular_stat
from .remote_preservation_proof import ProofStore, SCHEMA, _canonical, strong_etag


_MAX_SEALED = 32 * 1024


class MigrationProofStore(ProofStore):
    """One replaceable proof per exact object. Losing a record requires re-verification."""

    def __init__(self, root, *, project, provider, key_provider=None):
        super().__init__(root, key_provider)
        self.project = Path(project).resolve(strict=True)
        archive = os.path.normcase(str(self.root.resolve(strict=True)))
        self.scope_binding = {"archive_path_sha256": hashlib.sha256(os.fsencode(archive)).hexdigest(),
                              "provider": provider}

    def _location(self, binding):
        base = activity._safe_path(control._local_state_root()).resolve(strict=True)
        token = hashlib.sha256(_canonical(binding)).hexdigest()
        path = base / "WOM" / "migration-byte-proofs" / self.scope_binding["archive_path_sha256"] / token[:2] / (token + ".bin")
        if path.is_relative_to(self.project) or path.is_relative_to(self.root.resolve(strict=True)):
            raise ValueError("migration_byte_proof_storage_inside_project")
        return base, path

    def load(self, binding):
        try:
            base, path = self._location(binding)
            if not os.path.lexists(path):
                return None
            with services._activity_group_bound_directory_chain(base, path.parent):
                sealed = _read_plain_file(path, max_bytes=_MAX_SEALED, heartbeat=lambda: None)
            envelope = json.loads(control._crypt(sealed, decrypt=True))
            proof = envelope["proof"]
            if (binding.get("migration_scope") == self.scope_binding and proof.get("schema") == SCHEMA
                    and proof.get("binding") == binding and proof.get("size") == binding["size"]
                    and proof.get("sha256") == binding["object_id"][7:] and strong_etag(proof.get("etag"))
                    and hmac.compare_digest(envelope["mac"], self._mac(proof))):
                return proof
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            # A damaged, inaccessible or unbound cache is never evidence.
            pass
        return None

    def save(self, proof):
        binding = proof["binding"]
        if binding.get("migration_scope") != self.scope_binding:
            raise ValueError("migration_byte_proof_scope_changed")
        base, path = self._location(binding)
        sealed = control._crypt(_canonical({"proof": proof, "mac": self._mac(proof)}), decrypt=False)
        if len(sealed) > _MAX_SEALED:
            raise ValueError("migration_byte_proof_too_large")
        with services._activity_group_bound_directory_chain(base, path.parent, create=True):
            try:
                existing = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not _safe_regular_stat(existing, max_bytes=_MAX_SEALED):
                    raise ValueError("migration_byte_proof_storage_unavailable")
            # A crash or competing writer can leave either complete record. A
            # freshly observed If-Match is required even for a valid older one.
            services.write_bytes_atomic(path, sealed)
