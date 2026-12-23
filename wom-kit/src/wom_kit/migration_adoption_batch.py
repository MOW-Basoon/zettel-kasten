"""Collect independent remote observations before publishing exactly the matched locations."""
from __future__ import annotations

import os
import time
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import migration_review_control as control
from . import object_storage_adoption as adoption
from . import object_storage_cleanup as cleanup
from .exact_human_approval_windows import ExactHumanApprovalOperation
from .exact_human_approval_workflow import _execute_exact_human_approved_write
from .migration_remote_proof import MigrationProofStore
from .operation_approval_binding import plan_digest_approval_binding
from .operation_cancellation import checkpoint
from .remote_preservation_proof import PreservationVerifier


_PAGE = "wom-kit/migration-location-observation-page/v1"
_REVIEW = "wom-kit/migration-location-observations/v1"
_PAGE_SIZE = 128


def item_reference(selection, object_id):
    return activity.digest(["migration-location-item", selection, object_id])


def _store(root, project, document):
    digest = activity.digest(document)
    control.save(root, digest, "location-report", document, outside=project)
    return digest


def _read(root, digest, schema):
    document = control.read(root, digest, "location-report")
    if document.get("schema") != schema or activity.digest(document) != digest:
        raise adoption._fail("object_storage_adoption_control_invalid")
    return document


def load_for_publication(plan, transport, attempt):
    """Authenticate both observations under the separately approved publication plan.

    The per-invocation secret is never persisted. A new invocation must observe
    the provider again; a strong version can authenticate a retained byte proof.
    The ordinary formal-adoption command and its recovery still query the provider.
    """
    from .migration_offload import _check_binding

    summary = _read(plan.archive_root, plan.migration_observation_sha256, _REVIEW)
    if (type(attempt) is not bytes or len(attempt) != 32
            or adoption._sha_bytes(attempt) != summary.get("attempt_sha256")
            or plan.archive_id != summary.get("archive_id") or plan.provider_kind != summary.get("provider")
            or plan.store_ref != summary.get("store") or plan.key_map_sha256 != summary.get("key_map_sha256")):
        raise adoption._fail("object_storage_adoption_control_invalid")
    _check_binding(plan.archive_root, plan.provider_kind, plan.store_ref, summary["remote"], transport)
    expected = {spec.object_id: spec for spec in plan.specs}
    observed = {}
    for ordinal, digest in enumerate(summary["pages"]):
        page = _read(plan.archive_root, digest, _PAGE)
        if (page["attempt_sha256"] != summary["attempt_sha256"] or page["selection_sha256"] != summary["selection_sha256"]
                or page["ordinal"] != ordinal):
            raise adoption._fail("object_storage_adoption_control_invalid")
        for entry in page["matched"]:
            oid = entry["object_id"]
            spec = expected.get(oid)
            if (spec is None or oid in observed or not spec.formal_adoption_eligible
                    or entry["key_sha256"] != adoption._sha(spec.remote_key) or entry["size"] != spec.size_bytes):
                raise adoption._fail("object_storage_adoption_control_invalid")
            # Disposal may have started since this exact object was probed.
            # Check again inside the publication's archive writer lock.
            cleanup.assert_remote_available(plan.archive_root, store_ref=plan.store_ref,
                                            remote_key=spec.remote_key, object_id=oid)
            observed[oid] = entry["observed_at"]
    if observed.keys() != expected.keys():
        raise adoption._fail("object_storage_adoption_control_invalid")
    return observed


def _probe(root, scope, verifier, oid, remote_key, size):
    try:
        cleanup.assert_remote_available(root, store_ref=scope["store"], remote_key=remote_key, object_id=oid)
    except cleanup.ObjectStorageCleanupError as error:
        return {"stage": "remote_availability", "reason_code": error.code}
    response, history = verifier.read_presence(key=remote_key, heartbeat=checkpoint)
    head = adoption.ObjectStorageHeadQueryAdapter.classify(response, expected_size=size)
    if head.state != "verified_match":
        detail = {"stage": "location_registration_head", "reason_code": "object_storage_adoption_remote_" + head.state}
        if head.reason:
            detail["provider_reason"] = head.reason
        if head.http_status is not None:
            detail["http_status"] = head.http_status
        if history:
            detail["retry_history"] = history
        return detail
    # Independent of the first presence/size check, authenticate the current
    # remote contents via full GET or a matching validator of a full GET.
    result = verifier.verify(key=remote_key, object_id=oid, size=size, heartbeat=checkpoint, require_current=True)
    if result["state"] != "verified_match":
        detail = {"stage": "location_registration_content", "reason_code": "remote_" + result["state"]}
        if result.get("reason"):
            detail["provider_reason"] = result["reason"]
        if type(result.get("http_status")) is int:
            detail["http_status"] = result["http_status"]
        if result.get("retry_history"):
            detail["retry_history"] = result["retry_history"]
        return detail
    return None


