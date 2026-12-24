"""Read-only linkage of failed migration writers to one authenticated batch.

An approval proves scope only. The completed journal, current ledger, per-path
receipts and current names are separate requirements. Nothing here can issue,
resume, repair or finalize a claim, or contact a storage provider.
"""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import exact_human_approval as approvals
from . import exact_human_approval_workflow as workflow
from . import migration_location_preparation as preparation
from . import migration_offload as migration
from . import migration_review_control as controls
from . import operation_cancellation, operation_control
from . import staged_migration_evidence as dependencies
from . import staged_operation_evidence as evidence
from .exact_human_approval_windows import ExactHumanApprovalOperation
from .operation_approval_binding import plan_digest_approval_binding


_ERRORS = (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError, IndexError,
           services.ArchiveServiceError, operation_control.OperationControlError)
_CLAIM = "staged_migration_approval_unverified"
_LINK = "staged_migration_selection_unverified"
_REPORT = "staged_migration_report_unverified"
_RECEIPT = "staged_migration_receipt_unverified"
_LEDGER = "staged_migration_ledger_unverified"
_PATH = "staged_migration_path_unverified"
_COMPLETE = "staged_migration_completion_unverified"
_REQUIRED = "staged_migration_reconciliation_required"
_HELP = {
    _REQUIRED: "원래 이관 선택값을 --reconcile-migration에 넣고 새 --private-plan-output 파일로 대기본을 다시 미리 보세요.",
    _CLAIM: "당시 정리 승인과 서명된 선택 목록을 같은 PC와 사용자 계정에서 확인하세요. 승인을 반복하지 마세요.",
    _LINK: "처음 원격 검증을 마친 원래 선택값과 그 선택에서 준비한 서명된 목록이 모두 있는지 확인하세요.",
    _REPORT: "원래 정리 결과와 승인 목록을 보존하세요. 보고서가 있으면 같은 저장소 설정에서 "
             "--apply-migration <원래 선택값> --migration-location-report <location_report_sha256> "
             "--dry-run 으로 보류 항목을 확인하세요.",
    _RECEIPT: "파일별 완료 영수증이 없거나 다릅니다. 원래 선택으로 위치 준비를 미리 보고 누락 경로를 확인하세요.",
    _PATH: "사본 경로가 바뀌었거나 확인되지 않습니다. 원래 폴더와 교체된 파일을 보존하세요.",
    _LEDGER: "현재 장부의 크기와 정식 등록 위치를 원래 선택에 기록된 저장소·키와 대조하세요.",
    _COMPLETE: "같은 원래 선택의 후속 완료 결과와 파일별 영수증을 확인하세요. 완료 처리를 반복하지 마세요.",
    "staged_adoption_result_invalid": "위치 등록 실패의 원래 결과와 작업 상태를 함께 확인하세요.",
    "staged_adoption_journal_invalid": "위치 등록의 시작·종료 일지와 결과 연결을 확인하세요.",
    "staged_adoption_claim_missing": "같은 PC와 사용자 계정에 당시 위치 등록의 원본 승인 기록이 있는지 확인하세요.",
    "staged_adoption_claim_ambiguous": "당시 위치 등록 승인이 여러 건입니다. 각 승인과 대상 목록의 연결을 점검하세요.",
    "staged_adoption_claim_unverified": "당시 위치 등록 승인의 서명과 보관소를 확인하세요. 재승인하지 마세요.",
    "staged_adoption_manifest_missing": "당시 위치 등록에 사용한 비공개 대상 목록과 키 대응표를 확인하세요.",
    "staged_adoption_manifest_unverified": "위치 등록의 대상 목록과 현재 장부가 당시 승인과 일치하는지 확인하세요.",
    "staged_adoption_scope_mismatch": "선택값과 등록 대상의 저장소·객체·키가 같은 범위인지 확인하세요.",
    "staged_adoption_evidence_changed": "위치 등록 근거가 바뀌었습니다. 보존하고 새 파일로 다시 대조하세요.",
}


def guidance(holds):
    return list(dict.fromkeys(_HELP[i["reason_code"]] for i in holds if i["reason_code"] in _HELP))


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def classify(record, result, payload):
    if not record["terminal"]:
        return None
    if result["ok"] is False and result["exit_code"] == 1 and payload.get("ok") is False:
        if (payload.get("state") == "blocked" and payload.get("effects_state") == "unknown"
                and payload.get("reason_codes") == ["exact_human_approval_state_unknown"]
                and payload.get("cause_stage") == "domain_writer"
                and payload.get("cause_code") == "object_storage_adoption_remote_unavailable"):
            return "adoption"
        if (payload.get("schema") == preparation.CLEANUP_SCHEMA and payload.get("state") == "review_required"
                and payload.get("effects_state") != "unknown" and payload.get("local_effects_state") != "unknown"
                and payload.get("exact_human_approval_reconciliation") == {
                    "required": True, "reason_code": "approval_claim_reconciliation_required",
                    "automatic_retry_allowed": False}):
            return "partial"
    if (result["ok"] is True and result["exit_code"] == 0 and payload.get("ok") is True
            and payload.get("schema") == preparation.CLEANUP_SCHEMA and payload.get("state") == "complete"
            and payload.get("parent_selection_sha256") and payload.get("cleanup_summary")):
        evidence._consistent(payload, record)
        return "cleanup"
    return None


