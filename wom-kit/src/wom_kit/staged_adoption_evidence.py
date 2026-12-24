"""Bound a legacy adoption failure without retrying or settling its approval.

The old offload result has no parent or claim identifier. The failed writer
registered remote locations before the separate local deletion approval. We
can protect the entire signed adoption scope; we cannot infer zero effects,
successful adoption, or a unique historical parent from this result.
"""

from datetime import timedelta

from . import activity_cleanup as activity
from . import archive_services as services
from . import exact_approval_claims as claims
from . import exact_human_approval as approvals
from . import object_storage_adoption as adoption
from . import object_storage_preservation as preservation
from . import operation_control as operations
from .exact_operation_manifest import _read_plain_file
from .exact_human_approval_windows import ExactHumanApprovalOperation
from .operation_cancellation import ACTIVE_CLAIM, OperationCancelled, checkpoint
from .staged_operation_evidence import _identity

_OPERATION = ExactHumanApprovalOperation.object_storage_formal_adoption


class _Hold(ValueError):
    pass


def _require(condition, code):
    if not condition:
        raise _Hold("staged_adoption_" + code)


def _check_result(record, payload):
    _require(
        record["operation_kind"] == "object_storage_offload"
        and record["event"] == "completed" and record["terminal"] is True
        and record["result_available"] is True and record["result_ok"] is False
        and record["exit_code"] == 1 and record["recovery_required"] is False
        and payload["schema"] == "wom-kit/cli-error/v0.1"
        and payload["command"] == "object-storage-offload"
        and payload["lifecycle_action"] == "object_storage_bytes_offload"
        and payload["status_class"] == payload["state"] == "blocked"
        and payload["error_class"] == "policy" and payload["ok"] is False
        and type(payload["exit_code"]) is int and payload["exit_code"] == 1
        and payload["reason_codes"] == ["exact_human_approval_state_unknown"]
        and payload["cause_stage"] == "domain_writer"
        and payload["cause_code"] == "object_storage_adoption_remote_unavailable"
        and payload["effects_state"] == "unknown" and payload["files_written"] == []
        and payload["blockers"] == [] and payload["private_values_echoed"] is False
        and set(payload) == {"schema", "ok", "state", "status_class", "command", "lifecycle_action",
                             "error_class", "reason_codes", "blockers", "exit_code", "effects_state",
                             "files_written", "private_values_echoed", "cause_code", "cause_stage",
                             "operation_ref", "operation", "cli_execution", "cli_output_artifact"},
        "result_invalid",
    )


def _watch(review, path, before):
    _require(_identity(path) == before == review.watched.setdefault(path, before), "evidence_changed")


def _window(review, record):
    journal, = operations._journal_candidates(review.root, operations._operation_hex(record["operation_ref"]))
    before = _identity(journal)
    entries = operations._read_journal(journal, review.root)
    _require(entries[-1] == record, "journal_invalid")
    _watch(review, journal, before)
    # Journal timestamps have whole-second precision; claim timestamps do not.
    return (operations._parse_timestamp(entries[0]["observed_at"]),
            operations._parse_timestamp(record["observed_at"]) + timedelta(seconds=1))


def _candidate(root, start, stop):
    listing = claims.list_exact_human_approval_claims(
        root, status="started", operation=_OPERATION.value, max_claims=claims.MAX_LISTED_CLAIMS,
    )
    _require(listing["complete"] and listing["ok"], "claim_unverified")
    candidates = [item for item in listing["claims"]
                  if start <= approvals._parse_timestamp(item["started_at"]) < stop]
    _require(candidates, "claim_missing")
    _require(len(candidates) == 1, "claim_ambiguous")
    return candidates[0]


