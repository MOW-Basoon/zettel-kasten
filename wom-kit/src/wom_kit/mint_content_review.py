"""Describe mint's content questions without storing answers or granting a write."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


_LEGACY = "legacy_source_fidelity_reviewed"
_REASONS = {
    "one_clear_purpose": "글의 핵심이 하나로 분명한지는 작성자가 판단해야 합니다.",
    "sensitive_content_reviewed": "민감한 정보가 있다면 지금 정한 공개 범위가 적절한지 확인해야 합니다.",
    _LEGACY: "이전 AI 초안은 원문 대조 기록이 없어 사람이 원문과 글을 대조해야 합니다.",
}


def compare_reviewed_candidate(
    *,
    mode: str,
    source: bytes | None,
    body: bytes,
    abstract: Any,
    approved_candidate_unchanged: bool,
    historical_intake_bound: bool,
) -> dict[str, Any]:
    """Compare only the authenticated snapshot, never a user-supplied path.

    A reviewed candidate covers the body, abstract, evidence, and audience.
    Reuse covers the content check only. It cannot authorize publication.
    """
    from .source_summary_review import compare_summary

    text = body.decode("utf-8")
    if mode == "verbatim":
        source_check = {"state": "verified_region", "findings": []}
    elif mode != "faithful_summary":
        source_check = {"state": "separate_derivative", "findings": []}
    elif source is None:
        source_check = {"state": "binary_source", "findings": []}
    else:
        source_check = compare_summary(source.decode("utf-8"), text)
    abstract_check = (
        compare_summary(text, abstract)
        if isinstance(abstract, str) and abstract.strip()
        else {"state": "abstract_unavailable", "findings": []}
    )
    if source_check["findings"] or abstract_check["findings"]:
        action = "review_differences"
    elif not approved_candidate_unchanged:
        action = "review_changed_candidate"
    else:
        action = "retain_draft_review"
    return {
        "current_source_matches_receipt": True,
        "historical_intake_bound": historical_intake_bound,
        "approved_candidate_unchanged": approved_candidate_unchanged,
        "source_to_body": source_check,
        "body_to_abstract": abstract_check,
        "action": action,
        "context_review_pairs": [
            pair
            for pair, check in (
                ("source_to_body", source_check),
                ("body_to_abstract", abstract_check),
            )
            if check["state"] in {
                "requires_context", "binary_source", "separate_derivative"
            }
        ],
        "semantic_fidelity_machine_verified": False,
    }


_DETAILS = {
    "number_changed": "수치",
    "date_changed": "날짜",
    "person_changed": "담당자",
    "negation_changed": "긍정·부정 표현",
    "status_changed": "검토·확정 여부",
}


def _warning_reason(comparison: dict[str, Any] | None, warnings: list[str]) -> str:
    reasons = []
    explained = set()
    for pair, target, basis in (
        ("source_to_body", "본문", "원문"),
        ("body_to_abstract", "한 줄 요약", "본문"),
    ):
        code = f"{pair}_difference_requires_review"
        if not comparison or code not in warnings:
            continue
        findings = comparison[pair]["findings"]
        if findings:
            explained.add(code)
            # Bound the prose. The full list remains in the comparison.
            items = ", ".join(
                f"{item['sentence']}번째 문장의 {_DETAILS[item['code']]}"
                for item in findings[:3]
            )
            reasons.append(f"{target}에서 {items} 부분을 {basis}과 대조해 주세요.")
            if len(findings) > 3:
                reasons.append(f"추가로 확인할 차이가 {len(findings) - 3}건 있습니다.")
    if any(warning not in explained for warning in warnings):
        reasons.append("발행 전에 현재 경고를 확인하고 수용 여부를 결정해야 합니다.")
    return " ".join(reasons)


def mint_content_review_fields(root: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Hash the material reviewed, never the transient answer or approval state.

    The file digest covers the full frontmatter (including attribution and
    visibility), abstract and body. Also bind the effective questions, warnings
    and source evidence that can change outside the file. Keep this projection
    out of the receipt and the existing exact-operation approval digest.
    """
    rows = receipt["checklist"]
    fidelity_state = (receipt["source_fidelity"] or {}).get("state")
    legacy = fidelity_state in {"legacy_human_review_required", "legacy_human_reviewed"}
    basis = {
        "schema": "mint_content_review_v1",
        "root": os.path.normcase(str(root.resolve())),
        "archive_id": receipt["archive_id"],
        "draft": receipt["source"],
        "zettel_id": receipt["zettel"]["id"],
        "target": receipt["target"]["path"],
        "abstract_review_basis": receipt["abstract_review_basis"],
        "source_plan": receipt["source_fidelity_publication_plan_sha256"],
        "legacy_source_review": legacy,
        "questions": [(row["id"], row["question"], row["required"]) for row in rows],
        "near_duplicates": receipt["near_duplicates"],
        "warnings": receipt["warnings"],
    }
    comparison = receipt.get("source_comparison")
    if comparison:
        basis["source_comparison"] = comparison
    encoded = json.dumps(basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
    pending: list[str] = []
    recorded: list[str] = []
    provided: list[str] = []
    for row in rows:
        item = row["id"]
        if item not in _REASONS:
            continue
        if row["status"] == "passed":
            if row["source"] == "cli_affirmation":
                provided.append(item)
            elif row["source"] in {"mint_frontmatter", "legacy_promotion_frontmatter"}:
                recorded.append(item)
        elif row["required"] and row["status"] == "needs_human_review":
            pending.append(item)
    if legacy:
        (provided if fidelity_state == "legacy_human_reviewed" else pending).append(_LEGACY)

    reasons = {item: _REASONS[item] for item in pending}
    if receipt["abstract_review_basis"] and (
        not comparison or not comparison["approved_candidate_unchanged"]
    ):
        reasons["abstract"] = "발행할 요약이 본문의 뜻과 맞는지 확인해야 합니다."
    if receipt["warnings"]:
        reasons["warnings"] = _warning_reason(comparison, receipt["warnings"])
    return {
        "content_review_sha256": hashlib.sha256(encoded).hexdigest(),
        "content_review": {
            "pending_affirmations": pending,
            "recorded_affirmations": recorded,
            "provided_affirmations": provided,
            "review_reasons": reasons,
            **({"source_review_action": comparison["action"]} if comparison else {}),
            "warnings_require_review": bool(receipt["warnings"]),
            "execution_permission_is_content_review": False,
            "reuse_option": "--expected-content-review-sha256",
        },
    }