def _binding(sha):
    return plan_digest_approval_binding(ExactHumanApprovalOperation.migration_local_offload, sha)


def _choices(review, parent_sha):
    # Legacy results omit the selection digest. Search names only, under
    # this archive's review namespace. Load only an exact claim match.
    yield parent_sha
    yield from review.known_selections - {parent_sha}
    directory = controls._location(review.root, parent_sha, "batch-selection")[1].parent.parent
    with os.scandir(activity._safe_path(directory)) as entries:
        for n, entry in enumerate(entries):
            if n % 256 == 0:
                operation_cancellation.checkpoint()
            _require(n < 250000, _LINK)
            sha = "sha256:" + entry.name
            if (sha != parent_sha and sha not in review.known_selections and services.SHA256_REF_RE.fullmatch(sha)
                    and (Path(entry.path) / "batch-selection.bin").is_file()):
                yield sha


def _authenticate(review, payload, status, parent_sha, expected):
    reference, public = payload["exact_human_approval_reference"], payload["exact_human_approval"]
    _require(approvals._exact_public_reference_is_valid(reference) and public["status"] == status
             and public["one_use"] is True and all(public[k] == reference[k] for k in
                ("approval_id", "context_sha256", "approval_authority_sha256")), _CLAIM)
    aid = reference["approval_id"]
    path = review.root / approvals.CLAIMS_RELATIVE_ROOT / (aid + ".json")
    before = evidence._identity(path)
    sha = payload.get("selection_sha256")
    active = operation_cancellation.ACTIVE_CLAIM.get()
    if active is not None:
        _require(expected and (not sha or sha == expected["selection_sha256"]), _CLAIM)
        sha = expected["selection_sha256"]
        binding = _binding(sha)
        _require(active.approval_integrity_reference_status(reference, expected_operation=binding.operation,
                 expected_plan_sha256=binding.plan_sha256,
                 expected_target_binding_sha256=binding.target_binding_sha256) == status, _CLAIM)
    else:
        def read(key):
            claim, archive_id = approvals._authenticated_claim_document_core(review.root, aid, key)
            context = claim["context"]
            _require(claim["status"] == status and all(claim[k] == reference[k] for k in
                     ("approval_id", "context_sha256", "approval_authority_sha256"))
                     and context["operation"] == ExactHumanApprovalOperation.migration_local_offload.value
                     and context["archive_identity_sha256"] ==
                     approvals.exact_human_approval_archive_identity_sha256(archive_id), _CLAIM)
            return context["plan_sha256"], context["target_binding_sha256"]

        pair = workflow._production_key_provider().use_key(review.root, read, create_if_missing=False)
        for candidate in (sha,) if sha else _choices(review, parent_sha):
            binding = _binding(candidate)
            if pair == (binding.plan_sha256, binding.target_binding_sha256):
                sha = candidate
                break
        else:
            raise ValueError(_CLAIM)
    _require(evidence._identity(path) == before, _CLAIM)
    review.watched[path] = before
    return sha, activity.digest(before)


def _selection(review, sha):
    return dependencies._selection(review.root, review._read, sha, "batch-selection", review.protected)


def _count(value):
    _require(type(value) is int and value >= 0, _REPORT)
    return value


