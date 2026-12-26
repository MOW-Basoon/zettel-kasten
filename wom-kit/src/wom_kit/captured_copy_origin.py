"""Private, per-copy Windows origin evidence for *held* formal captures.

A matching remote object proves only its body. No stream content, stream digest,
original path or control reference goes into the public result. A successful
round trip never changes the existing body-only deletion policy.
"""
from __future__ import annotations

import base64
from collections import Counter
import os
from pathlib import Path
import tempfile

from . import activity_cleanup as activity
from . import activity_cleanup_streams as streams
from . import archive_services as services
from . import captured_copy_selection as paired
from . import cleanup_stream_guard as guard
from . import migration_review_control as control
from .operation_cancellation import checkpoint, OperationCancelled


_SCHEMA = "wom-kit/captured-copy-origin/v1"
_CONTROL = "paired-origin"
_KINDS = ("migration", "staged", "managed")
_ZONE = "zone_identifier"
_MARKED = frozenset({_ZONE, guard.MIXED})


def _require(condition):
    if not condition:
        raise ValueError("migration_origin_evidence_unavailable")


def _state(path, item, kind):
    state = activity.file_state(path)
    _require(state["size"] == item["size"] and "sha256:" + state["sha256"] == item["object_id"])
    if kind == "migration":
        _require(state == item["state"])
    return state


def _save(root, outside, selection, item, proof, kind, path):
    """Seal the exact stream together with its own source, role and body."""
    state = _state(path, item, kind)
    rows, payload = streams.zone_bundle(path, state)
    document = {
        "schema": _SCHEMA, "selection": selection, "object_id": item["object_id"],
        "capture_proof": proof, "kind": kind, "path": str(path), "state": state,
        "streams": rows, "bundle": base64.b64encode(payload).decode("ascii"),
    }
    ref = activity.digest(document)
    control.save(root, ref, _CONTROL, document, outside=outside)
    return ref, rows, state


def restore_new(root, *, selection, reference, kind, original_path, body, destination):
    """Restore a sealed origin to a fresh file for the specified original copy.

    Callers supply a separately verified body. They must own the destination.
    Paired review calls this only inside its disposable private workspace.
    """
    destination = Path(destination)
    _require(os.name == "nt" and kind in _KINDS and destination.is_absolute()
             and ".." not in destination.parts and ":" not in destination.name
             and destination != Path(original_path)
             and not destination.resolve().is_relative_to(root.resolve()))
    doc = control.read(root, reference, _CONTROL)
    _require(doc["schema"] == _SCHEMA and activity.digest(doc) == reference
             and doc["selection"] == selection and doc["kind"] == kind
             and doc["path"] == str(original_path)
             and doc["object_id"] == "sha256:" + doc["state"]["sha256"])
    payload = base64.b64decode(doc["bundle"], validate=True)
    return streams.restore_zone_new(body, payload, destination, doc["state"], doc["streams"])


def _presence(path, state):
    if state == "absent":
        return "absent"
    if path is None or state == "unknown":
        return "unverified"
    return {None: "body_only", guard.ZONE: _ZONE, guard.NAMED: "other_streams",
            guard.MIXED: guard.MIXED}.get(guard.stream_hold_reason(path, distinguish_mixed=True), "unverified")


