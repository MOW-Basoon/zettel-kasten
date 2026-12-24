"""Remove only the exact, already captured staging copies in a sealed preview.

This path never invokes intake, object offload or the remote provider.  The
managed object is the recovery source.  The optional migration tree is only
read to identify an additional independent copy; it is never a target.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import tempfile

from . import activity_cleanup as activity
from . import archive_services as services
from . import cleanup_stream_guard as streams
from . import legacy_cleanup_bound_delete as bound
from . import migration_review_control as control
from .exact_human_approval import PERMISSION_INTERACTIVE_INTENT_MECHANISM
from .exact_human_approval_windows import ExactHumanApprovalOperation
from .exact_operation_manifest import exact_operation_writer_lock
from .operation_approval_binding import ExactOperationApprovalBinding
from .operation_cancellation import checkpoint
from .operation_target_leases import TargetLeases

Error = activity.ActivityCleanupError
digest = activity.digest
SCHEMA = "wom-kit/preserved-staged-cleanup/v1"
_LOCAL_ERRORS = (OSError, ValueError, bound.LegacyCleanupBoundDeleteError)


def _require(ok, code):
    if not ok:
        raise Error(code)


def _evidence(root, folder, resumed_operations=(), reconciliation=None):
    from . import staged_cleanup_evidence
    return staged_cleanup_evidence.build(root, folder, resumed_operations=resumed_operations,
                                         reconciliation=reconciliation)


def _scope(archive_root, staged):
    root = services.require_existing_archive_root(archive_root).resolve(strict=True)
    normalized = services.normalize_archive_relative_path(staged)
    folder = root / normalized
    _require(normalized.split("/", 1)[0].casefold() in {"staging", "objets"}
             and not services.objet_capture_path_chain_blockers(root, normalized)
             and folder != root and folder.resolve(strict=True).is_relative_to(root),
             "staged_cleanup_staging_folder_required")
    return root, activity._safe_path(folder)


def _managed(root, oid):
    _require(services.OBJECT_ID_RE.fullmatch(oid), "staged_cleanup_object_id_invalid")
    return root / "objects" / "sha256" / oid[7:9] / oid[7:]


def _external_copies(folder, root, sizes, sizes_by_id, progress=None):
    copies = defaultdict(list)
    if folder is None:
        return copies
    path = Path(folder)
    _require(path.is_absolute() and path != Path(path.anchor), "staged_cleanup_migration_folder_required")
    top = activity._safe_path(path).resolve(strict=True)
    _require(top.is_dir() and not top.is_relative_to(root) and not root.is_relative_to(top),
             "staged_cleanup_migration_folder_overlaps")
    matched = 0
    total = sum(sizes_by_id.values())
    if progress:
        progress("staged-migration-copies", "이관 사본을 대조한 뒤 항목별 보존 근거를 확인합니다", 0, total)
    for parent, dirs, files in os.walk(top):
        checkpoint()
        current = activity._safe_path(Path(parent))
        dirs[:] = sorted(name for name in dirs if name.casefold() != ".git"
                         and not services.objet_capture_path_chain_blockers(top, (current / name).relative_to(top).as_posix()))
        for name in sorted(files):
            try:
                candidate = current / name
                if candidate.lstat().st_size not in sizes:
                    continue
                state = activity.file_state(candidate)
                key = "sha256:" + state["sha256"]
                copies[key].append({"path": str(candidate), "state": state})
                if len(copies[key]) <= sizes_by_id[key]:
                    matched += 1
                    if progress:
                        progress("staged-migration-copies", "내용이 일치하는 이관 사본을 찾았습니다", matched, total)
            except _LOCAL_ERRORS:
                continue
    return copies


def _snapshot(path, oid):
    state = activity.file_state(path)
    _require("sha256:" + state["sha256"] == oid, "staged_cleanup_bytes_changed")
    return {"path": str(path), "state": state}


def _reason(reason):
    if reason == streams.ZONE:
        return "Windows 출처 표시를 본문만으로는 복원할 수 없습니다. 표시를 유지하고 해당 사본을 보존하세요."
    if reason == streams.NAMED:
        return "Windows 보조 스트림을 본문만으로는 복원할 수 없습니다. 보조 정보와 사본을 함께 보존하세요."
    if reason == streams.UNKNOWN:
        return "Windows 보조 스트림 목록을 확인할 수 없습니다. 파일을 보존하고 접근 상태를 확인하세요."
    if reason == "staged_migration_dependency":
        return "이관 작업의 사본 또는 복구에 필요한 경로입니다. 원래 이관 목록과 함께 보존하세요."
    if reason == "staged_unfinished_operation":
        return "이 경로의 이전 작업이 끝났는지 확인하고 복구 기록과 대기본을 보존하세요."
    if "draft" in reason or "pending" in reason or "depend" in reason or "link" in reason:
        return "초안·진행 중인 작업·경로 연결을 확인하고 대기본을 보존하세요."
    if "migration" in reason:
        return "이관 폴더의 독립된 사본과 그 내용을 확인한 뒤 새로 미리 보세요."
    if "lock" in reason or "changed" in reason or "unavailable" in reason:
        return "사용 중인 파일과 변경 내용을 먼저 확인하고 다시 미리 보세요."
    return "보존 검사에서 정식 반입 영수증·장부와 로컬 관리본을 확인하세요. 원격에만 있다면 관리본을 먼저 복원하세요."


def _hold(number, reason):
    return {"number": number, "reason_code": reason, "next_safe_action": _reason(reason)}


def _require_body_only(path):
    reason = streams.stream_hold_reason(path)
    if reason:
        raise Error(reason)


def _select(index, root, folder, row, entry, number, copies, require_migration):
    path = folder / row["path"]
    _require(path.is_relative_to(folder) and ".." not in path.parts and ".git" not in
             {p.casefold() for p in path.relative_to(folder).parts}, "staged_cleanup_unsafe_path")
    _require(entry["reason_code"] == "objet_bytes_manifest_store_and_receipt_verified"
             and row["status"] == "preserved", entry["reason_code"])
    oid = row["object_id"]
    _require_body_only(path)
    target = _snapshot(path, oid)
    size = target["state"]["size"]
    reason, proof = index.check(path, oid, size)
    _require(not reason and proof, reason or "staged_cleanup_missing_evidence")
    managed = _snapshot(_managed(root, oid), oid)
    other = copies[oid].pop() if copies[oid] else None
    _require(other or not require_migration, "staged_cleanup_migration_copy_unverified")
    kept = [managed] + ([other] if other else [])
    ids = [digest(f["state"]["identity"]) for f in [target, *kept]]
    _require(len(set(ids)) == len(ids), "staged_cleanup_physical_alias")
    return {"number": number, "target": target, "kept": kept, "object_id": oid,
            "evidence": proof, "parent": activity._directory_state(path.parent)}


def _operation_digest(index):
    return digest(index.review.proofs) if index.review.proofs else None


def preview(root, folder, other, progress=None, deferred=None, reconcile_migration=None):
    if progress:
        progress("staged-operations", "start", None, None)
    request = None
    if reconcile_migration is not None:
        _require(services.SHA256_REF_RE.fullmatch(reconcile_migration), "staged_migration_selection_unverified")
        request = (reconcile_migration, None, progress)
    with _evidence(root, folder, (), request) as index:
        detail = {}
        if request and index.review.comparison:
            detail["migration_reconciliation"] = index.review.comparison
        if index.review.holds:
            # No candidate has been inspected. Never manufacture a per-file
            # diagnosis, an approvable selection or a restoration promise.
            return {"schema": SCHEMA, "items": [], "held": [], "migration_checked": False,
                    "blocking_operations": index.review.holds, **detail,
                    "observed_selection_refs": sorted(index.review.known_selections)}
        _require(index.unchanged(), "staged_cleanup_evidence_changed")
        if progress:
            progress("staged-operations", "done", None, None)
        report = services.staged_cleanup_check(root, folder.relative_to(root).as_posix(),
                                              progress_callback=progress, deferred_path=deferred)
        _require(report["ok"] and not report["blockers"], "staged_cleanup_inspection_blocked")
        pairs = list(zip(report["files"], report["entries"], strict=True))
        if progress:
            progress("staged-evidence", "대기본 크기를 확인한 뒤 이관 사본과 대조합니다", 0, len(pairs))
        sizes = set()
        sizes_by_id = Counter()
        if other:
            for n, (row, entry) in enumerate(pairs, 1):
                if row.get("status") == "preserved":
                    try:
                        size = activity._safe_path(folder / row["path"]).lstat().st_size
                        sizes.add(size)
                        sizes_by_id[row["object_id"]] += 1
                    except _LOCAL_ERRORS:
                        pass
                if progress and (n % 25 == 0 or n == len(pairs)):
                    progress("staged-evidence", "대기본 크기 확인 중", n, len(pairs))
        _require(index.unchanged(), "staged_cleanup_evidence_changed")
        copies = _external_copies(other, root, sizes, sizes_by_id, progress)
        selected, held = [], []
        for n, (row, entry) in enumerate(pairs, 1):
            checkpoint()
            if progress and (n == 1 or n % 25 == 0 or n == len(pairs)):
                progress("activity-cleanup-hash", "사본과 개별 보존 근거를 확인한 뒤 검토 목록을 만듭니다", n, len(pairs))
            try:
                selected.append(_select(index, root, folder, row, entry, n, copies, bool(other)))
            except _LOCAL_ERRORS as exc:
                held.append(_hold(n, getattr(exc, "code", "staged_cleanup_path_unavailable")))
        if progress:
            progress("staged-selection", "start", None, None)
        _require(index.unchanged(), "staged_cleanup_evidence_changed")
        material = {"schema": SCHEMA, "archive_id": services.read_archive_id(root),
                    "root": activity._directory_state(root), "folder": str(folder),
                    "folder_identity": activity._directory_state(folder), "held": held, "items": selected,
                    "migration_checked": bool(other), **detail}
        if index.review.proofs:
            material["operation_evidence_sha256"] = _operation_digest(index)
        if selected:
            control.save(root, digest(material), "staged-selection", material, outside=root)
        if progress:
            progress("staged-selection", "done", None, None)
        return material


def _blocked(holds):
    from .staged_migration_reconciliation import guidance
    count = len(holds)
    return {"schema": SCHEMA, "ok": False, "dry_run": True, "deletion_performed": False,
            "state": "staged_operations_blocked", "candidate_scan_performed": False,
            "blocking_operation_count": count, "blocking_reasons": dict(Counter(i["reason_code"] for i in holds)),
            "planned_copy_count": 0, "planned_local_bytes_freed": 0, "planned_remote_bytes": 0,
            "held_count": 0, "failed_items": [], "remote_requests": 0,
            "staged_selection_sha256": None, "plan_sha256": None,
            "next_safe_actions": [
                f"이전 작업 또는 확인할 수 없는 기록 {count}건이 있어 사본 대조 전에 멈췄습니다. 승인할 목록은 없습니다.",
                "비공개 검토 목록의 blocking_operations에서 작업 참조와 확인 명령을 찾으세요. "
                "목록이 없으면 --private-plan-output으로 보관소 밖의 새 파일을 지정해 미리 보세요.",
                *guidance(holds),
                "보관소 폴더에서 status_command와 recovery_plan_command를 실행하세요. "
                "참조를 확인할 수 없으면 기록을 보존하고 점검을 요청하세요.",
                "진행 중이면 기다리세요. 복구가 필요하면 해당 작업의 복구 절차를 따르세요. "
                "일지와 잠금을 직접 지우지 말고 확인 후 새로 미리 보세요."]}


def _comparison(material):
    summary = material.get("migration_reconciliation")
    if not summary:
        return {}
    keys = ("state", "original_copy_count", "completed_copy_count", "remaining_copy_count",
            "linked_partial_count", "bounded_adoption_count", "protected_object_count")
    return {"migration_reconciliation": {k: summary[k] for k in keys if k in summary}}


def _public(material):
    if material.get("blocking_operations"):
        return {**_blocked(material["blocking_operations"]), **_comparison(material)}
    items = material["items"]
    sha = digest(material) if items else None
    return {**_comparison(material), "schema": SCHEMA, "ok": bool(items), "dry_run": True, "deletion_performed": False,
            "state": "review_required" if items else "no_eligible_staged_copies",
            "staged_selection_sha256": sha, "plan_sha256": sha,
            "planned_copy_count": len(items), "held_count": len(material["held"]),
            "failed_items": material["held"], "planned_local_bytes_freed": sum(_size(i) for i in items),
            "held_reasons": dict(Counter(i["reason_code"] for i in material["held"])),
            "planned_items": [{"number": i["number"], "bytes": _size(i)} for i in items],
            "retained": {"managed_copy_count": len(items), "managed_selected_bytes": 0,
                         "migration_copy_count": len(items) if material["migration_checked"] else None,
                         "migration_selected_bytes": 0},
            "restore_source": "verified_managed_object", "restore_destination": "original_staged_path_if_absent",
            "remote_requests": 0, "planned_remote_bytes": 0,
            "not_inspected": ["다른 대기 폴더", "PC 전체", "원격 저장소"]
                             + ([] if material["migration_checked"] else ["이관 폴더"]),
            "next_safe_actions": ["검토용 목록과 용량을 확인하세요. 승인하면 확인된 대기본만 정리합니다.",
                                  "복구는 같은 선택값과 --restore-item 번호로 빈 원래 경로에만 가능합니다."]
                                  if items else ["승인할 대기본이 없습니다. 보류 사유를 확인한 뒤 새로 미리 보세요."]}


def _size(item):
    return item["target"]["state"]["size"]


def _load(root, folder, sha):
    _require(sha, "staged_cleanup_selection_required")
    material = control.read(root, sha, "staged-selection")
    _require(material["schema"] == SCHEMA and digest(material) == sha
             and services.read_archive_id(root) == material["archive_id"]
             and material["root"] == activity._directory_state(root)
             and str(folder) == material["folder"]
             and activity._directory_state(folder) == material["folder_identity"],
             "staged_cleanup_selection_changed")
    return material


@contextmanager
def _retain(record):
    """Keep the independent bytes readable but deny write/delete through disposition."""
    path, state = activity._safe_path(Path(record["path"])), record["state"]
    api = bound._windows_api()
    handle = api.create_file(bound._windows_extended_path(path), api.GENERIC_READ | api.FILE_READ_ATTRIBUTES,
                             api.FILE_SHARE_READ, None, api.OPEN_EXISTING, api.FILE_FLAG_OPEN_REPARSE_POINT, None)
    handle = handle if isinstance(handle, int) else getattr(handle, "value", None)
    _require(handle not in {None, api.invalid_handle}, "staged_cleanup_retained_copy_locked")
    try:
        approved = bound._approved_file(state)
        bound._validate_windows_named_file(path, approved)
        bound._windows_digest_handle(handle, approved, expected_link_count=1)
        yield
    finally:
        bound._windows_close(handle)


def _slot(sha, item):
    return digest([SCHEMA, sha, item["number"], item["target"]])


def _read(root, key, kind):
    return control.read(root, key, "staged-" + kind, optional=True)


def _save(root, key, kind, row):
    control.save(root, key, "staged-" + kind, row, outside=root)


def _done(root, sha, item):
    row = _read(root, _slot(sha, item), "done")
    _require(row is None or row == {"selection": sha, "number": item["number"], "bytes": _size(item)},
             "staged_cleanup_receipt_invalid")
    return bool(row)


def _absent(path):
    try:
        path.lstat()
        return False
    except FileNotFoundError:
        return True


def _location(folder, item):
    path = Path(item["target"]["path"])
    _require(path != folder and path.is_relative_to(folder) and ".." not in path.parts and
             activity._directory_state(path.parent) == item["parent"], "staged_cleanup_parent_changed")
    return path


def binding(approval):
    restore = approval["schema"] != SCHEMA
    return ExactOperationApprovalBinding(
        operation=ExactHumanApprovalOperation.activity_cleanup, plan_sha256=digest(approval),
        target_binding_sha256=digest(approval if restore else [SCHEMA, approval["items"]]),
        warning_codes=(), review_binding_codes=(("activity_cleanup_restore_new_file",) if restore else
            ("activity_cleanup_exact_files", "staged_copies_only")))


def _guard(root, approval, claim, reviewer):
    expected = binding(approval)
    context = expected.context(archive_id=services.read_archive_id(root), reviewer_claim=reviewer)
    services._require_exact_human_operation_approval(
        root, expected, reviewer_claim=reviewer, expected_plan_sha256=expected.plan_sha256,
        expected_target_binding_sha256=expected.target_binding_sha256, claim=claim)

    def verify():
        claim.assert_ready_for_context(context)
        if claim.public_summary().get("approval_mechanism") == PERMISSION_INTERACTIVE_INTENT_MECHANISM:
            from .exact_human_approval_workflow import _resolved_session_permission, _UNSET_SESSION_PERMISSION
            grant, _ = _resolved_session_permission(root, _UNSET_SESSION_PERMISSION, context)
            _require(grant is not None, "activity_cleanup_session_permission_expired")
    verify()
    return verify


def _remove(root, folder, item, index, sha, authorize, lease):
    path = _location(folder, item)
    _require(not _absent(path), "staged_cleanup_absent_without_done")
    # Older previews and a stream added after review must stop before
    # intent. The bound deletion still rechecks on the actual handle.
    _require_body_only(path)
    target = item["target"]["state"]
    _require(activity.file_state(path) == target, "staged_cleanup_target_changed")
    reason, current = index.check(path, item["object_id"], target["size"])
    _require(not reason and current == item["evidence"], reason or "staged_cleanup_evidence_changed")
    with ExitStack() as stack:
        for retained in item["kept"]:
            stack.enter_context(_retain(retained))

        def revalidate():
            authorize()
            lease.verify_held()
            _require(index.unchanged(), "staged_cleanup_evidence_changed")
            _location(folder, item)
            for record in item["kept"]:
                bound._validate_windows_named_file(activity._safe_path(Path(record["path"])),
                                                   bound._approved_file(record["state"]))

        revalidate()
        journal = {"selection": sha, "number": item["number"], "bytes": target["size"]}
        key = _slot(sha, item)
        _save(root, key, "intent", journal)
        bound._delete_exact_approved_file(folder, path, target, revalidate_deletion=revalidate)
        _require(_absent(path), "staged_cleanup_delete_not_confirmed")
        _save(root, key, "done", journal)


def _observed_hold(exc):
    code = getattr(exc, "code", "")
    if code == "legacy_cleanup_bound_alternate_data_stream":
        return streams.NAMED
    if code.startswith("legacy_cleanup_bound_win32_stream_inventory_"):
        return streams.UNKNOWN
    if code.startswith("legacy_cleanup_") or isinstance(exc, PermissionError):
        code = "staged_cleanup_locked_or_changed"
    return code or "staged_cleanup_path_unavailable"


def _operations(root, approval):
    """Exclude only prior journals of this authenticated, still-started approval."""
    from .operation_cancellation import ACTIVE
    active = ACTIVE.get()
    prior = []
    while True:
        key = digest([SCHEMA, "operation", approval, len(prior)])
        old = _read(root, key, "operation")
        if old is None:
            if active is not None:
                log = active[0]
                current = [log.operation_ref, log.run_id, log.control_digest]
                _save(root, key, "operation", {"operation": current})
                _bind_operation(root, approval, current, key)
            return tuple(prior)
        triple = old.get("operation")
        _require(type(triple) is list and len(triple) == 3 and all(isinstance(v, str) and v for v in triple),
                 "staged_cleanup_operation_unverified")
        _bind_operation(root, approval, triple, key)
        prior.append(tuple(triple))


def _bind_operation(root, approval, triple, forward_key):
    # Establish both directions before changing a copy. An interrupted run
    # becomes resolved only when the matching sealed terminal result exists.
    key = digest([SCHEMA, "recovered", triple])
    _save(root, key, "recovered", {"operation": triple, "selection": approval["plan"],
                                  "forward_key": forward_key, "approval": digest(approval)})


def recovered(root, binding):
    """An abandoned run is superseded only by its own signed terminal receipt."""
    key = digest([SCHEMA, "recovered", binding])
    record = _read(root, key, "recovered")
    if not record or record["operation"] != list(binding):
        return False
    sha = record["selection"]
    result = _read(root, sha, "result")
    return bool(result and result.get("staged_selection_sha256") == sha
                and record["approval"] == digest(_read(root, sha, "approval"))
                and _read(root, record["forward_key"], "operation") == {"operation": list(binding)})


def _execute(root, material, reviewer, claim, progress):
    folder = Path(material["folder"])
    authorize = _guard(root, material, claim, reviewer)
    sha = digest(material)
    _require(not _read(root, sha, "result"), "staged_cleanup_already_finished")
    approval = {"plan": sha, "approval_id": claim.public_summary()["approval_id"]}
    _save(root, sha, "approval", approval)
    resumed = _operations(root, approval)
    deleted = freed = prior = prior_bytes = 0
    failed = list(material["held"])
    items = material["items"]
    prior_review = material.get("migration_reconciliation")
    request = (prior_review["parent_selection_sha256"], prior_review, progress) if prior_review else None
    with _evidence(root, folder, resumed, request) as index:
        operation_hold = bool(index.review.holds)
        replaced = (material.get("operation_evidence_sha256") != _operation_digest(index)
                    or bool(request and digest(prior_review) != digest(index.review.comparison)))
        for count, item in enumerate(items, 1):
            checkpoint()
            if progress and (count == 1 or count % 25 == 0 or count == len(items)):
                progress("activity-cleanup-items", "rechecking approved staged copies", count, len(items))
            number = item["number"]
            if _done(root, sha, item):
                try:
                    _require(_absent(_location(folder, item)), "staged_cleanup_replacement_retained")
                except _LOCAL_ERRORS as exc:
                    failed.append(_hold(number, _observed_hold(exc)))
                else:
                    prior += 1
                    prior_bytes += _size(item)
                continue
            if operation_hold or replaced or not index.unchanged():
                failed.append(_hold(number, "staged_unfinished_operation" if operation_hold
                                    else "staged_cleanup_evidence_changed"))
                continue
            authorize()
            with (TargetLeases(root, [("object", item["object_id"]), ("file", item["target"]["path"])],
                               heartbeat=checkpoint) as lease,
                  exact_operation_writer_lock(root, heartbeat=checkpoint)):
                try:
                    _require(activity._directory_state(folder) == material["folder_identity"],
                             "staged_cleanup_folder_changed")
                    _remove(root, folder, item, index, sha, authorize, lease)
                except _LOCAL_ERRORS as exc:
                    # A missing name after intent without a completion is never
                    # credited as deletion or permission to remove a replacement.
                    failed.append(_hold(number, _observed_hold(exc)))
                else:
                    deleted += 1
                    freed += _size(item)
    result = {"schema": SCHEMA, "staged_selection_sha256": sha, "ok": not failed,
              "state": "review_required" if failed else "complete", "dry_run": False,
              "deletion_performed": bool(deleted), "deleted_count": deleted,
              "local_bytes_freed": freed, "previously_completed_count": prior,
              "completed_count": deleted + prior, "completed_bytes": freed + prior_bytes,
              "held_count": len(failed), "failed_items": failed,
              "held_reasons": dict(Counter(i["reason_code"] for i in failed)),
              "remote_requests": 0, "managed_deleted_count": 0, "migration_deleted_count": 0,
              "not_inspected": _public(material)["not_inspected"]}
    if operation_hold:
        blocked = _blocked(index.review.holds)
        result.update(blocking_operation_count=blocked["blocking_operation_count"],
                      blocking_reasons=blocked["blocking_reasons"],
                      next_safe_actions=["이전 작업이 확인될 때까지 남은 대기본을 보존합니다. "
                                         "--private-plan-output으로 보관소 밖의 새 파일에 다시 미리 보세요.",
                                         *blocked["next_safe_actions"][2:]])
    _save(root, sha, "result", result)
    return {**result, "receipt_sha256": digest(result)}


def _review(root, material):
    sha = digest(material)
    record = _read(root, sha, "result")
    if not record:
        count = sum(_done(root, sha, item) for item in material["items"])
        started = bool(_read(root, sha, "approval"))
        return {"schema": SCHEMA, "ok": True, "state": "in_progress_or_interrupted" if started else "not_started",
                "next_safe_actions": (["기존 실행이 종료됐는지 먼저 확인하세요. 중단된 승인만 이어가세요."] if started else []),
                "staged_selection_sha256": sha, "recorded_completed_count": count,
                "unconfirmed_count": len(material["items"]) - count, "held_count": len(material["held"]),
                "deletion_performed": False, "deleted_count": 0, "local_bytes_freed": 0}
    return {**record, "report_only": True, "receipt_sha256": digest(record),
            "recorded_deleted_count": record["deleted_count"], "recorded_local_bytes_freed": record["local_bytes_freed"],
            "deleted_count": 0, "local_bytes_freed": 0, "deletion_performed": False}


def _recovery(root, material, number):
    item = next((row for row in material["items"] if row["number"] == number), None)
    sha = digest(material)
    if item and not _done(root, sha, item) and _read(root, _slot(sha, item), "intent"):
        raise Error("staged_cleanup_intent_without_confirmed_completion")
    _require(item and _done(root, sha, item), "staged_cleanup_no_done_receipt")
    path = _location(Path(material["folder"]), item)
    _require(_absent(path), "staged_cleanup_destination_occupied")
    managed_path = _managed(root, item["object_id"])
    _require(not _absent(managed_path), "staged_cleanup_managed_restore_required")
    managed = _snapshot(managed_path, item["object_id"])
    return {"schema": SCHEMA + "/restore", "selection": sha, "item": item,
            "source": managed, "destination": str(path)}


def _restore(root, material, recovery, reviewer, claim):
    from .object_storage_restore import _atomic_move_file_no_replace
    from shutil import copyfileobj
    authorize = _guard(root, recovery, claim, reviewer)
    item = recovery["item"]
    path = Path(recovery["destination"])
    with (TargetLeases(root, [("object", item["object_id"]), ("file", str(path))]) as leases,
          exact_operation_writer_lock(root, heartbeat=checkpoint),
          services._activity_group_bound_directory_chain(root, path.parent),
          _retain(recovery["source"])):
        _require(_recovery(root, material, item["number"]) == recovery, "staged_cleanup_restore_changed")
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".wom-recover-")
        temporary = Path(name)
        # Preserve a failed partial for diagnosis. Never unlink a name that
        # could since have been taken by a different file.
        with os.fdopen(fd, "wb") as out, Path(recovery["source"]["path"]).open("rb") as inp:
            copyfileobj(inp, out, length=1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        state = _snapshot(temporary, item["object_id"])["state"]
        from .activity_cleanup_streams import inventory
        _require(not inventory(temporary, state), "staged_cleanup_restore_unverified")
        authorize()
        leases.verify_held()
        _require(_location(Path(material["folder"]), item) == path and _absent(path),
                 "staged_cleanup_destination_occupied")
        _atomic_move_file_no_replace(temporary, path)
        _require(activity.file_state(path) == state and not inventory(path, state),
                 "staged_cleanup_restore_unverified")
    result = {"ok": True, "state": "restored", "restored_count": 1, "restored_bytes": _size(item),
              "number": item["number"], "staged_selection_sha256": recovery["selection"],
              "deletion_performed": False, "remote_requests": 0}
    _save(root, digest(recovery), "restored", result)
    return result


def run(args, progress, approve):
    from .exact_human_approval_workflow import _resume_exact_human_approved_write_core
    _require(os.name == "nt", "staged_cleanup_windows_required")
    _require(not any((args.reconcile, args.rebind_access_key_id_ref is not None,
                      args.rebind_secret_access_key_ref is not None, args.destination is not None)),
             "staged_cleanup_incompatible_arguments")
    root, folder = _scope(args.archive_root, args.preserved_staged)
    restore = args.restore_item is not None
    if args.dry_run and not restore:
        _require(not args.expected_plan_sha256 and not args.staged_selection_sha256,
                 "staged_cleanup_fresh_preview_required")
        material = preview(root, folder, args.retained_migration_folder, progress, args.deferred,
                           getattr(args, "reconcile_migration", None))
        view = _public(material)
        if args.private_plan_output:
            activity.write_private_plan({"root": root, "material": material}, args.private_plan_output)
            view["private_plan_written"] = True
        return view
    _require(not args.retained_migration_folder and not args.private_plan_output and not args.deferred
             and getattr(args, "reconcile_migration", None) is None,
             "staged_cleanup_preview_only_options")
    _require(restore == bool(args.staged_selection_sha256), "staged_cleanup_restore_selection_required")
    sha = args.staged_selection_sha256 if restore else args.expected_plan_sha256
    material = _load(root, folder, sha)
    _require(not restore or args.dry_run or args.approve, "staged_cleanup_restore_mode_invalid")
    if args.status or (not restore and _read(root, sha, "result")):
        return _review(root, material)
    try:
        request = _recovery(root, material, args.restore_item) if restore else material
    except Error as exc:
        if exc.code != "staged_cleanup_managed_restore_required" or not restore:
            raise
        return {"ok": False, "dry_run": bool(args.dry_run), "state": "managed_restore_required",
                "reason_codes": [exc.code], "number": args.restore_item,
                "remote_requests": 0, "deletion_performed": False,
                "next_safe_actions": [
                    "관리본이 로컬에 없습니다. 원격 보존 기록을 확인하고 object-storage-restore --dry-run으로 "
                    "같은 오브제의 관리본 복원을 검토하세요. 관리본을 복원한 뒤 같은 선택값과 "
                    "--restore-item 번호로 대기본 복원을 다시 미리 보세요."]}
    expected = binding(request)
    if args.dry_run:
        return {"ok": True, "dry_run": True, "plan_sha256": expected.plan_sha256,
                "destination": "original_staged_path_if_absent", "number": args.restore_item,
                "restore_bytes": _size(request["item"]), "remote_requests": 0, "deletion_performed": False}
    _require(args.expected_plan_sha256 == expected.plan_sha256, "staged_cleanup_plan_changed")
    reviewer = services.safe_foreign_quarantine_actor_id(args.reviewed_by)
    _require(reviewer, "activity_cleanup_reviewer_required")
    context = expected.context(archive_id=material["archive_id"], reviewer_claim=reviewer)

    def write(claim):
        if restore:
            return _restore(root, material, request, reviewer, claim)
        return _execute(root, material, reviewer, claim, progress)

    def with_preview():
        from .target_collection_preview import TargetCollectionItem, TargetCollectionPreview
        items = [request["item"]] if restore else request["items"]
        total = sum(_size(item) for item in items)
        action = "빈 원래 위치에 복원" if restore else "대기본만 정리"
        collection = TargetCollectionPreview(items=tuple(
            TargetCollectionItem(identity_sha256=digest(item), kind="staged_copy",
                title=(f'{action}  {item["number"]}번  {_size(item):,}바이트  전체 {total:,}바이트  '
                       + Path(item["target"]["path"]).name),
                filename=Path(item["target"]["path"]).name) for item in items))

        def observe():
            sealed = _load(root, folder, sha)
            current = _recovery(root, sealed, args.restore_item) if restore else sealed
            return binding(current).target_binding_sha256

        return approve(root, context, write, target_collection=collection, observe_target_binding=observe)

    if restore:
        return with_preview()
    saved = _read(root, sha, "approval")
    if args.resume:
        _require(saved and saved["plan"] == sha, "staged_cleanup_resume_approval_missing")
        return _resume_exact_human_approved_write_core(
            root, context, saved["approval_id"],
            lambda claim: saved == _read(root, sha, "approval") and _load(root, folder, sha) == material, write)
    _require(not saved, "staged_cleanup_resume_required")
    return with_preview()
