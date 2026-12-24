"""Read-only reconciliation for an interrupted formal storage adoption.

An immutable HEAD receipt may exist before its field checkpoint.  Only a
signed, started approval and its exact ordered checkpoint prefix can make that
boundary resumable.  The original resume writer rechecks the provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import archive_services as services
from . import object_storage_adoption as adoption
from .exact_approval_claims import _claims_boundary_default
from .exact_human_approval_workflow import _discover_exact_human_approved_transaction_resume_core
from .exact_operation_manifest import (
    _read_exact_operation_resume_checkpoint_state,
    exact_operation_execution_sha256,
)


@dataclass(frozen=True, repr=False)
class Recovery:
    approval_id: str
    execution_sha256: str
    summary: dict[str, Any]


def instructions(manifest_sha256: str, *, resume: bool = False, key_map: bool = False) -> str:
    mode = "--approve --resume" if resume else "--dry-run --recovery-status"
    command = (
        f"archive object-storage-adopt-existing <archive-root> --formal-adoption {mode} "
        f"--expected-manifest-sha256 {manifest_sha256} --reviewed-by <original-reviewer> --format json"
    )
    if key_map:
        command += " --key-map <original-key-map>"
    if resume:
        command += (
            " --store-ref <original-store-ref> --provider-kind <original-provider>"
            " --endpoint-host <original-host> --bucket <original-bucket> --region <original-region>"
            " --access-key-id-ref <original-access-ref> --secret-access-key-ref <original-secret-ref>"
        )
    return command


def _summarize(plan, state):
    count = len(plan.specs)
    receipts = verified = pending = receipt_bytes = unconfirmed_bytes = 0
    for ordinal, spec in enumerate(plan.specs):
        receipt = adoption._read_receipt(plan, spec)
        journal_done = ordinal in state.verified_items
        if receipt is None:
            if journal_done or state.completed_fields[ordinal]:
                raise adoption.ObjectStorageAdoptionError("object_storage_adoption_receipt_conflict")
            unconfirmed_bytes += spec.size_bytes
            continue
        if ordinal not in state.started_items:
            # Another execution's effects cannot fill a gap in this one.
            raise adoption.ObjectStorageAdoptionError("object_storage_adoption_receipt_conflict")
        receipts += 1
        receipt_bytes += spec.size_bytes
        verified += int(journal_done)
        pending += int(spec.formal_adoption_eligible)

    projected = 0
    if plan.adoption_specs:
        if adoption._batch_state(plan) is not None:
            if count not in state.started_items:
                raise adoption.ObjectStorageAdoptionError("object_storage_adoption_plan_changed")
            projected = len(plan.adoption_specs)
        elif state.completed_fields[count]:
            raise adoption.ObjectStorageAdoptionError("object_storage_adoption_plan_changed")

    return {
        "operation_ref": plan.manifest.manifest_sha256,
        "object_count": count,
        "checkpoint_rows": len(state.rows),
        "journal_verified_count": verified,
        "verified_receipt_count": receipts,
        "verified_receipt_bytes": receipt_bytes,
        "receipt_pending_journal_count": receipts - verified,
        "pending_projection_count": pending - projected,
        "projected_count": projected,
        "unconfirmed_count": count - receipts,
        "unconfirmed_bytes": unconfirmed_bytes,
        "resume_head_count": receipts + 2 * (count - receipts),
        "content_hash_verified": False,
        "byte_verified_count": 0,
        "verification_scope": "remote_presence_and_size_not_content_hash",
    }


def discover(plan: adoption.ObjectStorageFormalAdoptionPlan, *, reviewer: str) -> Recovery:
    """Find one exact started claim, without mutating it or exposing its id."""
    if plan.manifest is None or not plan.loaded_from_control:
        raise adoption.ObjectStorageAdoptionError("object_storage_adoption_resume_invalid")
    adoption._require_manifest_index_authority(plan)
    context = adoption.object_storage_formal_adoption_context(plan, reviewer_claim=reviewer)
    selected = []

    def guard(claim):
        authority = adoption._assert_approved(plan, claim, context)
        execution = exact_operation_execution_sha256(plan.manifest, approval_authority=authority)
        state = _read_exact_operation_resume_checkpoint_state(
            plan.archive_root, plan.manifest,
            execution_sha256=execution, approval_authority=authority,
        )
        if state is None:
            return False
        selected.append((execution, state))
        return True

    approval_id = _discover_exact_human_approved_transaction_resume_core(
        plan.archive_root, context, guard, lambda _claim: False,
        resume_boundary=_claims_boundary_default(plan.archive_root),
    )
    if not isinstance(approval_id, str) or len(selected) != 1:
        raise adoption.ObjectStorageAdoptionError("object_storage_adoption_resume_invalid")
    execution, state = selected[0]
    summary = _summarize(plan, state)
    needs_map = any(
        not services.object_storage_map_key_binds_digest_segment(s.remote_key, s.object_id[7:])
        for s in plan.specs
    )
    summary.update({
        "resume_supported": True,
        "original_key_map_required": needs_map,
        "resume_execution_sha256": execution,
        "automatic_retry_allowed": False,
        "next_safe_actions": [
            instructions(plan.manifest.manifest_sha256, resume=True, key_map=needs_map),
            "Resume only this interrupted approval. Keep all receipts and checkpoints. "
            "After ledger projection, use object-storage-restore --verify-only --dry-run "
            "with the same object selection before making any offload decision.",
        ],
    })
    return Recovery(approval_id, execution, summary)


def bound_transport_factory(plan, args, factory):
    """Check the registered private target before contacting a provider."""
    from . import migration_offload

    expected = {
        "service": "s3",
        "endpoint_host": str(args.endpoint_host or "").strip(),
        "region": str(args.region or services.R2_DEFAULT_REGION).strip(),
        "bucket": str(args.bucket or "").strip(),
    }

    def connect():
        transport = factory()
        try:
            migration_offload._check_binding(
                plan.archive_root, plan.provider_kind, plan.store_ref, expected, transport,
            )
        except Exception:
            raise adoption.ObjectStorageAdoptionError(
                "object_storage_adoption_setup_evidence_mismatch"
            ) from None
        return transport
    return connect


def failure_summary(*, manifest_sha256, reviewer, load_control, reason, inspect):
    """Recover progress only from durable records after the writer exits."""
    actions = [instructions(
        manifest_sha256, key_map=reason == "object_storage_adoption_original_key_map_required"
    )]
    summary = {
        "operation_ref": manifest_sha256,
        "automatic_retry_allowed": False,
        "resume_supported": False,
    }
    if inspect:
        try:
            summary.update(discover(load_control(), reviewer=reviewer).summary)
        except Exception:
            # Never replace the writer's cause or turn damaged evidence into
            # zero work. The explicit status command reports the actual hold.
            summary["reconciliation_required"] = True
    if not summary["resume_supported"]:
        actions.append(
            "Keep the original approval, private control, key map, checkpoint journal and receipts. "
            "Do not edit, finalize or retry the original write. Stop if the evidence cannot be reconciled."
        )
    else:
        if summary["original_key_map_required"]:
            actions[0] = instructions(manifest_sha256, key_map=True)
        actions.extend(summary["next_safe_actions"])
    summary["next_safe_actions"] = actions
    return summary