class OriginReview:
    """Describe overlaps in addition to the original mutually exclusive holds."""

    def __init__(self, requested):
        self.requested = requested
        self.groups = []

    def observe(self, detail, item, row, managed, staged):
        if os.name != "nt" or not detail["hold"] or not item.get("formal_capture"):
            return
        paths = {"managed": managed, "staged": staged, "migration": Path(item["path"])}
        copies = ({k: _presence(paths[k], detail[k]) for k in _KINDS}
                  if item.get("state") else dict.fromkeys(_KINDS, "unverified"))
        marked = not _MARKED.isdisjoint(copies.values()) or detail["hold"] == guard.ZONE
        if not marked and "unverified" not in copies.values():
            return
        reasons = [detail["hold"]]
        if marked:
            reasons.append(guard.ZONE)
        if guard.MIXED in copies.values():
            reasons.append(guard.NAMED)
        if "unverified" in copies.values():
            reasons.append(guard.UNKNOWN)
        if copies["staged"] not in ("absent", "unverified"):
            reasons.append("staged_copy_requires_separate_review")
        detail["hold_reasons"] = list(dict.fromkeys(reasons))
        detail["windows_origin"] = {
            "copies": copies, "origin_identified": marked, "status": "retained", "relationship": "not_compared",
            "origin_refs": {}, "deletion_authorized": False,
        }
        self.groups.append((detail, item, row, paths))

    def preserve(self, root, selection, scope, proof_for, progress):
        if not self.requested:
            return
        for number, (detail, item, row, paths) in enumerate(self.groups, 1):
            checkpoint()
            if progress:
                progress("migration-origin-review", "checking held Windows origins", number - 1, len(self.groups))
            entry = detail["windows_origin"]
            try:
                _require(detail["remote"] == "verified_match" and entry["copies"]["managed"] not in
                         ("absent", "unverified") and _ZONE in entry["copies"].values())
                _require(not {"unverified", "other_streams", guard.MIXED}.intersection(entry["copies"].values()))
                external = paths["migration"]
                _require(external.is_absolute() and external.is_relative_to(Path(scope["folder"]))
                         and ".." not in external.parts and ".git" not in {p.casefold() for p in external.parts})
                proof = proof_for(item, row)
                _require(proof)
                outside = paired._outside(scope["folder"])
                base, path = control._location(root, selection, _CONTROL)
                _require(not path.is_relative_to(outside) and not path.is_relative_to(root)
                         and not base.is_relative_to(outside) and not base.is_relative_to(root))
                observed = {}
                for kind, value in entry["copies"].items():
                    if value != _ZONE:
                        continue
                    checkpoint()
                    ref, rows, state = _save(root, outside, selection, item, proof, kind, paths[kind])
                    entry["origin_refs"][kind] = ref
                    # Reopen the authenticated encrypted sidecar independently.
                    # Only the managed body supplies the trial restoration bytes.
                    with tempfile.TemporaryDirectory(dir=base, prefix=".wom-origin-") as trial:
                        result = restore_new(root, selection=selection, reference=ref,
                            kind=kind, original_path=paths[kind], body=paths["managed"],
                            destination=Path(trial) / "trial.bin")
                        _require(result["body_verified"] and result["alternate_streams_verified"] == 1)
                    observed[kind] = rows[0], state
                # Observations are evidence of this run only. Detect edits during
                # a sibling's trial before comparing the separate origin records.
                for kind, value in entry["copies"].items():
                    if value == "absent":
                        _require(paths[kind] is not None)
                        try:
                            paths[kind].lstat()
                        except FileNotFoundError:
                            continue
                        raise ValueError("migration_origin_evidence_changed")
                    elif value == "body_only":
                        _require(guard.stream_hold_reason(paths[kind]) is None)
                    else:
                        info, state = observed[kind]
                        _require(_state(paths[kind], item, kind) == state)
                        with streams.hold(paths[kind], state, expected=[info], zone_only=True) as (_, _, verify):
                            verify()
                _require(proof_for(item, row) == proof)
                entry["relationship"] = ("one_marked_copy" if len(observed) == 1 else
                    "matching" if len({r["sha256"] for r, _ in observed.values()}) == 1 else "different")
                entry["status"] = "sealed_and_restore_tested"
            except OperationCancelled:
                raise
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, services.ArchiveServiceError):
                entry.update(status="preservation_unconfirmed", relationship="unverified")
        if self.groups and progress:
            progress("migration-origin-review", "finished Windows origin checks", len(self.groups), len(self.groups))

    def summarize(self, result):
        if not self.groups and not self.requested:
            return
        entries = [detail["windows_origin"] for detail, *_ in self.groups]
        count = len(entries)
        identified = sum(e["origin_identified"] for e in entries)
        drafts = sum(detail["hold"] == "protected_by_draft" and detail["windows_origin"]["origin_identified"]
                     for detail, *_ in self.groups)
        verified = [e for e in entries if e["status"] == "sealed_and_restore_tested"]
        result["windows_origin_review"] = {
            "preservation_requested": self.requested,
            "preservation_complete": (bool(count) and len(verified) == count) if self.requested else None,
            "origin_object_count": identified, "draft_and_origin_count": drafts,
            "origin_without_draft_count": identified - drafts,
            "unclassified_object_count": count - identified,
            "marked_copies": {k: sum(e["copies"][k] in _MARKED for e in entries) for k in _KINDS},
            "verified_copy_count": sum(len(e["origin_refs"]) for e in verified),
            "verified_object_count": len(verified),
            "incomplete_object_count": count - len(verified) if self.requested else 0,
            "comparisons": dict(Counter(e["relationship"] for e in entries)),
            "deletion_authorized": False, "remote_stream_backup": False,
        }
        if not count:
            return
        actions = result["next_safe_actions"]
        if not self.requested:
            actions.append("Use --preserve-windows-origin with this paired --dry-run and a new "
                           "--private-plan-output to seal Windows origins locally and test each restore.")
        elif len(verified) != count:
            actions.append("Some Windows origins could not be verified. Keep all affected copies and "
                           "review the private report before a fresh preservation check.")
        if drafts:
            actions.append("Copies marked both for a draft and Windows origin remain protected for both reasons.")
        actions.append("Keep every marked original. A restore test uses a temporary new file. "
                       "The local Windows account and archive key are required for the sealed evidence. "
                       "This approval cannot remove marked copies.")
