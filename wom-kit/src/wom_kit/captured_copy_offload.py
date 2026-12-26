"""Pair reviewed migration copies with formal managed objects for one exact offload.

The verification selection authenticates the old key and external path. The
offload manifest independently binds the reviewed pair, both file identities,
capture and intake records. Neither an upload declaration nor a matching size
authorizes removal. This writer runs inside the managed offload's object lease
and archive writer lock, after a new full remote read.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
import stat

from . import activity_cleanup as activity
from . import captured_copy_git as pair_git
from . import captured_copy_selection as paired
from . import archive_services as services
from . import migration_offload as migration
from . import object_storage_cleanup as cleanup
from . import object_storage_offload as offload
from . import object_storage_preservation as preservation
from . import object_storage_restore as restore
from . import staged_cleanup_evidence as evidence
from .cleanup_stream_guard import stream_hold_reason
from .legacy_cleanup_bound_delete import _delete_exact_approved_file
from .object_storage_scope import ObjectScope


def _require(ok, reason="migration_captured_pair_changed"):
    if not ok:
        raise migration.MigrationOffloadError(reason)


def _absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _staged(root, row):
    source = row["provenance"]
    name = source.get("source_staged_path")
    if not isinstance(name, str) or not name or services.normalize_archive_relative_path(name) != name:
        raise ValueError("capture_path_unverified")
    if services.objet_capture_path_chain_blockers(root, name):
        raise ValueError("capture_path_unverified")
    return root / name


def _capture_proof(root, row, item, captures, *, expected_identity=None):
    oid = item["object_id"]
    source = row.get("provenance") or {}
    logical = restore._logical_key(oid)
    _require(source.get("source") == "b4_local_objet_capture"
             and source.get("approved_object_id") == oid and row.get("logical_key") == logical
             and row.get("size_bytes") == item["size"], "capture_definition_unverified")
    proof = captures.proof(oid)
    _require(proof, "capture_receipt_unverified")
    managed = services.archive_internal_path(root, logical)
    identity = offload._file_identity(managed)
    _require(identity and identity["size"] == item["size"] and
             (expected_identity is None or identity == expected_identity), "managed_copy_unverified")
    _require(any(identity[k] != item["state"]["identity"][k] for k in ("device", "inode")),
             "migration_copy_is_managed")
    return activity.digest([source, proof, identity, item])


def _candidates(record):
    return [item for item in record["inventory"]["held"]
            if item.get("reason") == "protected_provenance"
            and item.get("remote_check_only") is True
            and item.get("remote_state") == "verified_match"]


def _local_checks(root, scope, items, signed=None):
    folder = Path(scope["folder"])
    _require(activity._directory_state(folder) == scope["folder_state"], "migration_source_root_changed")
    inventory = migration.protect_local_references(root, {
        "folder": str(folder), "matches": items, "held": [],
    })
    pair_git.reconsider(root, folder, signed, inventory)
    return {item["object_id"]: item["reason"] for item in inventory["held"]}


def _check_location(root, scope, item, row):
    key = item["remote_key"]
    _require(migration._record_status([row], item["size"], scope["old_store"], scope["provider"],
                                      key, scope["store"]) == "protected_provenance")
    location = restore._remote_location(row, provider_kind=scope["provider"],
                                        store_ref=scope["store"], archive_root=root)
    _require(location and location["remote_key"] == key, "registered_location_required")
    cleanup.assert_remote_available(root, store_ref=scope["store"], remote_key=key,
                                    object_id=item["object_id"])


def _check_external(scope, item):
    path = Path(item["path"])
    folder = Path(scope["folder"])
    _require(path.is_absolute() and path.is_relative_to(folder) and path != folder
             and ".." not in path.parts and ".git" not in {x.casefold() for x in path.parts}
             and item["state"]["sha256"] == item["object_id"][7:])
    if reason := stream_hold_reason(path):
        raise migration.MigrationOffloadError(reason)
    _require(activity.file_state(path) == item["state"], "migration_local_copy_changed")


def _local_copy(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent", 0
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        return "unknown", None
    return "present", info.st_size


def _retained(details):
    # Several migration paths can name the same object. Count the managed
    # and staged files once per ID, and migration copies once per path.
    summaries = {}
    for kind in ("managed", "migration", "staged"):
        sizes = {}
        unknown = set()
        for detail in details:
            if not detail["hold"]:
                continue
            key = detail["migration_path"] if kind == "migration" else detail["object_id"]
            if detail[kind] == "unknown":
                unknown.add(key)
            elif detail[kind] != "absent":
                sizes[key] = detail[kind + "_bytes"]
        summaries[kind] = {"count": len(sizes), "bytes": sum(sizes.values()), "unknown_count": len(unknown)}
    return summaries


def _preflight(root, record, progress, *, origins=None, selection=None):
    scope = record["scope"]
    inventory = record["inventory"]
    candidates = _candidates(record)
    items = inventory["held"] + inventory["matches"]
    counts = Counter(item.get("object_id") for item in items)
    _, groups = preservation._read_manifest_groups(root, progress=progress)
    rows = {oid: records[0] for oid, records in groups.items() if len(records) == 1 and oid in counts}
    holds = _local_checks(root, scope, candidates, inventory.get("pair_git_evidence"))
    if inventory.get("git_protection") and not inventory.get("pair_git_evidence"):
        for item in candidates:
            oid = item["object_id"]
            if holds.get(oid) in (None, "migration_git_inventory_unavailable"):
                holds[oid] = inventory.get("pair_git_denied", {}).get(
                    pair_git._copy_id(item), "migration_git_inventory_unavailable")
    local_links = offload._managed_path_dependencies(root)
    captures = evidence.CaptureEvidence(root, rows) if candidates else None
    details, selected = [], {}
    for index, item in enumerate(items):
        if progress:
            progress("migration-capture-review", "checking capture, staging and local copies", index, len(items))
        oid = item.get("object_id")
        row = rows.get(oid) or {}
        reason = item.get("reason", "separate_migration_review_required")
        staged_state = "unknown"
        managed_state = "unknown"
        managed_bytes = staged_bytes = None
        location = staged = None
        state = item.get("remote_state", "not_checked" if "reason" in item else "verified_match")
        try:
            if oid and row:
                location = services.archive_internal_path(root, restore._logical_key(oid))
                managed_state, managed_bytes = _local_copy(location)
                if (row.get("provenance") or {}).get("source") == "b4_local_objet_capture":
                    staged = _staged(root, row)
                    staged_state, staged_bytes = _local_copy(staged)
            if reason == "protected_provenance" and state != "verified_match":
                reason = "remote_" + state
            if reason == "protected_provenance":
                _require(oid and row and counts[oid] == 1, "migration_copy_scope_ambiguous")
                _check_location(root, scope, item, row)
                _check_external(scope, item)
                _require(oid not in holds, holds.get(oid))
                if staged_state == "present":
                    raise migration.MigrationOffloadError(
                        stream_hold_reason(staged) or "staged_copy_requires_separate_review")
                _require(staged_state == "absent", "capture_path_unverified")
                _require(managed_state != "absent", "managed_copy_restore_required")
                _require(managed_state == "present", "managed_copy_unverified")
                _require(oid not in local_links, "local_path_dependency")
                if stream := stream_hold_reason(location):
                    raise migration.MigrationOffloadError(stream)
                selected[oid] = (_capture_proof(root, row, item, captures), row)
                reason = None
        except migration.MigrationOffloadError as error:
            reason = error.code
        except cleanup.ObjectStorageCleanupError:
            reason = "remote_preservation_unavailable"
        except evidence._IO_ERRORS:
            reason = "migration_capture_evidence_unavailable"
        details.append({"object_id": oid, "migration_path": item["path"], "migration_bytes": item["size"],
                        "staged": staged_state, "managed": managed_state, "remote": state,
                        "managed_bytes": managed_bytes, "staged_bytes": staged_bytes,
                        "hold": reason, "migration": "present_at_verification",
                        "restore_via": "object-storage-restore" if not reason else "keep_local",
                        "staged_restore_requires_managed": staged_state != "unknown",
                        "external_path_recreated": False})
        if origins is not None:
            origins.observe(details[-1], item, row, location, staged)
    if progress:
        progress("migration-capture-review", "done checking local copies", len(items), len(items))
    if origins is not None and origins.requested:
        def origin_proof(item, row):
            nonlocal captures
            _require(row and counts[item["object_id"]] == 1)
            _check_location(root, scope, item, row)
            if captures is None:
                captures = evidence.CaptureEvidence(root, rows)
            return _capture_proof(root, row, item, captures)

        origins.preserve(root, selection, scope, origin_proof, progress)
    return selected, details


def prepare(root, record, selection, *, progress=None, origins=None):
    scope = record["scope"]
    selected, details = _preflight(root, record, progress, origins=origins, selection=selection)
    if not selected:
        return None, details
    plan = offload.plan_object_storage_offload(root, provider_kind=scope["provider"], store_ref=scope["store"],
        scope=ObjectScope("object_list", tuple(sorted(selected))), min_age_days=0, min_size_bytes=0,
        progress=progress)
    ids = {spec.object_id for spec in plan.specs}
    for detail in details:
        if detail["hold"] is None and detail["object_id"] not in ids:
            detail.update(hold="managed_copy_retention_or_integrity", restore_via="keep_local")
    specs = []
    for spec in plan.specs:
        proof, row = selected[spec.object_id]
        pair = {"selection": selection, "proof": proof}
        token = offload._pair_token(spec.source_token, pair, [row])
        identity = offload._target_identity(archive_id=plan.archive_id, object_id=spec.object_id,
                                            receipt_relative=spec.receipt_relative, source_token=token)
        specs.append(replace(spec, pair=pair, source_token=token, target_identity_sha256=identity))
    manifest = offload._manifest_for_specs(plan.archive_id, specs, scope=plan.scope, concurrent=True)
    return replace(plan, specs=tuple(specs), manifest=manifest if not plan.blockers else None), details


def run(root, args, record, factory, *, progress=None, progress_hook=None):
    _require(not any(record["inventory"].get(k) for k in ("single_copy_evidence", "batch_git_evidence")),
             "migration_scope_invalid")
    from . import captured_copy_outcome as outcome
    if getattr(args, "inspect_pair_outcome", None) is not None:
        _require(args.dry_run and not args.approve, "migration_scope_invalid")
        return outcome.inspect(root, args, record, progress=progress)
    report = getattr(args, "private_plan_output", None)
    preserve_origin = getattr(args, "preserve_windows_origin", False)
    origins = None
    if preserve_origin:
        import os
        _require(os.name == "nt" and args.dry_run and not args.approve and report,
                 "migration_scope_invalid")
        destination = Path(report)
        _require(not os.path.lexists(destination) and ":" not in destination.name
                 and not any(part.rstrip(" .").casefold() == ".git" for part in destination.parts)
                 and not destination.resolve().is_relative_to(root.resolve())
                 and not destination.resolve().is_relative_to(Path(record["scope"]["folder"])),
                 "migration_scope_invalid")
        activity._safe_path(destination.parent)
    if args.dry_run:
        from .captured_copy_origin import OriginReview
        origins = OriginReview(preserve_origin)
    plan, details = prepare(root, record, args.apply_migration, progress=progress, origins=origins)
    held = Counter(item["hold"] for item in details if item["hold"])
    if args.dry_run:
        result = plan.public_document() if plan else {
            "ok": True, "state": "no_offload_targets", "plan_sha256": None,
            "planned_local_bytes_freed": 0, "planned_object_count": 0, "next_safe_actions": [],
        }
        size = result["planned_local_bytes_freed"]
        result.update(dry_run=True, paired_copy_review=True, held_count=sum(held.values()),
                      held_reasons=dict(held), planned_migration_bytes=size, planned_managed_bytes=size,
                      retained_copies=_retained(details), managed_copy_required_for_pair=True,
                      migration_sizes_at_verification=True, stream_bytes_included=False,
                      planned_local_bytes_freed=2 * size, planned_copy_count=2 * result["planned_object_count"],
                      remote_delete_supported=False, private_plan_written=False,
                      fresh_full_read_bytes=size, fresh_full_read_count=result["planned_object_count"],
                      restore_destination="managed_object_path", external_path_recreated=False)
        if report:
            destination = Path(report)
            _require(":" not in destination.name
                     and not any(part.rstrip(" .").casefold() == ".git" for part in destination.parts)
                     and not destination.resolve().is_relative_to(Path(record["scope"]["folder"])),
                     "migration_scope_invalid")
            activity.write_private_plan({"root": root, "material": {
                "plan_sha256": result["plan_sha256"], "items": details}}, report)
            result["private_plan_written"] = True
            result["writes_performed"] = True
        if result.get("plan_sha256"):
            result["next_safe_actions"] = [
                "Review both copies and the new full read. Restore recreates the managed path only. "
                "Use the same --apply-migration selection and --include-managed with --approve, "
                "--reviewed-by and --expected-manifest-sha256 set to this plan."
            ]
        if held["managed_copy_restore_required"]:
            result["next_safe_actions"].append(
                "Restore missing managed copies with object-storage-restore first. Then repeat the paired preview.")
        if any(reason.startswith("migration_git_") for reason in held):
            result["next_safe_actions"].append(
                "Keep Git metadata and both copies in place. Check the installed project and worktrees "
                "and repeat --verify-migration --dry-run for a fresh Git review.")
        if held:
            result["next_safe_actions"].append(
                "Keep held copies. Review --private-plan-output outside the archive. "
                "Use durable objet links and check the revised draft before a new review. Preserve Windows streams.")
        origins.summarize(result)
        return result
    _require(plan and plan.approveable and plan.manifest.manifest_sha256 == args.expected_manifest_sha256,
             "object_storage_offload_plan_changed")
    reviewer = services.safe_project_intake_actor_id(args.reviewed_by)
    _require(reviewer, "migration_selection_approval_required")
    with pair_git.operation(progress) as review:
        try:
            result = offload.execute_object_storage_offload(
                plan, reviewer_claim=reviewer, transport_factory=factory, progress_hook=progress_hook)
        except Exception as error:
            # Keep the workflow's original failure and effects classification.
            # An interrupted writer can leave exactly one copy of a pair.
            if getattr(error, "cause_stage", None) == "domain_writer" or review.failure:
                error.paired_observation = outcome.after_failure(plan, record, review.failure)
            raise
        # An acknowledged cooperative cancellation has its own authenticated
        # checkpoint workflow. Never replace its explicit resume instructions.
        if not result.get("ok") and result.get("state") != "cancelled_at_checkpoint":
            result.update(outcome.after_failure(plan, record, review.failure))
        return result


class PairWriter:
    """Use the same signed selection on first run and exact-operation resume."""

    def __init__(self, plan, transport):
        self.root = root = plan.archive_root
        self.freed = self.removed = 0
        self.selection, = {spec.pair["selection"] for spec in plan.specs}
        self.directory = migration._selection_directory(self.selection)
        record = paired.load(root, self.selection)
        self.receipts = paired.PairReceipts(root, record, self.directory)
        self.signed = pair_git.writer_scope(root, Path(record["scope"]["folder"]),
                                            record["inventory"].get("pair_git_evidence"))
        _require(self.signed or not record["inventory"].get("git_protection"), "migration_git_inventory_unavailable")
        self.scope = scope = record["scope"]
        _require(scope["archive_id"] == plan.archive_id and scope["provider"] == plan.provider_kind
                 and scope["store"] == plan.store_ref)
        migration._check_binding(root, plan.provider_kind, plan.store_ref, scope["remote"], transport)
        candidates = _candidates(record)
        self.items = {item["object_id"]: item for item in candidates}
        counts = Counter(item["object_id"] for item in candidates)
        _, groups = preservation._read_manifest_groups(root, progress=None)
        self.rows = {}
        for spec in plan.specs:
            oid = spec.object_id
            _require(counts[oid] == 1 and len(groups.get(oid, ())) == 1)
            item = self.items[oid]
            _require(item["remote_key"] == spec.remote_key and item["size"] == spec.size_bytes)
            self.rows[oid] = groups[oid][0]
        self.captures = evidence.CaptureEvidence(root, self.rows)

    def _locations(self, spec):
        item = self.items[spec.object_id]
        prefix = activity.digest([item, spec.pair])
        return Path(item["path"]), prefix, {"selection": self.selection, "proof": spec.pair["proof"]}

    def validate_identity(self, spec, identity):
        row, item = self.rows[spec.object_id], self.items[spec.object_id]
        _require(spec.pair["proof"] == _capture_proof(
            self.root, row, item, self.captures, expected_identity=identity))

    def confirm(self, spec):
        path, prefix, expected = self._locations(spec)
        _require(_absent(path) and self.receipts.completed(prefix) == expected)
        _require(_absent(_staged(self.root, self.rows[spec.object_id])))
        cleanup.assert_remote_available(self.root, store_ref=self.scope["store"],
            remote_key=spec.remote_key, object_id=spec.object_id)

    def remove(self, spec):
        from .staged_cleanup import _retain
        root = self.root
        row, item = self.rows[spec.object_id], self.items[spec.object_id]
        source = Path(self.scope["folder"])
        managed = services.archive_internal_path(root, spec.local_relative)
        path, prefix, receipt = self._locations(spec)
        _check_location(root, self.scope, item, row)
        _require(_absent(_staged(root, row)) and not stream_hold_reason(managed))
        _require(spec.pair["proof"] == _capture_proof(root, row, item, self.captures))
        if self.receipts.completed(prefix) is not None:
            self.confirm(spec)
            return
        if _absent(path):
            raise migration.MigrationOffloadError("migration_pair_completion_unconfirmed")
        _check_external(self.scope, item)
        state = activity.file_state(managed)
        _require(state["sha256"] == spec.object_id[7:])

        def recheck():
            _require(activity._directory_state(source) == self.scope["folder_state"])
            check_git()
            _require(_absent(_staged(root, row)))

        self.validate_identity(spec, offload._file_identity(managed))
        with _retain({"path": str(managed), "state": state}):
            with pair_git.deletion_guard(root, source, item, self.signed) as check_git:
                holds = _local_checks(root, self.scope, [item], self.signed)
                _require(not holds, holds.get(spec.object_id))
                self.receipts.save(prefix, "intent", receipt)
                recheck()
                _delete_exact_approved_file(source, path, item["state"], expected_streams=[],
                                            revalidate_deletion=recheck)
            _require(_absent(path))
            self.receipts.save(prefix, "done", receipt)
            self.confirm(spec)
        self.freed += spec.size_bytes
        self.removed += 1
