"""Read-only migration dependencies of an offload with a reconciled output.

A completed command proves neither location readiness nor permission to remove a
copy. Resolve its *physical* paths from the original sealed documents. Never
infer membership from matching content, or use a report as a deletion plan.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import migration_location_preparation as preparation
from . import migration_adoption_batch as adoption

_VERIFIED = "wom-kit/migration-offload-verified/v1"


def _require(condition):
    if not condition:
        raise ValueError("staged_migration_evidence_invalid")


def _path(value):
    _require(isinstance(value, str) and "\0" not in value)
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts)
    return path


def _number(value):
    _require(type(value) is int and value >= 0)
    return value


def _selection(root, load, digest, kind, protected):
    _require(isinstance(digest, str) and services.SHA256_REF_RE.fullmatch(digest))
    document = load(digest, kind)
    _require(document["schema"] == _VERIFIED and activity.digest(document) == digest)
    scope, inventory = document["scope"], document["inventory"]
    _require(scope["archive_id"] == services.read_archive_id(root))
    folder = _path(scope["folder"])
    _require(folder == _path(inventory["folder"]) and not root.is_relative_to(folder))
    for key in ("single_copy_key_map", "batch_key_map"):
        if key in scope:
            protected.add(_path(scope[key]))
    for group in ("matches", "held"):
        _require(isinstance(inventory[group], list))
        for item in inventory[group]:
            path = _path(item["path"])
            _require(path != folder and path.is_relative_to(folder))
            protected.add(path)
    return document


def _review(root, result, load, protected):
    document = _selection(root, load, result["selection_sha256"], "selection", protected)
    inventory, folder = document["inventory"], result["migration_folder"]
    for name, label in (("matches", "verified"), ("held", "held")):
        items = inventory[name]
        _require(_number(folder[label + "_count"]) == len(items))
        _require(_number(folder[label + "_bytes"]) == sum(_number(row["size"]) for row in items))
    _require(folder["held_reasons"] == dict(Counter(row["reason"] for row in inventory["held"])))
    for name in ("remote_outcomes", "remote_verified_count", "remote_verified_bytes"):
        _require(folder[name] == inventory[name])


def _locations(root, result, load, protected):
    parent = result["parent_selection_sha256"]
    record = _selection(root, load, parent, "batch-selection", protected)
    child = _selection(root, load, result["ready_selection_sha256"], "batch-selection", protected)
    ready = preparation._ready_paths(parent, record, child)
    report_sha = result["location_report_sha256"]
    report = load(report_sha, "location-report")
    _require(activity.digest(report) == report_sha)
    # Rebuild the exact signed report, excluding only the CLI transport envelope.
    omitted = {"operation_ref", "operation", "cli_execution", "cli_output_artifact", "location_report_sha256"}
    _require(activity.digest({k: v for k, v in result.items() if k not in omitted}) == report_sha)
    _require(report["dry_run"] is False and report["local_effects_state"] == "none"
             and _number(report["deleted_count"]) == _number(report["local_bytes_freed"]) == 0)
    original, current = record["inventory"], child["inventory"]
    _require(current["held"][:len(original["held"])] == original["held"])
    held = current["held"][len(original["held"]):]
    outstanding = {i["path"]: i for i in original["matches"] if i["path"] not in ready}
    completed = _number(report.get("previous_cleanup", {}).get("absent_after_recorded_cleanup", 0))
    _require(len(original["matches"]) == len(outstanding) + len(ready)
             and len(ready) == _number(report["ready_copy_count"])
             and sum(_number(i["size"]) for i in current["matches"]) == _number(report["ready_bytes"])
             and len(held) + completed == len(outstanding)
             and len(held) == _number(report["held_copy_count"])
             and bool(held) == (report["state"] == "migration_locations_partially_ready"))
    _require(len({item["path"] for item in held}) == len(held))
    _require(dict(Counter(i["reason"] for i in held)) == report["held_reasons"])
    # Older reports named a remote failure once per object. Several distinct
    # local copies can share that identifier. New reports use one ref per path.
    references = set()
    failures = {i["item_ref"] for i in report["failed_items"]}
    for item in held:
        path = item["path"]
        _require(path in outstanding and outstanding[path]["object_id"] == item["object_id"])
        keys = {preparation._ref(parent, path), adoption.item_reference(parent, item["object_id"])}
        _require(keys & failures)
        references.update(keys)
    _require(failures <= references)


def journal_paths(root: Path, payload: dict, load) -> set[Path]:
    """Protect unfinished selections even when the journal has its last line."""
    state, schema = payload.get("state"), payload.get("schema")
    protected = set()
    # An approved cleanup with no eligible targets returns the original
    # preview. Its held copies belong to that selection, not a batch parent.
    if ((schema == preparation.CLEANUP_SCHEMA and state == "verified_selection")
            or (state == "remote_review_complete" and payload.get("selection_sha256") is not None)):
        _selection(root, load, payload["selection_sha256"], "selection", protected)
    elif state in ("migration_locations_partially_ready", "migration_locations_held",
                   "migration_locations_ready") or (
            schema == preparation.CLEANUP_SCHEMA and (payload.get("held_reasons")
                or payload.get("cleanup_summary", {}).get("remaining_copy_count"))):
        # Keep even paths outside the ready subset. The original signed
        # selection is sufficient for this conservative superset.
        _selection(root, load, payload["parent_selection_sha256"], "batch-selection", protected)
    return protected


def protected_paths(root: Path, payload: dict, load) -> set[Path]:
    """Return original, held, ready and control paths, or fail closed."""
    try:
        _require(payload["ok"] is True and payload["deletion_performed"] is False)
        protected = set()
        if (payload["schema"], payload["state"]) == (_VERIFIED, "remote_review_complete"):
            _review(root, payload, load, protected)
        elif payload["schema"] == preparation.SCHEMA and payload["state"] in (
            "migration_locations_ready", "migration_locations_partially_ready",
        ):
            _locations(root, payload, load, protected)
        else:
            raise ValueError("staged_operation_effects_unverified")
        return protected
    except (KeyError, TypeError, AttributeError, IndexError):
        raise ValueError("staged_migration_evidence_invalid") from None