def _collect(root, selection, scope, inventory, pending, already_registered, factory, attempt, progress):
    from .migration_offload import _check_binding, _key_map_sha256

    if pending.keys() & already_registered.keys():
        raise adoption._fail("object_storage_adoption_plan_changed")
    candidates = {**pending, **already_registered}
    if not candidates:
        empty_io = PreservationVerifier(None, store_ref=scope["store"], execution_sha256=selection).metrics()
        return {"registered_ids": frozenset(), "verified_existing_ids": frozenset(),
                "held": {}, "item_refs": [], "progress_checkpoint_sha256": None,
                "metrics": {**empty_io, "presence_head_count": 0, "registration_objects_checked": 0,
                            "registration_objects_held": 0, "registration_seconds": 0.0}}, set()
    key_map = activity._safe_path(scope["batch_key_map"])
    if _key_map_sha256(key_map) != scope["batch_key_map_sha256"]:
        raise adoption._fail("object_storage_adoption_key_map_invalid")
    selected = {}
    for item in inventory["matches"]:
        oid = item["object_id"]
        if oid in candidates:
            identity = (item["remote_key"], item["size"])
            if identity[0] != candidates[oid] or selected.setdefault(oid, identity) != identity:
                raise adoption._fail("object_storage_adoption_plan_changed")
    if selected.keys() != candidates.keys():
        raise adoption._fail("object_storage_adoption_plan_changed")
    project = Path(inventory["batch_git_evidence"]["project"])
    transport = factory()
    _check_binding(root, scope["provider"], scope["store"], scope["remote"], transport)
    proofs = MigrationProofStore(root, project=project, provider=scope["provider"])
    verifier = PreservationVerifier(transport, store_ref=scope["store"], execution_sha256=selection,
                                    proof_store=proofs, retry_transient_reads=True)
    nonce = adoption._sha_bytes(attempt)
    started = time.monotonic()
    last = started
    total = len(selected)
    ready, held, failures, pages = set(), {}, [], []
    verified_existing = set()
    matched_page, existing_page, held_page = [], [], []
    from .migration_progress import ByteProgress
    checked_bytes = 0
    total_bytes = sum(size for _, size in selected.values())
    if progress:
        progress("migration_location_registration", ByteProgress("start checking selected remote locations",
                                                                  0, total_bytes), 0, total)
    for index, (oid, (key, size)) in enumerate(sorted(selected.items()), 1):
        problem = _probe(root, scope, verifier, oid, key, size)
        if problem:
            detail = {"item_ref": item_reference(selection, oid), **problem}
            held[oid] = problem["reason_code"]
            held_page.append(detail)
            failures.append(detail)
        else:
            observation = {"object_id": oid, "key_sha256": adoption._sha(key), "size": size,
                           "observed_at": adoption._now_iso()}
            if oid in pending:
                matched_page.append(observation)
                ready.add(oid)
            else:
                existing_page.append(observation)
                verified_existing.add(oid)
        checked_bytes += size
        elapsed = time.monotonic() - started
        boundary = index % _PAGE_SIZE == 0 or index == total
        if boundary:
            page = {"schema": _PAGE, "selection_sha256": selection, "attempt_sha256": nonce,
                    "ordinal": len(pages), "matched": matched_page, "verified_existing": existing_page, "held": held_page,
                    "checked": index, "total": total,
                    "metrics": {**verifier.metrics(), "presence_head_count": verifier.presence_head_count}}
            pages.append(_store(root, project, page))
            matched_page, existing_page, held_page = [], [], []
        if progress and (boundary or time.monotonic() - last >= 2):
            rate = index / max(elapsed, 0.001)
            io = verifier.metrics()
            message = (f"Checked {index}/{total} locations, {total-index} remaining, {rate:.2f} objects/s, "
                       f"{len(held)} held, "
                       f"whole GET {io['full_get_count']} ({io['full_get_bytes']} B), "
                       f"proof reuse {io['proof_reuse_count']} ({io['proof_reuse_bytes']} B)")
            if boundary:
                message += ", private checkpoint " + pages[-1]
            progress("migration_location_registration", ByteProgress(message, checked_bytes, total_bytes), index, total)
            last = time.monotonic()
    summary = {"schema": _REVIEW, "archive_id": scope["archive_id"], "provider": scope["provider"],
               "store": scope["store"], "remote": scope["remote"], "key_map_sha256": scope["batch_key_map_sha256"],
               "selection_sha256": selection, "attempt_sha256": nonce, "pages": pages}
    metrics = {**verifier.metrics(), "presence_head_count": verifier.presence_head_count,
               "registration_objects_checked": total, "registration_objects_held": len(held),
               "registration_seconds": round(time.monotonic() - started, 3)}
    return {"registered_ids": frozenset(), "verified_existing_ids": frozenset(verified_existing),
            "held": held, "item_refs": failures, "metrics": metrics,
            "progress_checkpoint_sha256": _store(root, project, summary)}, ready