def _signed_scope(root, path, start, stop):
    """Verify just one claim in the bound store, returning no private fields."""
    def read(key, boundary):
        bound_root, parent = boundary
        verified_key = approvals._validated_key(key)
        try:
            claim = approvals._read_claim(
                path, archive_id=services.read_archive_id(root), key=verified_key,
                bound_archive_root=bound_root, claim_parent_binding=parent,
            )
        finally:
            verified_key[:] = bytes(len(verified_key))
        context = claim["context"]
        if not (claim["approval_id"] == path.stem and claim["status"] == "started"
                and context["operation"] == _OPERATION.value
                and start <= approvals._parse_timestamp(claim["started_at"]) < stop):
            return None
        return ({
            "schema_version": approvals.REFERENCE_SCHEMA_VERSION,
            "approval_id": claim["approval_id"],
            "context_sha256": claim["context_sha256"],
            "approval_authority_sha256": claim["approval_authority_sha256"],
            "one_use": True,
        }, context["plan_sha256"], context["target_binding_sha256"])

    return claims._with_key_and_boundary(root, read, key_provider=None, claims_boundary=None)


def _scope(review, start, stop, expected):
    active = ACTIVE_CLAIM.get()
    if expected is None:
        _require(active is None, "claim_unverified")
        item = _candidate(review.root, start, stop)
    else:
        item = expected["approval_reference"]
        _require(approvals._exact_public_reference_is_valid(item), "claim_unverified")
    path = review.root / approvals.CLAIMS_RELATIVE_ROOT / (item["approval_id"] + ".json")
    before = _identity(path)
    if active is None:
        reference, manifest, target = _signed_scope(review.root, path, start, stop)
        _require(reference["context_sha256"] == item["context_sha256"], "claim_unverified")
    else:
        # The active writer already holds the key. Do not enter the provider
        # again, enumerate unrelated claims or change the old claim's state.
        reference = item
        manifest, target = expected["manifest_sha256"], expected["target_set_sha256"]
        status = active.approval_integrity_reference_status(
            reference, expected_operation=_OPERATION, expected_plan_sha256=manifest,
            expected_target_binding_sha256=target,
        )
        _require(status == "started", "claim_unverified")
    _watch(review, path, before)
    return reference, manifest, target, before


def _spec(item, group, scope, inventory):
    """Rebuild a receipt and its source from the current, unique ledger row."""
    oid, key, size = item["object_id"], item["remote_key"], item["size_bytes"]
    _require(len(group) == 1 and group[0]["size_bytes"] == size and type(size) is int
             and services.safe_object_storage_remote_key(key)
             and item["classification"] == "pending_formal_adoption", "manifest_unverified")
    source = adoption._source_token(
        object_id=oid, rows=group, remote_key=key, key_map_sha256=scope["batch_key_map_sha256"],
    )
    relative = adoption._receipt_relative(oid, inventory)
    token = adoption._receipt_token(
        object_id=oid, size_bytes=size, provider_kind=scope["provider"], store_ref=scope["store"],
        remote_key=key, classification=item["classification"], source_inventory_sha256=inventory,
    )
    identity = adoption._target_identity(
        archive_id=scope["archive_id"], object_id=oid, receipt_relative=relative, source_token=source,
    )
    _require(item["receipt_relative"] == relative and item["source_token_sha256"] == adoption._sha_bytes(source)
             and item["receipt_token_sha256"] == adoption._sha_bytes(token)
             and item["target_identity_sha256"] == identity, "manifest_unverified")
    return adoption.FormalAdoptionSpec(oid, size, key, item["classification"], relative, token, source, identity)


