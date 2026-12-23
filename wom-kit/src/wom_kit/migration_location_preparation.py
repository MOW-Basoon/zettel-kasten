"""Resume a signed migration selection without treating registration as permission to delete."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import stat

from .migration_progress import CopyProgress

from . import activity_cleanup as activity
from . import migration_batch_git_review as git
from . import migration_offload as migration
from . import migration_review_control as control
from . import object_storage_cleanup as cleanup
from . import object_storage_offload as offload
from . import object_storage_preservation as preservation
from .operation_cancellation import OperationCancelled, checkpoint


SCHEMA = "wom-kit/migration-location-preparation/v1"
CLEANUP_SCHEMA = "wom-kit/migration-offload-cleanup/v1"


def _ref(parent, value):
    return activity.digest([parent, value])


def read_report(root, parent, digest, targets, item_ref=None):
    report = control.read(root, digest, "location-report")
    if (report.get("schema") not in (SCHEMA, CLEANUP_SCHEMA) or report.get("parent_selection_sha256") != parent
            or activity.digest(report) != digest):
        raise migration.MigrationOffloadError("migration_location_report_invalid")
    outcome = "preparation_ok" if report["schema"] == SCHEMA else "cleanup_ok"
    result = {"report_only": True, **report, outcome: report["ok"], "ok": True, "location_report_sha256": digest}
    event_paths = result.pop("git_event_paths", {})
    if report["schema"] == CLEANUP_SCHEMA:
        result.update(recorded_deleted_count=report["deleted_count"], recorded_local_bytes_freed=report["local_bytes_freed"],
                      deleted_count=0, local_bytes_freed=0, deletion_performed=False)
    if item_ref is None:
        return result
    from .migration_adoption_batch import item_reference
    failure = next((row for row in report["failed_items"] if row["item_ref"] == item_ref), None)
    if failure is None:
        raise migration.MigrationOffloadError("migration_location_item_ref_unknown")
    copies = [{"path": item["path"], "object_id": item["object_id"], "size": item["size"]} for item in targets
              if item_ref in (_ref(parent, item["path"]), item_reference(parent, item["object_id"]))]
    if not copies:
        raise migration.MigrationOffloadError("migration_location_report_invalid")
    if event_path := event_paths.get(failure.get("git_event_id")):
        result["selected_git_event_path"] = event_path
    return {**result, "failed_items": [failure], "selected_item_copies": copies}


def _ready_paths(parent, record, child):
    """Match physical copies, including duplicates of the same remote object."""
    if (child.get("parent_selection_sha256") != parent or child.get("scope") != record["scope"]
            or child.get("schema") != record["schema"] or child.get("adoption_required") != {}):
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    original = {item["path"]: item for item in record["inventory"]["matches"]}
    ready = child["inventory"]["matches"]
    paths = {item["path"] for item in ready}
    if not paths or len(paths) != len(ready) or any(original.get(item["path"]) != item for item in ready):
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    return paths


def held_breakdown(root, child):
    parent = child["parent_selection_sha256"]
    original = control.read(root, parent, "batch-selection")
    if activity.digest(original) != parent or original.get("parent_selection_sha256"):
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    _ready_paths(parent, original, child)
    prior = original["inventory"]["held"]
    combined = child["inventory"]["held"]
    if combined[:len(prior)] != prior:
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    return {"original_held_count": len(prior), "preparation_held_count": len(combined) - len(prior)}


def _prior_failures(root, parent, ready, refs, progress):
    """Only an authenticated result for this exact remaining set can explain a previous hold."""
    selected = None
    try:
        for digest in control.location_report_refs(root, ready, progress):
            try:
                report = control.read(root, digest, "location-report")
            except OperationCancelled:
                raise
            except (OSError, ValueError, RuntimeError, migration.services.ArchiveServiceError):
                continue
            if (report.get("schema") != CLEANUP_SCHEMA or report.get("parent_selection_sha256") != parent
                    or report.get("selection_sha256") != ready or activity.digest(report) != digest):
                continue
            rows = report["failed_items"]
            if len(rows) != len(refs) or {row["item_ref"] for row in rows} != refs:
                continue
            # Older results have no sequence number. Never claim to know the
            # last outcome from directory order or an untrusted timestamp.
            if selected:
                return None
            selected = digest, rows
    except OperationCancelled:
        raise
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, migration.services.ArchiveServiceError):
        return None
    return selected


def _resume_preview(root, parent, record, previous_ready, remaining, held, previous, item_ref, progress=None):
    completed = previous.get("absent_after_recorded_cleanup", 0)
    summary = {"original_copy_count": len(record["inventory"]["matches"]),
               "completed_copy_count": completed,
               "completed_bytes": previous.get("absent_after_recorded_cleanup_bytes", 0),
               "recheck_copy_count": len(remaining), "locally_held_copy_count": len(held),
               "recheck_object_count": len({item["object_id"] for item in remaining}),
               "full_read_object_count": None if remaining else 0}
    if not previous_ready:
        return {"resume_summary": summary}
    child = control.read(root, previous_ready, "batch-selection")
    if activity.digest(child) != previous_ready:
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    paths = _ready_paths(parent, record, child)
    # A signed ready selection identifies membership, not the result of a
    # previous HTTP request. In particular v0.4.75 stored no such result.
    unresolved = [*remaining, *held]
    outstanding = [item for item in unresolved if item["path"] in paths]
    summary.update(previous_ready_remaining_count=len(outstanding),
                   outside_previous_ready_count=len(unresolved) - len(outstanding),
                   previous_ready_remaining_refs=[_ref(parent, item["path"]) for item in outstanding],
                   previous_failure_detail="원인 확인 불가" if outstanding else None)
    result = {"resume_summary": summary}
    prior = outstanding and _prior_failures(root, parent, previous_ready,
                                           set(summary["previous_ready_remaining_refs"]), progress)
    if prior:
        digest, rows = prior
        summary.update(previous_failure_detail="비공개 정리 결과 확인됨", previous_failure_report_sha256=digest,
                       previous_failure_reasons=dict(Counter(row["reason_code"] for row in rows)),
                       previous_failure_review_args=["--apply-migration", parent, "--migration-location-report",
                                                     digest, "--dry-run", "--format", "json"])
    if item_ref:
        item = next((item for item in outstanding if _ref(parent, item["path"]) == item_ref), None)
        if item is None:
            raise migration.MigrationOffloadError("migration_location_item_ref_unknown")
        result["selected_item_copies"] = [{key: item[key] for key in ("path", "object_id", "size")}]
        if prior:
            result["failed_items"] = [row for row in rows if row["item_ref"] == item_ref]
            return result
        result["failed_items"] = [{"item_ref": item_ref, "stage": "previous_ready_selection",
                                   "reason_code": "previous_outcome_unknown", "cause_detail": "원인 확인 불가",
                                   "next_safe_action": "PC 사본을 보존하고 원래 선택에서 현재 상태를 다시 확인하세요."}]
    return result


def outside_ready(root, parent, child, progress):
    """Count only signed parent copies outside this approval, before writing."""
    if not parent:
        return 0, 0
    record = control.read(root, parent, "batch-selection")
    if activity.digest(record) != parent or record.get("parent_selection_sha256"):
        raise migration.MigrationOffloadError("migration_ready_selection_invalid")
    paths = _ready_paths(parent, record, child)
    outside = [item for item in record["inventory"]["matches"] if item["path"] not in paths]
    remaining, held, previous = _previous_cleanup(root, parent, outside, progress)
    return previous.get("absent_after_recorded_cleanup", 0), len(remaining) + len(held)


def cleanup_failure(parent, item, reason, stage, remote=None):
    row = {"item_ref": _ref(parent, item["path"]), "stage": stage, "reason_code": reason}
    if remote:
        if remote.get("reason"):
            row["provider_reason"] = remote["reason"]
        if type(remote.get("http_status")) is int:
            row["http_status"] = remote["http_status"]
        if remote.get("retry_history"):
            row["retry_history"] = remote["retry_history"]
    if reason == "remote_verification_unavailable":
        if not row.get("http_status") and row.get("provider_reason") in (
                None, "conditional_head_unavailable", "head_unavailable", "full_read_unavailable"):
            row["cause_detail"] = "원인 확인 불가"
        action = "PC 사본을 보존하고 연결과 읽기 권한을 확인한 뒤 원래 선택으로 다시 미리 보세요."
    elif reason == "migration_git_review_evidence_changed":
        action = ("PC 사본을 보존하고 --migration-location-report 와 --migration-item-ref 로 비공개 변경 근거를 "
                  "확인하세요. Git 작업과 다른 기록을 멈추고 진행 로그를 프로젝트 밖에 두고 다시 미리 보세요.")
    elif reason.startswith("remote_"):
        action = "PC 사본을 보존하고 원격 원본의 위치와 내용을 확인하세요."
    else:
        action = "PC 경로와 보호 사유를 확인한 뒤 원래 선택으로 다시 미리 보세요."
    return {**row, "next_safe_action": action}


def cleanup_report(root, parent, digest, project, result, outside, failures, *, git_events=None):
    previous, preparation_held = outside
    completed = previous + result["already_absent_after_intent"] + result["deleted_count"]
    remaining = preparation_held + len(failures)
    summary = {"original_copy_count": completed + remaining, "completed_copy_count": completed,
               "remaining_copy_count": remaining, "preparation_held_count": preparation_held,
               "cleanup_held_count": len(failures)}
    report = {"cleanup_summary": summary, **result, "parent_selection_sha256": parent,
              "selection_sha256": digest, "failed_items": failures,
              "next_safe_actions": (["원래 선택값(parent_selection_sha256)으로 --apply-migration 과 "
                                     "--prepare-migration-locations --dry-run 을 실행하세요."] if remaining else [])}
    if failures:
        private = {**report, "git_event_paths": git_events} if git_events else report
        ref = activity.digest(private)
        try:
            control.save(root, ref, "location-report", private, outside=Path(project))
        except (OSError, ValueError, RuntimeError, migration.services.ArchiveServiceError):
            # The deletions and their individual receipts already happened.
            # Preserve the exact return value even if this extra copy fails.
            report["report_save_error"] = "migration_cleanup_report_unavailable"
        else:
            report["location_report_sha256"] = ref
    return report


def _current_scope(root, scope, original):
    source = Path(scope["folder"])
    if activity._directory_state(source) != scope["folder_state"]:
        raise migration.MigrationOffloadError("migration_source_root_changed")
    try:
        group, signed, _ = git.observe(root.resolve(), source, tuple(map(Path, original["related_worktrees"])))
    except (OSError, ValueError, RuntimeError) as error:
        raise migration.MigrationOffloadError("migration_git_review_evidence_changed",
                                              git_report=getattr(error, "report", None)) from None
    # Upgrading the launcher changes the signed Git evidence. A new preparation
    # may inspect current HEAD, index and links; the archive, project, source and
    # original empty marker must still have their original physical identities.
    for key in ("project", "project_identity", "archive_identity", "marker", "related_worktrees"):
        if signed[key] != original[key]:
            raise migration.MigrationOffloadError("migration_git_review_evidence_changed")
    return group, signed


def _previous_cleanup(root, parent, candidates, progress):
    if not candidates:
        return [], [], {}
    with control.batch_receipt_reader(root, parent) as reader:
        return _reconcile_copies(root, parent, candidates, progress, reader)


def _reconcile_copies(root, parent, candidates, progress, reader):
    remaining, held, counts = [], [], Counter()
    for index, item in enumerate(candidates):
        checkpoint()
        if progress and index % 100 == 0:
            progress("migration-cleanup-reconciliation", "inspecting signed paths and local receipts", index, len(candidates))
        reason, info = migration._batch_copy_state(root, parent, item, reader=reader)
        if reason == "absent_after_recorded_cleanup":
            counts[reason] += 1
            counts["absent_after_recorded_cleanup_bytes"] += item["size"]
            continue
        if not reason:
            identity = item["state"]["identity"]
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                  and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                  == (identity["device"], identity["inode"], item["size"], item["state"]["mtime_ns"])):
                remaining.append(item)
                counts["present_with_recorded_identity_size_mtime"] += 1
                continue
            else:
                reason = "migration_local_copy_changed"
        counts[reason] += 1
        held.append({**item, "reason": reason})
    if progress:
        progress("migration-cleanup-reconciliation", "done inspecting signed paths", len(candidates), len(candidates))
    return remaining, held, dict(counts)


def _inspect_copies(root, record, group, pending, candidates, progress):
    scope = record["scope"]
    protected = migration.protect_local_references(
        root, {"folder": scope["folder"], "matches": candidates, "held": []}, progress=progress)
    if progress:
        progress("migration-git-copies", "start checking Git ownership of remaining copies", 0, len(candidates))
    git.reconsider(group, protected)
    if progress:
        progress("migration-drafts", "start checking draft dependencies", None, None)
    drafts = offload._draft_retention_evidence(root)
    if drafts.unreadable_draft_count or drafts.unreadable_fidelity_receipt_count:
        raise migration.MigrationOffloadError("migration_retention_evidence_unreadable")
    _, rows = preservation._read_manifest_groups(root, progress=progress)
    eligible, held = [], protected["held"]
    checks = CopyProgress(progress, "migration-location-local-review", protected["matches"],
                          "checking selected physical copies")
    for item in protected["matches"]:
        checkpoint()
        oid, key = item["object_id"], item["remote_key"]
        reason = migration._record_status(rows.get(oid, ()), item["size"], scope["old_store"],
                                          scope["provider"], key, scope["store"])
        if not reason and oid in pending and record["adoption_required"].get(oid) != key:
            reason = "migration_adoption_selection_changed"
        if not reason and (oid in drafts.referenced or oid in drafts.fidelity_sources):
            reason = "protected_by_draft"
        if not reason:
            try:
                if group.reason(item) or activity.file_state(item["path"]) != item["state"]:
                    reason = "migration_local_copy_changed"
            except (OSError, ValueError, RuntimeError):
                reason = "migration_local_copy_changed"
        if reason:
            held.append({**item, "reason": reason})
        else:
            eligible.append(item)
        checks.advance(item)
    return eligible, held


def _child(root, parent, record, evidence, ready, held):
    if not ready:
        return None
    inventory = record["inventory"]
    child = {**record, "parent_selection_sha256": parent, "adoption_required": {},
             "inventory": {**inventory, "batch_git_evidence": evidence, "matches": ready,
                           "held": [*inventory["held"], *held]}}
    if len(activity.encoded(child)) + 128 > cleanup.MAX_DOCUMENT:
        raise migration.MigrationOffloadError("migration_selection_too_large")
    digest = activity.digest(child)
    control.save(root, digest, "batch-selection", child)
    return digest


def prepare(root, args, factory, record, parent, pending=None, *, progress=None, explicit=True):
    from . import migration_adoption_batch as adoption

    inventory, scope = record["inventory"], record["scope"]
    if progress:
        progress("migration-git-scope", "start inspecting current Git scope", None, None)
    group, evidence = _current_scope(root, scope, inventory["batch_git_evidence"])
    if not explicit and evidence != inventory["batch_git_evidence"]:
        raise migration.MigrationOffloadError("migration_preparation_required")
    remaining, previous_held, previous = _previous_cleanup(root, parent, inventory["matches"], progress)
    remaining_keys = {item["object_id"]: item["remote_key"] for item in remaining}
    # Completed and locally held copies never participate in this registration.
    # Check the signed local state first, then read only the needed location receipts.
    if pending is None:
        pending = migration._pending_locations(root, remaining_keys, scope, progress=progress) if remaining_keys else {}
    else:
        pending = {oid: key for oid, key in pending.items() if oid in remaining_keys}
    plan = {"schema": SCHEMA, "parent": parent, "current_git": evidence, "pending_sha256": activity.digest(pending),
            "previous_cleanup": previous, "remaining_sha256": activity.digest(remaining)}
    plan_sha = activity.digest(plan)
    result = {"schema": SCHEMA, "parent_selection_sha256": parent, "plan_sha256": plan_sha,
              "pending_location_count": len(pending), "deleted_count": 0, "local_bytes_freed": 0,
              "deletion_performed": False, "local_effects_state": "none", "previous_cleanup": previous}
    if args.dry_run:
        preview = _resume_preview(root, parent, record, getattr(args, "previous_ready_selection_sha256", None),
                                  remaining, previous_held, previous, getattr(args, "migration_item_ref", None), progress)
        actions = ["Repeat --prepare-migration-locations with --approve and this plan SHA-256. "
                   "This step keeps all PC copies."] if remaining else []
        if review := preview["resume_summary"].get("previous_failure_review_args"):
            actions.insert(0, "이전 정리 상세 조회는 같은 보관소와 저장소 설정으로 " + " ".join(review)
                           + " 를 사용하세요. 개별 경로는 --migration-item-ref <항목 참조값>을 추가하세요.")
        if previous_held:
            actions.append("Check the local holds in previous_cleanup. Keep replacements and unexplained gaps protected.")
        return {**preview, **result, "dry_run": True, "ok": True,
                "state": "location_preparation_preview", "next_safe_actions": actions}
    reviewer = migration.services.safe_project_intake_actor_id(args.reviewed_by)
    if reviewer is None or args.expected_manifest_sha256 != (plan_sha if explicit else parent):
        raise migration.MigrationOffloadError("migration_selection_approval_required")
    eligible, held = _inspect_copies(root, record, group, pending, remaining, progress)
    held.extend(previous_held)
    selected = {item["object_id"]: item["remote_key"] for item in eligible}
    approved_pending = {oid: key for oid, key in pending.items() if oid in selected}
    existing = {oid: key for oid, key in selected.items() if oid not in pending}
    if not explicit and held:
        raise migration.MigrationOffloadError("migration_local_copy_changed")
    try:
        outcome = adoption.prepare_locations(root, selection_sha256=parent, preparation_sha256=plan_sha,
                                            scope=scope, inventory={**inventory, "batch_git_evidence": evidence},
                                            pending=approved_pending, already_registered=existing,
                                            reviewer=reviewer, factory=factory, progress=progress)
    except (OSError, RuntimeError, ValueError, migration.services.ArchiveServiceError) as error:
        # The adoption domain may have written metadata. This function has
        # never called the PC cleanup writer, so its deletion count is known.
        outer = getattr(error, "code", None)
        stage = getattr(error, "cause_stage", None)
        cause = getattr(error, "cause_code", None) or outer or "migration_location_io_unavailable"
        if outer and outer.startswith("exact_human_approval_") and stage != "domain_writer":
            raise
        return {**result, "ok": False, "state": "migration_location_preparation_interrupted",
                "cause_stage": stage or "r2_location_registration", "cause_code": cause,
                "reason_codes": list(dict.fromkeys(filter(None, (outer, cause)))),
                "effects_state": "unknown", "next_safe_actions": [
                    "Check operation status and recovery-plan for the registration. After it has stopped, "
                    "preview --prepare-migration-locations with the original selection to reconcile current locations."]}
    # The live manifest and its formal receipts are authoritative after a partial
    # publication or retry. A remote observation alone never marks a file ready.
    still_pending = migration._pending_locations(root, selected, scope, progress=progress)
    ready = []
    for item in eligible:
        oid = item["object_id"]
        reason = outcome["held"].get(oid)
        current = outcome["registered_ids"] if oid in approved_pending else outcome["verified_existing_ids"]
        if not reason and (oid in still_pending or oid not in current):
            reason = "migration_location_not_registered"
        if reason:
            held.append({**item, "reason": reason})
        else:
            ready.append(item)
    if not explicit and not held and len(ready) == len(inventory["matches"]):
        return {**result, "ok": True, "state": "all_locations_registered",
                "remote_io": outcome["metrics"], "ready_selection_sha256": parent}
    child = _child(root, parent, record, evidence, ready, held)
    failed_checks = {row["item_ref"]: row for row in outcome["item_refs"]}
    failures = []
    for item in held:
        oid, reason = item["object_id"], item["reason"]
        detail = {"stage": "local_copy_review", "reason_code": reason}
        if reason == outcome["held"].get(oid):
            detail = failed_checks[adoption.item_reference(parent, oid)]
        failures.append({**detail, "item_ref": _ref(parent, item["path"])})
    report = {**result, "ok": bool(ready), "dry_run": False,
              "state": "migration_locations_partially_ready" if held else "migration_locations_ready",
              "ready_selection_sha256": child, "ready_copy_count": len(ready),
              "ready_bytes": sum(item["size"] for item in ready), "held_copy_count": len(held),
              "held_reasons": dict(Counter(item["reason"] for item in held)),
              "failed_items": failures, "remote_io": outcome["metrics"],
              "progress_checkpoint_sha256": outcome.get("progress_checkpoint_sha256"),
              "next_safe_actions": (["Preview --apply-migration with the ready selection SHA-256, "
                                     "then give separate cleanup approval for that exact selection."] if child else [])
                  + (["Resume --prepare-migration-locations from the original parent selection for the held items."]
                     if held else [])}
    if not ready and not held:
        report.update(ok=True, state="migration_selection_already_cleaned")
    elif not ready:
        report["state"] = "migration_locations_held"
    digest = activity.digest(report)
    control.save(root, digest, "location-report", report, outside=Path(evidence["project"]))
    return {**report, "location_report_sha256": digest}
