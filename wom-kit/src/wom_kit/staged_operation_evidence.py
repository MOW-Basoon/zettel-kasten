"""Complete output reconciliation for staged copies. No network or journal writes."""
from __future__ import annotations

import hashlib
import os
import stat

from . import activity_cleanup as activity
from . import archive_services as services
from . import migration_offload as migration
from . import migration_review_control as controls
from . import object_storage_cleanup as storage
from . import operation_control as operations
from . import staged_migration_evidence as dependencies


def _require(condition):
    if not condition:
        raise ValueError("staged_operation_evidence_unavailable")


def _identity(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_ino
             and not getattr(info, "st_file_attributes", 0) & 1024)
    return (*services._staged_cleanup_stat_identity(info), info.st_ctime_ns)


def _envelope(result, record, relative):
    execution, artifact = result["cli_execution"], result["cli_output_artifact"]
    _require(execution.get("error") is None and result.get("error") is None
             and artifact.get("path", relative) == relative
             and artifact.get("result_artifact_written", True) is True
             and result.get("result_artifact_written", True) is True
             and result.get("operation_ref", record["operation_ref"]) == record["operation_ref"])
    for metadata in (artifact["operation"], result.get("operation", artifact["operation"])):
        for name in ("operation_ref", "operation_kind", "root_ref", "output_ref", "control_digest"):
            _require(metadata[name] == record[name])
    for key in ("recovery_required", "requires_recovery", "needs_recovery", "resume_required",
                "outcome_requires_reconciliation", "needs_reconciliation",
                "post_update_attention_required", "cancel_requested"):
        _require(result.get(key, False) is False)


def _consistent(result, record):
    _require(result.get("effects_state") != "unknown" and result.get("local_effects_state") != "unknown"
             and not result.get("exact_human_approval_reconciliation", {}).get("required"))
    if record["terminal"]:
        # This result is pinned by the completed journal, including its exit
        # code. It may record a prior deletion or a failed attempt.
        return
    for key in ("deleted_count", "local_bytes_freed"):
        _require(type(result.get(key, 0)) is int and result.get(key, 0) == 0)
    _require(not result.get("blockers") and result.get("effects_state", "none") == "none"
             and result.get("local_effects_state", "none") == "none"
             and result.get("exact_human_approval", {}).get("status", "succeeded") == "succeeded")


def _verified(status, record):
    result, control = status["result"], status["control"]
    return (
        status["ok"] is True and status["terminal"] is True and not status["blockers"]
        and status["state"] == "completed_result_available"
        and status["terminal_source"] == ("journal_and_complete_output" if record["terminal"]
                                          else "complete_output_reconciliation")
        and status["run_id"] == record["run_id"] and status["operation_kind"] == record["operation_kind"]
        and status["operation_ref"] == record["operation_ref"]
        and control["control_digest"] == record["control_digest"]
        and control["recovery_required"] is False and not control.get("cancel_requested")
        and not control.get("cancel_acknowledged")
        and result["binding_verified"] is True and result["available"] is True
        and (record["terminal"] or (result["ok"] is True and result["exit_code"] == 0))
    )