def _cleanup(review, payload, parent_sha, parent, success, expected):
    try:
        sha, claim_version = _authenticate(review, payload, "succeeded" if success else "started", parent_sha, expected)
    except operation_cancellation.OperationCancelled:
        raise
    except _ERRORS:
        raise ValueError(_CLAIM) from None
    _require(payload.get("parent_selection_sha256", parent_sha) == parent_sha, _LINK)
    child = parent if sha == parent_sha else _selection(review, sha)
    if child is not parent:
        preparation._ready_paths(parent_sha, parent, child)
    items = child["inventory"]["matches"]
    held = sum(_count(n) for n in payload["held_reasons"].values())
    deleted = _count(payload["deleted_count"])
    already = _count(payload["already_absent_after_intent"])
    _require(deleted + already + held == len(items) and success == (held == 0)
             and _count(payload["local_bytes_freed"]) <= sum(i["size"] for i in items)
             and payload.get("managed_folder_selected_bytes") == 0, _REPORT)
    entry = {"selection_sha256": sha, "approval_version_sha256": claim_version,
             "held_copy_count": held, "selected_copy_count": len(items)}
    if "parent_selection_sha256" not in payload:
        _require(not success and not any(k in payload for k in
                 ("selection_sha256", "cleanup_summary", "location_report_sha256", "failed_items")), _REPORT)
        return entry
    summary, failures = payload["cleanup_summary"], payload["failed_items"]
    original = len(parent["inventory"]["matches"])
    remaining = _count(summary["remaining_copy_count"])
    _require(_count(summary["original_copy_count"]) == original
             and _count(summary["completed_copy_count"]) + remaining == original
             and _count(summary["preparation_held_count"]) + held == remaining
             and _count(summary["cleanup_held_count"]) == len(failures) == held
             and Counter(f["reason_code"] for f in failures) == payload["held_reasons"], _REPORT)
    if failures:
        report = review._read(payload["location_report_sha256"], "location-report")
        _require(report["selection_sha256"] == sha and report["parent_selection_sha256"] == parent_sha
                 and all(k in payload and activity.digest(payload[k]) == activity.digest(v)
                         for k, v in report.items() if k != "git_event_paths"), _REPORT)
        failed = {f["item_ref"] for f in failures}
        _require(len(failed) == held and failed <= {preparation._ref(parent_sha, i["path"]) for i in items}, _REPORT)
    return {**entry, "remaining_copy_count": remaining}


def _copies(review, parent_sha, parent, progress):
    scope, items = parent["scope"], parent["inventory"]["matches"]
    folder = Path(scope["folder"])
    paths = {Path(item["path"]) for item in items}
    _require(items and len(items) == len(paths), _LINK)
    try:
        _require(activity._directory_state(folder) == scope["folder_state"], _PATH)
        review.monitor(folder, paths)
    except _ERRORS:
        raise ValueError(_PATH) from None
    manifest = review.root / "objects/manifests/files.jsonl"
    version = evidence._identity(manifest)
    _require(review.watched.get(manifest, version) == version, _LEDGER)
    if progress:
        progress("staged-operations", "원래 선택과 현재 장부를 대조합니다", 0, len(items))
    _, groups = migration.preservation._read_manifest_groups(review.root, progress=None)
    _require(evidence._identity(manifest) == version, _LEDGER)
    review.watched[manifest] = version
    with controls.batch_receipt_reader(review.root, parent_sha) as reader:
        return _compare_paths(review, parent_sha, scope, items, groups, version, reader, progress)


def _compare_paths(review, parent_sha, scope, items, groups, version, reader, progress):
    ledger, completed, pending = {}, set(), set()
    checked = set()
    for n, item in enumerate(items, 1):
        operation_cancellation.checkpoint()
        oid, key, size = item["object_id"], item["remote_key"], item["size"]
        if oid not in ledger:
            rows = groups.get(oid, ())
            _require(not migration._record_status(rows, size, scope["old_store"], scope["provider"],
                                                  key, scope["store"]), _LEDGER)
            location = migration.restore._remote_location(rows[0], provider_kind=scope["provider"],
                                                           store_ref=scope["store"], archive_root=review.root)
            ledger[oid] = (size, key, location is not None and location["remote_key"] == key)
        _require(ledger[oid][:2] == (size, key), _LEDGER)
        directory = Path(item["path"]).parent
        if directory not in checked:
            # A missing file under an inaccessible, moved or redirected parent
            # is not a confirmed absence at the original physical path.
            try:
                activity._directory_state(directory)
            except _ERRORS:
                raise ValueError(_PATH) from None
            checked.add(directory)
        reason, info = migration._batch_copy_state(review.root, parent_sha, item, reader=reader)
        if reason == "absent_after_recorded_cleanup":
            _require(ledger[oid][2], _LEDGER)
            completed.add(item["path"])
        elif reason is None:
            _require(info and activity.file_state(item["path"]) == item["state"], _PATH)
            pending.add(item["path"])
            review.protected_objects.add(oid)
        else:
            raise ValueError(_RECEIPT if reason.startswith("migration_absent_") else _PATH)
        if progress and (n % 100 == 0 or n == len(items)):
            progress("staged-operations", "경로별 완료 영수증과 실제 사본을 대조합니다", n, len(items))
    return {"original_copy_count": len(items), "completed_copy_count": len(completed),
            "remaining_copy_count": len(pending), "ledger_sha256": activity.digest([version, ledger]),
            "completed_paths_sha256": activity.digest(sorted(completed))}, pending