def _objects(root, document, parent_sha, parent, manifest, target):
    # The resume loader requires digest-shaped keys. Historical migration
    # approvals may instead bind literal legacy keys through the signed map.
    # Verify the exact approved effects here without creating a resumable plan.
    scope = parent["scope"]
    _require(activity.digest(parent) == parent_sha
             and parent["schema"] == "wom-kit/migration-offload-verified/v1"
             and scope["archive_id"] == services.read_archive_id(root) == document["archive_id"]
             and scope["provider"] == document["provider_kind"] and scope["store"] == document["store_ref"]
             and scope["batch_key_map_sha256"] == document["key_map_sha256"], "scope_mismatch")
    adoption._require_setup_evidence(root, provider_kind=scope["provider"], store_ref=scope["store"])
    evidence = document["manifest"]["operation_evidence"]
    inventory = document["source_inventory_sha256"]
    _require(evidence["schema"] == "wom-kit/r2-formal-adoption-evidence/v1"
             and evidence["digests"]["key_map_sha256"] == scope["batch_key_map_sha256"]
             and evidence["digests"]["source_inventory_sha256"] == inventory
             and services.SHA256_REF_RE.fullmatch(inventory), "manifest_unverified")
    # Earlier batch runs could register just the still-pending subset. Every
    # entry must be inside BOTH the signed inventory and its pending map.
    selected = {(item["object_id"], item["remote_key"], item["size"])
                for item in parent["inventory"]["matches"]}
    _, groups = preservation._read_manifest_groups(root, progress=None)
    affected, keys, specs = set(), set(), []
    for index, item in enumerate(document["specs"]):
        if index % 100 == 0:
            checkpoint()
        oid, key = item["object_id"], item["remote_key"]
        _require(oid not in affected and key not in keys and parent["adoption_required"].get(oid) == key
                 and (oid, key, item["size_bytes"]) in selected, "scope_mismatch")
        affected.add(oid)
        keys.add(key)
        specs.append(_spec(item, groups[oid], scope, inventory))
    rebuilt = adoption._manifest_for_specs(scope["archive_id"], specs, operation_evidence=evidence)
    _require(rebuilt and rebuilt.document() == document["manifest"]
             and rebuilt.manifest_sha256 == manifest and rebuilt.target_set_sha256 == target,
             "manifest_unverified")
    return affected


def _verified_scope(review, manifest, target, parent_sha, parent):
    relative = adoption._control_relative(manifest)
    ledger_name = "objects/manifests/files.jsonl"
    _require(not any(services.objet_capture_path_chain_blockers(review.root, name)
                     for name in (relative, ledger_name)), "manifest_unverified")
    path = review.root / relative
    _require(path.exists(), "manifest_missing")
    before = _identity(path)
    raw = _read_plain_file(path, max_bytes=64 * 1024 * 1024, heartbeat=checkpoint)
    document = preservation._strict_json(raw)
    checksum = document.pop("control_sha256")
    _require(document["schema_version"] == adoption.CONTROL_SCHEMA and document["private_control_document"] is True
             and checksum == adoption._sha(document), "manifest_unverified")
    ledger = review.root / ledger_name
    ledger_identity = _identity(ledger)
    objects = _objects(review.root, document, parent_sha, parent, manifest, target)
    _watch(review, path, before)
    _watch(review, ledger, ledger_identity)
    return objects, before


def resolve(review, record, payload, parent_sha, parent, *, expected=None):
    """Return private evidence only. The caller verifies the signed parent and its copy receipts."""
    code = "result_invalid"
    try:
        _check_result(record, payload)
        code = "journal_invalid"
        start, stop = _window(review, record)
        code = "claim_unverified"
        reference, manifest, target, claim_identity = _scope(review, start, stop, expected)
        code = "manifest_unverified"
        objects, control_identity = _verified_scope(review, manifest, target, parent_sha, parent)
        proof = {
            "decision": "formal_adoption_scope_protected",
            "approval_reference": reference,
            "manifest_sha256": manifest,
            "target_set_sha256": target,
            "evidence_sha256": activity.digest([record["record_sha256"], parent_sha,
                                                claim_identity, control_identity]),
        }
        _require(expected is None or proof == expected, "evidence_changed")
        review.protected_objects.update(objects)
        return proof
    except OperationCancelled:
        raise
    except _Hold as exc:
        raise ValueError(str(exc)) from None
    except Exception:
        raise ValueError("staged_adoption_" + code) from None