class Review:
    """One lifetime per scan. Re-open signed evidence on every new invocation."""

    def __init__(self, root):
        self.root = root
        self.holds = []
        self.protected = set()
        self.proofs = {}
        self.watched = {}
        self._documents = {}
        self.protected_objects = set()
        self.comparison = None
        self._history = []
        self.known_selections = set()
        self._watches = []

    def hold(self, ref, reason):
        item = {"reason_code": reason}
        if isinstance(ref, str) and operations.OPERATION_REF_RE.fullmatch(ref):
            command = f"archive operation-control . --operation-ref {ref} --dry-run --format json --action "
            item.update(operation_ref=ref, status_command=command + "status",
                        recovery_plan_command=command + "recovery-plan")
        self.holds.append(item)

    def _read(self, digest, name):
        _require(isinstance(digest, str) and services.SHA256_REF_RE.fullmatch(digest))
        key = digest, name
        if key in self._documents:
            return self._documents[key]
        if name == "selection":
            # Match the storage layouts of cleanup_selection. Never fall back
            # to an unsigned document when the primary store is unreadable.
            relative = migration._selection_directory(digest) + "/selection.json"
            path = self.root / relative
            if os.path.lexists(path):
                before = _identity(path)
                document = storage._load_signed(self.root, relative)
            else:
                _, path = controls._location(self.root, digest, name)
                if not os.path.lexists(path):
                    return self._read(digest, "batch-selection")
                before = _identity(path)
                document = controls.read(self.root, digest, name)
        else:
            _, path = controls._location(self.root, digest, name)
            before = _identity(path)
            document = controls.read(self.root, digest, name)
        _require(_identity(path) == before and activity.digest(document) == digest)
        self.watched[path] = before
        self._documents[key] = document
        return document

    def reconcile(self, record):
        ref = record["operation_ref"]
        if record.get("recovery_required") or record["operation_kind"] != "object_storage_offload":
            self.hold(ref, "recovery_required" if record.get("recovery_required") else "unverified_operation")
            return
        matches = []
        status = operations._inspect_operation(self.root, ref, private_matches=matches)
        if not _verified(status, record) or len(matches) != 1:
            self.hold(ref, "unsuccessful_result" if status["state"] == "completed_result_available" else status["state"])
            return
        match, = matches
        path = match["_private_output_path"]
        before = _identity(path)
        _require(before[2] == match["bytes"] and before[2] <= operations.MAX_RESULT_BYTES)
        # Recheck named bytes after status; the ordinary CLI JSON decoder
        # does not reject repeated keys. Never accept an ambiguous artifact.
        with path.open("rb") as stream:
            raw = stream.read(match["bytes"] + 1)
        _require(_identity(path) == before and len(raw) == match["bytes"]
                 and "sha256:" + hashlib.sha256(raw).hexdigest() == match["sha256"])
        payload = services._staged_cleanup_strict_json_object(raw)
        _require(payload and payload == match["_private_payload"])
        _envelope(payload, record, path.relative_to(self.root).as_posix())
        from . import staged_migration_reconciliation as comparisons
        kind = comparisons.classify(record, status["result"], payload)
        for key in ("selection_sha256", "parent_selection_sha256", "ready_selection_sha256"):
            sha = payload.get(key)
            if isinstance(sha, str) and services.SHA256_REF_RE.fullmatch(sha):
                self.known_selections.add(sha)
        if kind in (None, "cleanup"):
            _consistent(payload, record)
            self.protected.update(self._paths(record, payload))
        if kind is not None:
            self._history.append((kind, record, payload))
        self.watched[path] = before
        self.proofs[ref] = activity.digest([record["record_sha256"], match["sha256"], before])

    def _paths(self, record, payload):
        if record["terminal"]:
            # Completed writers can still own a partial selection. Only use
            # their pinned output to add protections, never to release a hold.
            return dependencies.journal_paths(self.root, payload, self._read)
        return dependencies.protected_paths(self.root, payload, self._read)

    def finish(self, request):
        from . import staged_migration_reconciliation as comparisons
        comparisons.finish(self, self._history, request)

    def monitor(self, directory, paths):
        from . import migration_batch_change_guard as changes
        directory = activity._safe_path(directory)
        _require(directory.resolve(strict=True) == directory)
        targets = set(paths)
        parents = {p for target in targets for p in target.parents if p != directory and p.is_relative_to(directory)}
        self._watches.append((changes._Watch(changes._api(), directory), activity._directory_state(directory),
                              targets, parents))

    def close(self):
        while self._watches:
            self._watches.pop()[0].close()

    def unchanged(self):
        for watch, original, targets, parents in self._watches:
            if activity._directory_state(watch.directory) != original:
                return False
            if any(p in targets or (action != 3 and p in parents) for action, p in watch.changes()):
                return False
        return all(_identity(path) == expected for path, expected in self.watched.items())