def prepare_locations(root, *, selection_sha256, preparation_sha256, scope, inventory, pending, reviewer,
                      factory, already_registered=None, progress=None):
    """Prepare a new observation, then formally approve only its independently verified subset."""
    root = Path(root).resolve()
    operation = ExactHumanApprovalOperation.migration_remote_verification
    binding = plan_digest_approval_binding(operation, preparation_sha256)
    attempt = os.urandom(32)
    result, ready = {}, set()

    def observe(claim):
        cleanup._authorize(root, operation=operation.value, reviewed_by=reviewer, exact_human_approval_claim=claim,
                           expected_plan_sha256=preparation_sha256, expected_exact_approval_plan_sha256=binding.plan_sha256,
                           expected_exact_approval_target_binding_sha256=binding.target_binding_sha256)
        observed, matched = _collect(root, selection_sha256, scope, inventory, pending, already_registered or {},
                                     factory, attempt, progress)
        result.update(observed)
        ready.update(matched)
        return {"ok": True, "state": "remote_locations_checked", "checked": result["metrics"]["registration_objects_checked"],
                "matched": len(ready) + len(result["verified_existing_ids"]),
                "progress_checkpoint_sha256": result["progress_checkpoint_sha256"]}

    approval = _execute_exact_human_approved_write(
        root, binding.context(archive_id=scope["archive_id"], reviewer_claim=reviewer), observe,
    )
    if not approval.get("ok") or not result:
        raise adoption._fail("object_storage_adoption_approval_required")
    result["formal_result"] = None
    if not ready:
        return result
    if progress:
        progress("migration-location-plan", "start preparing registration of verified locations", 0, len(ready))
    plan = adoption.plan_object_storage_formal_adoption(
        root, key_map_path=activity._safe_path(scope["batch_key_map"]), provider_kind=scope["provider"],
        store_ref=scope["store"], selected_object_ids=frozenset(ready),
        migration_observation_sha256=result["progress_checkpoint_sha256"],
    )
    if (plan.key_map_sha256 != scope["batch_key_map_sha256"] or
            {s.object_id: s.remote_key for s in plan.adoption_specs} != {oid: pending[oid] for oid in ready}):
        raise adoption._fail("object_storage_adoption_plan_changed")

    last_emit = None

    def formal_progress(event):
        nonlocal last_emit
        now = time.monotonic()
        if last_emit is None or now - last_emit >= 2 or event.stage == "completed":
            progress("migration_location_publication", "Registering confirmed remote locations, " + event.stage,
                     event.completed_items, event.total_items)
            last_emit = now

    result["formal_result"] = adoption.execute_object_storage_formal_adoption(
        plan, reviewer_claim=reviewer, transport_factory=factory, migration_attempt=attempt,
        progress_hook=formal_progress if progress else None,
    )
    if not result["formal_result"].get("ok"):
        raise adoption._fail("object_storage_adoption_plan_changed")
    from .migration_offload import _pending_locations
    if _pending_locations(root, {oid: pending[oid] for oid in ready}, scope, progress=progress):
        raise adoption._fail("object_storage_adoption_plan_changed")
    result["registered_ids"] = frozenset(ready)
    return result
