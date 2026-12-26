"""Read-only evidence for an interrupted paired offload.

The exact writer removes the migration copy first. A matching sealed done
receipt and an absent file are both required to count that removal. The
managed file has its own exact receipt and the batch publishes its ledger
projection later. This observer can never issue an approval or finish a write.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import captured_copy_selection as paired
from . import object_storage_offload as offload
from . import object_storage_preservation as preservation
from . import object_storage_restore as restore
from . import staged_cleanup_evidence as evidence


_SCHEMA = "wom-kit/paired-copy-outcome/v1"
_KINDS = ("migration", "managed")
_STATUSES = ("removed", "present", "unknown")
_COUNTS = tuple(f"{state}_{unit}" for state in _STATUSES for unit in ("count", "bytes"))
_TOTALS = (
    "pair_count", "managed_receipts", "migration_receipts", "migration_intents",
    "missing_without_migration_receipt", "missing_without_managed_receipt",
    "one_copy_remaining", "both_removed", "both_present",
    "ledger_available", "ledger_offloaded", "ledger_unknown", "ledger_mismatch",
)
_CHECK = ("Use object-storage-offload <archive-root> --store-ref <same store> --provider-kind <same provider> "
          "--apply-migration <same selection> --include-managed --inspect-pair-outcome <original plan_sha256> "
          "--dry-run --format json. This checks local copies and receipts without storage credentials or approval.")
_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, IndexError,
           services.ArchiveServiceError)


def _initial(plan, *, full):
    result = {key: 0 for key in _TOTALS}
    result.update(schema=_SCHEMA, pair_count=len(plan.specs),
                  present_bytes_rehashed=full, remote_rechecked_by_inspection=False,
                  prior_approval_reusable=False, deletion_authorized=False)
    for kind in _KINDS:
        result[kind] = {key: 0 for key in _COUNTS}
    return result


def _add(summary, kind, status, size):
    summary[kind][status + "_count"] += 1
    summary[kind][status + "_bytes"] += size


def _unknown(plan):
    result = _initial(plan, full=False)
    result["ledger_unknown"] = len(plan.specs)
    for spec in plan.specs:
        for kind in _KINDS:
            _add(result, kind, "unknown", spec.size_bytes)
    return result


def _candidate_map(plan, record, selection):
    from . import captured_copy_offload as writer
    scope = record["scope"]
    candidates = writer._candidates(record)
    counts = Counter(item["object_id"] for item in candidates)
    items = {item["object_id"]: item for item in candidates}
    writer._require(plan.specs and plan.concurrent and scope["archive_id"] == plan.archive_id
                    and scope["store"] == plan.store_ref and scope["provider"] == plan.provider_kind
                    and len({spec.object_id for spec in plan.specs}) == len(plan.specs),
                    "migration_pair_scope_unverified")
    for spec in plan.specs:
        item = items.get(spec.object_id)
        writer._require(item and counts[spec.object_id] == 1 and spec.pair
                        and spec.pair["selection"] == selection
                        and spec.remote_key == item["remote_key"] and spec.size_bytes == item["size"],
                        "migration_pair_scope_unverified")
    return items


def _migration_status(item, spec, receipts, scope, result, full):
    source, path = Path(scope["folder"]), Path(item["path"])
    if (not path.is_absolute() or not path.is_relative_to(source) or path == source
            or ".." in path.parts or activity._directory_state(source) != scope["folder_state"]):
        return "unknown"
    token = activity.digest([item, spec.pair])
    intent = receipts.intent(token)
    done = receipts.completed(token)
    if intent == spec.pair:
        result["migration_intents"] += 1
    if done == spec.pair:
        result["migration_receipts"] += 1
    if (intent is not None and intent != spec.pair) or (done is not None and done != spec.pair):
        return "unknown"
    activity._safe_path(path.parent)
    identity = offload._file_identity(path)
    if identity is None:
        # _file_identity also returns None for unsupported links.
        try:
            path.lstat()
        except FileNotFoundError:
            if done == intent == spec.pair:
                return "removed"
            result["missing_without_migration_receipt"] += 1
        return "unknown"
    state = item["state"]
    if (done is not None or identity != {**state["identity"], "size": state["size"],
                                        "mtime_ns": state["mtime_ns"]}):
        return "unknown"
    if full and activity.file_state(path) != state:
        return "unknown"
    return "present"


def _managed_status(plan, spec, item, row, captures, result, full):
    from . import captured_copy_offload as writer
    root = plan.archive_root
    if any(services.objet_capture_path_chain_blockers(root, relative)
           for relative in (spec.local_relative, spec.receipt_relative)):
        return "unknown", None
    path = services.archive_internal_path(root, spec.local_relative)
    receipt = offload._read_receipt(plan, spec)
    removed = receipt is not None and receipt["offload_status"] == offload.STATUS_BYTES_OFFLOADED
    if removed:
        result["managed_receipts"] += 1
    activity._safe_path(path.parent)
    identity = offload._file_identity(path)
    if identity is None:
        try:
            path.lstat()
        except FileNotFoundError:
            if removed:
                return "removed", receipt
            result["missing_without_managed_receipt"] += 1
        return "unknown", None
    if (removed or captures is None or not row
            or spec.pair["proof"] != writer._capture_proof(root, row, item, captures, expected_identity=identity)):
        return "unknown", receipt
    if full:
        state = activity.file_state(path)
        if state["sha256"] != spec.object_id[7:] or offload._file_identity(path) != identity:
            return "unknown", receipt
    return "present", receipt


def _ledger_status(row, spec, receipt):
    if not row:
        return "unknown"
    locations = [loc for loc in restore._locations(row)
                 if loc.get("provider") == "local" and loc.get("path") == spec.local_relative]
    if len(locations) == 1:
        loc = locations[0]
        if offload._location_is_active(loc, spec.local_relative):
            return "available"
        if (offload._location_is_offloaded(loc, spec.local_relative)
                and receipt and loc.get("offload_receipt_ref") == spec.receipt_relative
                and loc.get("offloaded_at") == receipt.get("completed_at")):
            return "offloaded"
    return "unknown"


def _observe(plan, record, selection, *, full, progress=None):
    from . import migration_offload as migration
    items = _candidate_map(plan, record, selection)
    result = _initial(plan, full=full)
    receipts = paired.PairReceipts(plan.archive_root, record, migration._selection_directory(selection))
    try:
        _, groups = preservation._read_manifest_groups(plan.archive_root, progress=None)
        rows = {oid: records[0] for oid, records in groups.items() if oid in items and len(records) == 1}
    except _ERRORS:
        rows = {}
    try:
        captures = evidence.CaptureEvidence(plan.archive_root, rows)
    except _ERRORS:
        captures = None
    for index, spec in enumerate(plan.specs, 1):
        item = items[spec.object_id]
        row = rows.get(spec.object_id)
        try:
            external = _migration_status(item, spec, receipts, record["scope"], result, full)
        except _ERRORS:
            external = "unknown"
        try:
            managed, receipt = _managed_status(plan, spec, item, row, captures, result, full)
        except _ERRORS:
            managed, receipt = "unknown", None
        _add(result, "managed", managed, spec.size_bytes)
        _add(result, "migration", external, spec.size_bytes)
        try:
            ledger = _ledger_status(row, spec, receipt)
        except _ERRORS:
            ledger = "unknown"
        result["ledger_" + ledger] += 1
        if (managed, ledger) in {("removed", "available"), ("present", "offloaded")}:
            result["ledger_mismatch"] += 1
        if {managed, external} == {"removed", "present"}:
            result["one_copy_remaining"] += 1
        elif external == managed and managed != "unknown":
            result["both_" + managed] += 1
        if progress:
            progress("migration-pair-inspection", "checking local copies, receipts and ledger",
                     index, len(plan.specs))
    return result


def _actions(summary, *, inspected=False):
    actions = [
        "Do not replay the prior approval. Keep the signed selection, exact offload control, "
        "receipts and all remaining copies. A missing file alone does not prove removal.",
    ]
    if not inspected:
        actions.append(_CHECK)
    if (summary["ledger_unknown"] or summary["ledger_mismatch"] or summary["one_copy_remaining"]
            or any(summary[kind]["unknown_count"] for kind in _KINDS)):
        actions.append("Stop cleanup. Ask the developer to reconcile any unconfirmed copy, missing receipt "
                       "or unprojected ledger entry. Do not repair the ledger or remove the remaining copy manually.")
    elif summary["both_present"]:
        actions.append("Keep held copies. After resolving any Git changes, run --verify-migration "
                       "--dry-run again, then --apply-migration <new selection> --include-managed --dry-run. "
                       "Review only the remaining pairs and request fresh, separate approval.")
    else:
        actions.append("Do not offload these pairs again. Check the complete operation result and use "
                       "object-storage-restore --dry-run for the managed copy if needed.")
    return actions


def _fields(summary, *, inspected=False):
    return {"paired_copy_outcome": summary, "next_safe_actions": _actions(summary, inspected=inspected)}


def after_failure(plan, record, git_failure):
    # Never turn a failure while collecting diagnostics into lost writer evidence.
    try:
        summary = _observe(plan, record, plan.specs[0].pair["selection"], full=False)
    except Exception:
        summary = _unknown(plan)
    fields = _fields(summary)
    if git_failure:
        from .migration_batch_change_guard import public_git_diagnostic
        fields.update(public_git_diagnostic(git_failure))
    fields["inspected_manifest_sha256"] = plan.manifest.manifest_sha256
    return fields


def attach_failure(result, error):
    if isinstance(result, dict) and getattr(error, "paired_observation", None):
        result.update(error.paired_observation)
    return result


def inspect(root, args, record, *, progress):
    from . import migration_offload as migration
    try:
        if services.objet_capture_path_chain_blockers(root, offload._control_relative(args.inspect_pair_outcome)):
            raise ValueError
        plan = offload.load_object_storage_offload_plan(root, manifest_sha256=args.inspect_pair_outcome)
        summary = _observe(plan, record, args.apply_migration, full=True, progress=progress)
    except _ERRORS:
        # Never substitute the freshly eligible subset for the exact old scope.
        raise migration.MigrationOffloadError("migration_pair_scope_unverified") from None
    return {"ok": True, "state": "paired_copy_inspected", "dry_run": True,
            "plan_sha256": None, "inspected_manifest_sha256": args.inspect_pair_outcome,
            "writes_performed": False, "provider_api_called": False, "private_values_echoed": False,
            **_fields(summary, inspected=True)}


def print_summary(result, *, stream=None):
    if summary := result.get("paired_copy_outcome"):
        for kind in _KINDS:
            counts = summary[kind]
            print(kind + " " + ", ".join(
                f"{state} {counts[state + '_count']} ({counts[state + '_bytes']} planned bytes)"
                for state in _STATUSES), file=stream)
        print(f"Pairs with one confirmed copy left {summary['one_copy_remaining']}, "
              f"ledger mismatches {summary['ledger_mismatch']}, unknown ledger rows {summary['ledger_unknown']}", file=stream)
        for key in ("git_check_phase", "git_change_kind", "git_event_action"):
            if result.get(key):
                print(key, result[key], file=stream)


def domain_projection(payload):
    """Rebuild the operation-control view without paths, objects or free text."""
    raw = payload.get("paired_copy_outcome")
    if (raw is None and payload.get("ok") is False and payload.get("cause_stage") == "domain_writer"
            and payload.get("cause_code") == "migration_git_review_evidence_changed"):
        # Older results did not distinguish paired from single-copy failures.
        # Do not invent a zero count or infer which copies were authorized.
        return {"command": "object-storage-offload", "ok": False, "live_observation": False,
                "cause_code": "migration_git_review_evidence_changed", "paired_scope_confirmed": False}
    if type(raw) is not dict or raw.get("schema") != _SCHEMA:
        return None
    safe = {"schema": _SCHEMA, "deletion_authorized": False, "prior_approval_reusable": False,
            "present_bytes_rehashed": raw.get("present_bytes_rehashed") is True}
    for key in _TOTALS:
        value = raw.get(key)
        if type(value) is not int or not 0 <= value <= 10_000_000:
            return None
        safe[key] = value
    for kind in _KINDS:
        fields = raw.get(kind)
        if type(fields) is not dict:
            return None
        safe[kind] = {}
        for key in _COUNTS:
            value = fields.get(key)
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                return None
            safe[kind][key] = value
        if sum(safe[kind][state + "_count"] for state in _STATUSES) != safe["pair_count"]:
            return None
    git = {key: payload[key] for key in ("git_check_phase", "git_change_kind", "git_event_action")
           if key in payload}
    if git:
        from .migration_batch_change_guard import public_git_diagnostic
        git = public_git_diagnostic(git)
    return {"command": "object-storage-offload", "paired_copy_outcome": safe, **git,
            "ok": payload.get("ok") is True, "live_observation": False}


def unconfirmed_scope_actions():
    return ["If this was a paired offload, preserve both copies, the signed selection, controls and receipts. "
            "Do not reuse the prior approval or infer zero changes from missing results. " + _CHECK,
            "If the exact prior scope cannot be verified, stop and ask the developer to reconcile it."]


def recovery_actions(domain):
    if type(domain) is not dict or domain.get("command") != "object-storage-offload":
        return None
    if summary := domain.get("paired_copy_outcome"):
        return ["The command ended. Its recorded copy counts are historical."] + _actions(summary)
    if domain.get("cause_code") == "migration_git_review_evidence_changed":
        return unconfirmed_scope_actions()
    return None
