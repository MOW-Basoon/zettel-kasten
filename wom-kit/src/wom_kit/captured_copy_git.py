"""Git evidence for historical copies in a separately approved capture pair.

An empty project marker is not an approval. The same project, worktrees, pin,
aliases and untracked physical file must still pass the migration batch review.
The original provenance hold remains in the standalone migration inventory.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import local

from . import activity_cleanup as activity
from . import migration_batch_git_review as batch_git
from . import migration_project_evidence as git
from .legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError

_UNAVAILABLE = "migration_git_inventory_unavailable"
_CHANGED = "migration_git_review_evidence_changed"
_ERRORS = (OSError, ValueError, RuntimeError)


def _copy_id(item):
    # Remote observations and the current hold can vary between review and apply.
    return activity.digest([item[key] for key in ("path", "object_id", "state", "size", "remote_key")])


def classify(root, source, inventory, related=()):
    """Record the narrow Git exception without promoting any standalone copy."""
    inventory.pop("pair_git_evidence", None)
    inventory.pop("pair_git_review", None)
    inventory.pop("pair_git_denied", None)
    if not inventory.get("git_protection"):
        return
    candidates = [item for item in inventory["held"]
                  if item["reason"] == "protected_provenance" and item.get("formal_capture")
                  and item.get("remote_check_only")]
    if not candidates:
        return
    eligible, denied = [], {}
    reasons = Counter()
    try:
        repos = tuple(sorted(set(map(Path, related))))
        git._require(len(repos) <= 64 and all(path.is_absolute() for path in repos))
        group, binding, report = batch_git.observe(root.resolve(), source, repos)
    except _ERRORS as error:
        report = getattr(error, "report", None) or git.scope_report()
        if not report["gaps"]:
            report["gaps"] = [{"path": ".", "reason": "empty_project_marker_or_scope_unavailable"}]
        reasons[git.UNAVAILABLE] = len(candidates)
    else:
        for item in candidates:
            try:
                reason = group.reason(item)
            except _ERRORS:
                reason = git.UNAVAILABLE
            if reason:
                reasons[reason] += 1
                denied[_copy_id(item)] = reason
            else:
                eligible.append(_copy_id(item))
        if denied and not eligible:
            inventory["pair_git_denied"] = denied
        if eligible:
            inventory["pair_git_evidence"] = {
                **binding, "source": str(source), "eligible_copies": sorted(eligible), "held_copies": denied,
            }
    inventory["pair_git_review"] = {
        "candidate_count": len(candidates), "eligible_count": len(eligible),
        "held_count": sum(reasons.values()), "held_reasons": dict(reasons), "scope": report,
    }


def _checked_group(root, source, signed):
    binding = signed.copy()
    git._require(binding.pop("source") == str(source))
    binding.pop("eligible_copies")
    binding.pop("held_copies")
    return batch_git.checked_group(root.resolve(), source, binding)


class _WriterScope:
    """The initial graph locates watch roots. Only an armed, fresh scan can authorize removal."""

    def __init__(self, root, source, signed):
        self.root = root.resolve()
        self.signed = signed
        self.startup = _checked_group(self.root, source, signed)
        self.active = local()


def writer_scope(root, source, signed):
    if signed is None:
        return None
    try:
        return _WriterScope(root, source, signed)
    except _ERRORS:
        raise LegacyCleanupBoundDeleteError(_CHANGED) from None


def reconsider(root, source, signed, checked):
    """Reconsider only Git inventory failures after all ordinary local checks."""
    if signed is None:
        return
    writer = signed if isinstance(signed, _WriterScope) else None
    if writer:
        signed = writer.signed
    # Losing the empty marker can make an ordinary Git check pass. That is
    # still a change of scope and cannot reuse the previous approval.
    retained = [{**item, "reason": _CHANGED} for item in checked["matches"]]
    checked["matches"] = []
    pending = []
    eligible = set(signed["eligible_copies"])
    for item in checked["held"]:
        if item["reason"] != _UNAVAILABLE:
            retained.append(item)
        elif (copy_id := _copy_id(item)) not in eligible:
            retained.append({**item, "reason": signed["held_copies"].get(copy_id, _CHANGED)})
        else:
            pending.append(item)
    checked["held"] = retained
    if not pending:
        return
    try:
        guard = getattr(writer.active, "guard", None) if writer else None
        if guard is None:
            group = _checked_group(root, source, signed)
        else:
            git._require(root.resolve() == writer.root and source == guard.group.source)
            guard.check()
            group = guard.group
    except _ERRORS:
        retained.extend({**item, "reason": _CHANGED} for item in pending)
        return
    checked["held"].extend(pending)
    batch_git.reconsider(group, checked)


def _checked_item(root, source, item, signed):
    git._require(_copy_id(item) in signed["eligible_copies"])
    group = _checked_group(root, source, signed)
    git._require(group.reason(item) is None)
    return group


def revalidate(root, source, item, signed):
    """Recheck the signed project and the particular historical file."""
    if signed is None:
        from .migration_offload import _revalidate_git_for_deletion
        _revalidate_git_for_deletion(source, Path(item["path"]), root=root)
        return
    try:
        _checked_item(root, source, item, signed.signed if isinstance(signed, _WriterScope) else signed)
    except _ERRORS:
        raise LegacyCleanupBoundDeleteError(_CHANGED) from None


@contextmanager
def deletion_guard(root, source, item, signed):
    """Watch just the handle-bound removal, outside project receipt writes."""
    from .migration_batch_change_guard import BatchGuard
    from .migration_offload import _revalidate_git_for_deletion
    if signed is None:
        yield lambda: revalidate(root, source, item, None)
        return
    writer = signed if isinstance(signed, _WriterScope) else writer_scope(root, source, signed)
    with ExitStack() as stack:
        try:
            git._require(root.resolve() == writer.root and source == writer.startup.source)
            git._require(not hasattr(writer.active, "guard"))
            guard = stack.enter_context(BatchGuard(writer.startup))
            # Discover again after arming, even for two consecutive files in the same folder.
            guard.seal(_checked_item(root, source, item, writer.signed))
        except _ERRORS:
            raise LegacyCleanupBoundDeleteError(_CHANGED) from None
        path = Path(item["path"])
        writer.active.guard = guard
        try:
            yield lambda: _revalidate_git_for_deletion(source, path, root=root, batch_guard=guard)
        finally:
            del writer.active.guard
