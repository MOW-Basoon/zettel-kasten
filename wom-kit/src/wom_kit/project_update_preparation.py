"""Recover the single pre-download layout left by an interrupted updater.

A shape match is for routing only. Verify the locked reservation, the original
project identity, the live installation and the fetched release before moving
anything. Never remove a partial runtime or infer approval from a reservation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import project_runtime, project_update_transaction as tx


class PreparationUnverified(Exception):
    """Only fixed, content-free reason codes cross the service boundary."""


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise PreparationUnverified(reason)


def project_identity(archive_id: str, root_label: str, config: str, head: str) -> str:
    from .archive_services import exact_human_approval_archive_identity_sha256

    return tx.sha256_document({
        "approval_archive_identity_sha256": exact_human_approval_archive_identity_sha256(archive_id),
        "preflight_git_config_sha256": "sha256:" + config,
        "root_label": root_label,
        "schema": "wom-kit/project-update-project-identity/v0.4.3",
        "source_head_sha256": tx.sha256_document({"head": head}),
    })


WINDOWS_RECOVERY_SUPPORTED = os.name == "nt"
_ARTIFACTS = project_runtime.PROJECT_RUNTIME_ARTIFACTS_NAME
_LOCK = f"{_ARTIFACTS}/{project_runtime.PROJECT_RUNTIME_RETAINED_LOCK_NAME}"
_SCAFFOLD = {"append.guard", "marker.json", tx.RESERVATION_LOCK_BACKLINK_NAME}


def _preserved(root: Path, reserved: tx.ReservedProjectUpdateTransaction) -> Path:
    return root / ".zettel-kasten" / "private" / ("paused-runtime-" + reserved.reservation.sha256[7:])


def layout(root: Path, reserved: tx.ReservedProjectUpdateTransaction,
           files: set[str], directories: set[str]) -> str | None:
    candidate = tx.RUNTIME_CANDIDATE_NAME
    saved = _preserved(root, reserved)
    try:
        saved.lstat()
    except FileNotFoundError:
        if (directories == {candidate, f"{candidate}/{_ARTIFACTS}"}
                and files == _SCAFFOLD | {f"{candidate}/{_LOCK}"}):
            return "supply_only"
    except OSError:
        raise tx.ProjectUpdateTransactionError("project_update_transaction_path_unsafe") from None
    else:
        if not directories and files == _SCAFFOLD:
            return "preserved_supply"
    return None


def inspect_layout(project_root: Path) -> str | None:
    """Identify a possible preparation only. Never grant a write from this."""
    try:
        ref = tx.active_transaction_ref_from_lock_read_only(project_root)
        reserved = tx.ReservedProjectUpdateTransaction.open(project_root, ref)
        reserved.existing_lock_bytes_read_only()
        return layout(project_root, reserved, *tx.ProjectUpdateTransaction._descendant_names(
            reserved.transaction_root))
    except (tx.ProjectUpdateTransactionError, OSError, ValueError):
        return None


def previous_release_policy(tag: str, commit: str, raw: bytes) -> dict | None:
    """An immutable prior policy is evidence for cancellation only.

    Installation must still match the running updater's own policy. Pin both
    the released commit and the policy bytes, then verify the supply digest
    and the target version using the same reader as a normal installation.
    """
    if (tag == "v0.4.85"
            and commit == "59799e68946920c2bb5e8bdba2bd88a21f91e06c"
            and hashlib.sha256(raw).hexdigest()
            == "4c365ac46dc5ef38530c7a883626ad42abc23415597741563a44dcc0936b8a20"):
        return json.loads(raw)
    if (tag == "v0.4.84"
            and commit == "b2caa71e5d017a317c4c0df1a7a5729f52bcad32"
            and hashlib.sha256(raw).hexdigest()
            == "5d247bc4d742feba4a9d4cff5ffe43fb0a95ccaa0f2406735b25d1288bd65762"):
        return json.loads(raw)
    if (tag == "v0.4.83"
            and commit == "83e003a479e861124e8298c1ba4b5570f59309cb"
            and hashlib.sha256(raw).hexdigest()
            == "d6e2836aaffe2400b05342b763abebb0a4e3a8414161be85347f70e03e1d98c7"):
        return json.loads(raw)
    if (tag == "v0.4.82"
            and commit == "e7f916473e58f875b36be1b625516e17ff16cc93"
            and hashlib.sha256(raw).hexdigest()
            == "9158ba3898f63f6b053f4d5e868c35c3f007de34e29ae5dd00a2cba8d125ced5"):
        return json.loads(raw)
    return None


def hold_reason(root: Path) -> str:
    """Explain unresolved live residue without naming private entries."""
    try:
        ref = tx.active_transaction_ref_from_lock_read_only(root)
        reserved = tx.ReservedProjectUpdateTransaction.open(root, ref)
        reserved.existing_lock_bytes_read_only()
    except (tx.ProjectUpdateTransactionError, OSError, ValueError):
        return "reservation_or_lock_unverified"
    try:
        files, dirs = tx.ProjectUpdateTransaction._descendant_names(reserved.transaction_root)
        if "intent.json" in files or "intent-seal.json" in files:
            return "transaction_intent_or_history_unverified"
        if tx.RUNTIME_CANDIDATE_NAME in dirs and layout(root, reserved, files, dirs) is None:
            return "preparation_unexpected_entries_or_destination_conflict"
    except (tx.ProjectUpdateTransactionError, OSError, ValueError):
        return "transaction_entries_unsafe_or_unreadable"
    return "transaction_history_unverified"


def _verify_installation(root: Path, mirror: Path, head: str, target: str) -> None:
    from . import archive_services as svc

    versions = svc.wom_kit_project_update_source_versions(mirror)
    current = versions.get("package")
    _require(current and set(versions.values()) == {current} and current != target,
             "source_version_unverified")
    for role, path in svc.wom_kit_project_update_pin_locations(root, mirror):
        kind = svc.wom_kit_real_path_kind(root, path)
        if role != "project_pin" and kind == "missing":
            continue
        _require(kind == "file" and svc.normalize_version_label(
            tx._read_regular(path, within=root, maximum=4096).decode("utf-8-sig").strip()
        ) == current, "installed_version_unverified")
    launcher = root / project_runtime.PROJECT_RUNTIME_LAUNCHER_RELATIVE
    _require(tx._read_regular(launcher, within=root, maximum=16384)
             == project_runtime.launcher_bytes(current), "launcher_unverified")
    live = project_runtime.inspect_runtime(root, current, expected_commit=head)
    _require(live.get("receipt_candidate_valid") is True, "active_runtime_unverified")
    _require(svc.wom_kit_real_path_kind(root, project_runtime.runtime_path(root, target))
             == "missing", "target_runtime_present_or_unsafe")


def _verify_project(root: Path, inspection: Path, archive_id: str,
                    reservation: tx.ProjectUpdateReservation) -> bytes:
    from . import archive_services as svc

    mirror = root / ".zettel-kasten" / "source"
    tag = reservation.requested_target_tag
    version = tag.removeprefix("v")
    receipt = root / svc.WOM_KIT_PROJECT_UPDATE_RECEIPTS_RELATIVE / f"{reservation.transaction_ref}.json"
    _require(svc.wom_kit_real_path_kind(root, receipt) == "missing", "update_receipt_present_or_unsafe")
    lifetime = svc._ProjectVersionUpdateGitRunnerLifetime()
    try:
        runner = lifetime.acquire_preapproval()
        _require(svc.wom_kit_project_update_git_metadata_evidence(
            root, mirror, runner=runner)["state"] == "passed", "source_metadata_unverified")
        config = svc.wom_kit_project_update_git_config_trust_digest(mirror, runner=runner)
        snapshot = svc._wom_kit_project_update_git_snapshot(mirror, runner=runner)
        _require(snapshot and svc.wom_kit_project_update_snapshot_is_clean(
            snapshot, expected_head=snapshot.get("head"), expected_branch=snapshot.get("branch")
        ), "source_snapshot_unverified")
        head = snapshot["head"]
        label = "parent_of_archive" if root != inspection else "inspection_root"
        _require(config and reservation.project_identity_sha256
                 == project_identity(archive_id, label, config, head), "reservation_project_mismatch")
        _verify_installation(root, mirror, head, version)
        evidence = svc.wom_kit_project_update_target_evidence(mirror, tag, runner=runner)
        commit = evidence.get("target_commit")
        _require(commit and commit != head and all(evidence.get(key) is True for key in (
            "tag_available_locally", "annotated_tag_verified", "all_source_versions_match_target",
            "origin_main_available_locally", "target_reachable_from_origin_main",
        )), "fetched_release_unverified")
        policy = svc.wom_kit_project_update_runtime_policy(
            mirror, commit, runner=runner, cancelled_preparation_tag=tag,
        )
        supply = svc.wom_kit_project_update_runtime_supply(mirror, commit, version, policy, runner=runner)
        _require(supply and supply.target_tag == tag, "release_supply_unverified")
        return supply.raw_bytes
    finally:
        lifetime.close_after_service_transaction()


def _inventory(root: Path, path: Path, expected: bytes) -> tuple[tuple[int, int], ...]:
    from . import cleanup_stream_guard

    tx._safe_directory(path, within=root)
    _require(tx.ProjectUpdateTransaction._descendant_names(path) == ({_LOCK}, {_ARTIFACTS}),
             "preparation_layout_unverified")
    lock = path / _LOCK
    _require(not cleanup_stream_guard.stream_hold_reason(lock), "preparation_streams_unverified")
    _require(tx._read_regular(lock, within=root) == expected, "preparation_supply_mismatch")
    entries = [p.lstat() for p in (path, path / _ARTIFACTS, lock)]
    return tuple((info.st_dev, info.st_ino) for info in entries)


def cancel(root: Path, inspection: Path, archive_id: str,
           reserved: tx.ReservedProjectUpdateTransaction) -> dict:
    """Preserve a validated candidate and use the normal durable abort protocol."""
    directory = reserved.transaction_root
    lock = reserved.existing_lock_bytes_read_only()

    def verify_binding() -> None:
        marker = tx._read_regular(directory / "marker.json", within=directory, maximum=tx.MAX_DOCUMENT_BYTES + 1)
        _require(marker == tx._document_bytes(reserved.reservation.document()), "reservation_marker_changed")
        _require(reserved.existing_lock_bytes_read_only() == lock, "reservation_lock_changed")

    with tx._exclusive_guard(directory / "append.guard", within=directory):
        expected = _verify_project(root, inspection, archive_id, reserved.reservation)
        state = layout(root, reserved, *tx.ProjectUpdateTransaction._descendant_names(directory))
        _require(state, "preparation_layout_unverified")
        saved = _preserved(root, reserved)
        source = reserved.runtime_candidate_path if state == "supply_only" else saved
        before = _inventory(root, source, expected)
        verify_binding()
        if state == "supply_only":
            tx._atomic_move_entry_no_replace(source, saved)
        _require(_inventory(root, saved, expected) == before, "preserved_preparation_changed")
        _require(layout(root, reserved, *tx.ProjectUpdateTransaction._descendant_names(directory))
                 == "preserved_supply", "preparation_layout_unverified")
        verify_binding()
        return reserved._abort_before_intent_seal_guard_held(
            expected_lock_bytes=lock,
            runtime_cleanup_terminal_evidence=None,
            candidate_cleanup_evidence_sha256=None,
        )
