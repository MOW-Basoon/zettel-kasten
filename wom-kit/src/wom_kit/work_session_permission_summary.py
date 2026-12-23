"""Public scope descriptions. Only the live approval broker can authorize a write."""

from . import work_session_permission as permission
from .exact_human_approval_windows import ExactHumanApprovalOperation as Operation

_HIGHLIGHTS = ("mint_zet", "project_version_update", "operator_feedback_body_write")
_OPERATIONS = {op.value: op for op in permission.GRANTABLE_OPERATIONS}
_UNAVAILABLE = {
    "work_session_caller_context_missing": "이 대화의 연결 정보가 없어 허용 범위를 확인할 수 없습니다.",
    "work_session_caller_session_mismatch": "다른 대화의 권한은 사용할 수 없습니다.",
    "work_session_grant_expired": "이 대화의 허용 기간이 끝났습니다.",
    "work_session_grant_legacy_shape": "이전 방식으로 저장한 권한은 사용할 수 없습니다.",
}
_MANUAL = "work_session_permission_manual"


def valid_checks(values):
    return (type(values) is list and 0 < len(values) <= len(_OPERATIONS)
            and all(type(name) is str and name in _OPERATIONS for name in values))


def _message(mode, count, checks, reason):
    if mode == permission.MODE_ALLOW_ALL:
        return "이 대화에서 모두 허용 · 발행과 업데이트 포함"
    if mode == permission.MODE_MANUAL:
        return "이 대화에서 수동 승인 · 작업마다 별도 확인"
    if mode != permission.MODE_LIMITED:
        return _UNAVAILABLE.get(reason, "이 대화의 실행 권한을 확인할 수 없습니다.")
    missing = tuple(not checks[name]["covered"] for name in _HIGHLIGHTS)
    publication = {
        (True, True): "발행과 업데이트는 별도 확인",
        (True, False): "발행은 별도 확인 · 업데이트 포함",
        (False, True): "발행 포함 · 업데이트는 별도 확인",
        (False, False): "발행과 업데이트 포함",
    }[missing[:2]]
    letter = "편지 작성은 별도 확인" if missing[2] else "편지 작성 포함"
    return f"이 대화에서 일부 허용 {count}개 · {publication} · {letter}"


def _projection(stage, mode, operations, checks, reason=None):
    count = len(_OPERATIONS) if mode == permission.MODE_ALLOW_ALL else len(operations)
    message = _message(mode, count, checks, reason)
    if stage == "preview":
        message = "적용 전 미리보기 · " + message
    return {
        "stage": stage, "mode": mode, "message_ko": message,
        "permitted_operation_count": count if mode is not None else None,
        "operation_checks": checks, "reason_code": reason,
        "dialog_only_actions": list(permission.DIALOG_ONLY_ACTIONS),
        "execution_permission_is_content_review": False,
        "observation_is_future_write_authority": False,
    }


def setting_summary(setting, *, preview=False):
    """Requested or verified stored scope, independent of process routing."""
    mode = permission.MODE_MANUAL if setting is None else setting["mode"]
    operations = () if setting is None else setting["operations"]
    stage = "preview" if preview else "applied"
    if setting is not None and not preview:
        expired = permission.permission_expired(setting)
        if expired is not False:
            reason = "work_session_grant_expired" if expired else "work_session_grant_legacy_shape"
            return _projection(stage, None, (), {}, reason)
    checks = {}
    for name in _HIGHLIGHTS:
        covered = mode == permission.MODE_ALLOW_ALL or name in operations
        reason = _MANUAL if mode == permission.MODE_MANUAL else "work_session_operation_not_granted"
        checks[name] = {"covered": covered, "reason_code": None if covered else reason}
    return _projection(stage, mode, operations, checks)


def caller_summary(grant, reason, *, check_operations=None, warnings_by_operation=None):
    """Use only a resolved grant. A recorded mode in another row proves nothing."""
    mode, operations = None, ()
    if grant is not None:
        mode, operations = grant.mode, grant.operations
    elif reason is None or reason == _MANUAL:
        mode, reason = permission.MODE_MANUAL, _MANUAL
    checks = {}
    for name in dict.fromkeys((*_HIGHLIGHTS, *(check_operations or ()))):
        refusal = reason if grant is None else permission.operation_refusal(
            grant, _OPERATIONS[name], (warnings_by_operation or {}).get(name, ())
        )
        checks[name] = {"covered": refusal is None, "reason_code": refusal}
    return _projection("caller", mode, operations, checks, reason)


def preview_scope(root, operation: Operation, *, warnings=()):
    """Read-only preview, never part of the approval digest or a stored grant."""
    context = permission._current_context()
    if context is None:
        return caller_summary(None, "work_session_caller_context_missing")
    if root is None:
        return caller_summary(None, "work_session_grant_unavailable")
    grant, reason = permission.resolve_grant_outcome(root, **context)
    return caller_summary(grant, reason, check_operations=[operation.value],
                          warnings_by_operation={operation.value: warnings})


def project_update_preview_scope(inspection_root, result):
    """A cleanup or recovery preflight may prohibit even reading archive identity."""
    if (result.get("mode") != "dry_run" or result.get("client_archive_accessed") is False
            or result.get("archive_identity_metadata_read") is False):
        return None
    if permission._current_context() is None:
        return caller_summary(None, "work_session_caller_context_missing")
    from . import archive_services

    try:
        root = archive_services.wom_kit_project_version_update_approval_archive_root(inspection_root)
    except (archive_services.ArchiveServiceError, OSError, ValueError):
        root = None
    return preview_scope(root, Operation.project_version_update)