def _start(review, sha):
    parent = _selection(review, sha)
    _require(not parent.get("parent_selection_sha256") and parent["inventory"]["batch_git_evidence"]
             and parent["scope"]["batch_key_map"], _LINK)
    # Batch receipts are stored outside the archive. One directory watcher
    # guards the exact names, including names still absent at preview time.
    directory = controls._location(review.root, sha, "batch-selection")[1].parent.parent
    names = set()
    for item in parent["inventory"]["matches"]:
        slot = activity.digest([sha, activity.digest(item)])
        names.update(directory / slot[7:] / name for name in ("batch-done.bin", "batch-intent.bin"))
    review.monitor(directory, names)
    return parent


def _hold(review, ref, error, fallback):
    code = str(error) if isinstance(error, ValueError) and str(error) in _HELP else fallback
    review.hold(ref, code)
    review.holds[-1]["next_safe_action"] = _HELP[code]


def finish(review, history, request):
    pending = [(kind, record, output) for kind, record, output in history if kind != "cleanup"]
    if not request:
        for _, record, _ in pending:
            _hold(review, record["operation_ref"], None, _REQUIRED)
        return
    sha, expected, progress = request
    if not pending:
        _hold(review, None, None, _LINK)
        return
    checks = {}
    summary = review.comparison = {"schema": "wom-kit/staged-migration-comparison/v1",
                "parent_selection_sha256": sha, "operations": checks, "state": "unverified"}
    try:
        parent = _start(review, sha)
    except operation_cancellation.OperationCancelled:
        raise
    except _ERRORS as exc:
        for _, record, _ in pending:
            _hold(review, record["operation_ref"], exc, _LINK)
        return

    completions, partials, claim_refs = [], [], {}
    for kind, record, output in history:
        if kind == "cleanup" and output["parent_selection_sha256"] != sha:
            continue
        ref = record["operation_ref"]
        prior = expected["operations"].get(ref) if expected else None
        try:
            if kind == "adoption":
                from . import staged_adoption_evidence as adoption
                if progress:
                    progress("staged-operations", "이전 위치 등록 승인과 대상 범위를 확인합니다", None, None)
                check = adoption.resolve(review, record, output, sha, parent, expected=prior)
            else:
                check = _cleanup(review, output, sha, parent, kind == "cleanup", prior)
                when = operation_control._parse_timestamp(record["observed_at"])
                if kind == "partial":
                    partials.append((when, ref))
                elif check["remaining_copy_count"] == 0:
                    completions.append((when, ref))
            # Legacy adoption errors do not include the approval ID. Even a
            # unique authenticated candidate within each interval cannot
            # explain two distinct operations with overlapping intervals.
            aid = (check["approval_reference"] if kind == "adoption"
                   else output["exact_human_approval_reference"])["approval_id"]
            claim_refs.setdefault(aid, []).append((ref, kind))
            checks[ref] = check
        except operation_cancellation.OperationCancelled:
            raise
        except _ERRORS as exc:
            _hold(review, ref, exc, "staged_adoption_claim_unverified" if kind == "adoption" else _REPORT)

    for uses in claim_refs.values():
        if len(uses) > 1:
            for ref, kind in uses:
                _hold(review, ref, None, "staged_adoption_claim_ambiguous" if kind == "adoption" else _CLAIM)
                del checks[ref]
    if not checks or any(ref not in checks for _, ref in partials + completions):
        return
    try:
        counts, present = _copies(review, sha, parent, progress)
        summary.update(counts)
        for ref, check in checks.items():
            if "selected_copy_count" in check:
                selected = review._read(check["selection_sha256"], "batch-selection")["inventory"]["matches"]
                _require(sum(i["path"] in present for i in selected) <= check["held_copy_count"], _RECEIPT)
        _require(not (present and completions), _COMPLETE)
        if not present:
            for when, ref in partials:
                later = [entry for entry in completions if entry[0] > when]
                _require(later, _COMPLETE)
                checks[ref]["confirmed_by"] = max(later)[1]
        state = "overlap_protected" if present else "receipts_confirmed"
        summary.update(state="unverified" if review.holds else state,
                       linked_partial_count=sum("confirmed_by" in checks[ref] for _, ref in partials),
                       bounded_adoption_count=sum(kind == "adoption" and rec["operation_ref"] in checks
                                                  for kind, rec, _ in history),
                       protected_object_count=len(review.protected_objects))
    except operation_cancellation.OperationCancelled:
        raise
    except _ERRORS as exc:
        for _, record, _ in pending:
            if record["operation_ref"] in checks:
                _hold(review, record["operation_ref"], exc, _RECEIPT)
