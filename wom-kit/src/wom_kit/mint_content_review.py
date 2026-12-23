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
    if receipt["abstract_review_basis"]:
        reasons["abstract"] = "발행할 요약이 본문의 뜻과 맞는지 확인해야 합니다."
    if receipt["warnings"]:
        reasons["warnings"] = "발행 전에 현재 경고를 확인하고 수용 여부를 결정해야 합니다."
    return {
        "content_review_sha256": hashlib.sha256(encoded).hexdigest(),
        "content_review": {
            "pending_affirmations": pending,
            "recorded_affirmations": recorded,
            "provided_affirmations": provided,
            "review_reasons": reasons,
            "warnings_require_review": bool(receipt["warnings"]),
            "execution_permission_is_content_review": False,
            "reuse_option": "--expected-content-review-sha256",
        },
    }
