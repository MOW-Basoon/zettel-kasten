"""Git evidence for historical copies in a separately approved capture pair.

An empty project marker is not an approval. The same project, worktrees, pin,
aliases and untracked physical file must still pass the migration batch review.
The original provenance hold remains in the standalone migration inventory.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import local

from . import activity_cleanup as activity
from . import migration_batch_change_guard as changes
from . import migration_batch_git_review as batch_git
from . import migration_project_evidence as git
from .legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError
from .operation_cancellation import OperationCancelled

_UNAVAILABLE = "migration_git_inventory_unavailable"
_CHANGED = "migration_git_review_evidence_changed"
_ERRORS = (OSError, ValueError, RuntimeError)


class _Review:
    """Only the running paired operation owns the progress handle and first failure."""

    def __init__(self, progress):
        self.progress = progress
        self.failure = {}


_REVIEW = ContextVar("paired_git_review", default=None)


@contextmanager
def operation(progress):
    review = _Review(progress)
    token = _REVIEW.set(review)
    try:
        yield review
    finally:
        _REVIEW.reset(token)


def _record_failure(phase, error, guard=None):
    detail, _ = changes.diagnostic(phase, error, guard)
    if isinstance(error, git.ScopeReviewError) and detail["git_change_kind"] == "scope_unavailable":
        # An unreadable index does not establish that an index changed.
        reasons = {gap["reason"] for gap in error.report["gaps"]}
        if "worktree_registration_changed" in reasons:
            detail["git_change_kind"] = "registration_changed"
        elif reasons & {"index_head_or_worktree_unreadable", "repository_or_registration_unreadable"}:
            detail["git_change_kind"] = "repository_unavailable"
        elif "installed_project_pin_unverified" in reasons:
            detail["git_change_kind"] = "project_pin_unverified"
    public = changes.public_git_diagnostic(detail)
    review = _REVIEW.get()
    if review is not None and not review.failure:
        review.failure = public
    return public


def _blocked(phase, error, guard=None):
    blocked = LegacyCleanupBoundDeleteError(_CHANGED)
    blocked.git_diagnostic = _record_failure(phase, error, guard)
    return blocked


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
    except OperationCancelled:
        raise
    except _ERRORS as error:
        raise _blocked("baseline_comparison", error) from None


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
    guard = getattr(writer.active, "guard", None) if writer else None
    try:
        if guard is None:
            group = _checked_group(root, source, signed)
        else:
            git._require(root.resolve() == writer.root and source == guard.group.source)
            guard.check()
            group = guard.group
    except OperationCancelled:
        raise
    except _ERRORS as error:
        _record_failure("change_detection" if guard else "baseline_comparison", error, guard)
        retained.extend({**item, "reason": _CHANGED} for item in pending)
        return
    checked["held"].extend(pending)
    batch_git.reconsider(group, checked)


def _checked_item(root, source, item, signed):
    git._require(_copy_id(item) in signed["eligible_copies"])
    group = _checked_group(root, source, signed)
    if reason := group.reason(item):
        raise ValueError(reason)
    return group


def revalidate(root, source, item, signed):
    """Recheck the signed project and the particular historical file."""
    if signed is None:
        from .migration_offload import _revalidate_git_for_deletion
        _revalidate_git_for_deletion(source, Path(item["path"]), root=root)
        return
    try:
        _checked_item(root, source, item, signed.signed if isinstance(signed, _WriterScope) else signed)
    except OperationCancelled:
        raise
    except _ERRORS as error:
        raise _blocked("before_deletion", error) from None


@contextmanager
def deletion_guard(root, source, item, signed):
    """Watch just the handle-bound removal, outside project receipt writes."""
    from .migration_offload import _revalidate_git_for_deletion

    def check(guard=None):
        try:
            _revalidate_git_for_deletion(source, Path(item["path"]), root=root, batch_guard=guard)
        except LegacyCleanupBoundDeleteError as error:
            error.git_diagnostic = _record_failure("before_deletion", error, guard)
            raise

    if signed is None:
        yield check
        return
    writer = signed if isinstance(signed, _WriterScope) else writer_scope(root, source, signed)
    review = _REVIEW.get()
    guard = None
    phase = "baseline_comparison"
    with ExitStack() as stack:
        try:
            git._require(root.resolve() == writer.root and source == writer.startup.source)
            git._require(not hasattr(writer.active, "guard"))
            phase = "watch_start"
            guard = changes.BatchGuard(writer.startup, progress=review.progress if review else None)
            stack.enter_context(guard)
            # Discover again after arming, even for two consecutive files in the same folder.
            phase = "baseline_comparison"
            group = _checked_item(root, source, item, writer.signed)
            phase = "watch_start"
            guard.seal(group)
        except OperationCancelled:
            raise
        except _ERRORS as error:
            # A real event can invalidate the scan before seal() reads the queue.
            if guard is not None and phase == "baseline_comparison":
                try:
                    guard.check()
                except OperationCancelled:
                    raise
                except _ERRORS:
                    pass  # Preserve the monitor's first detail, never authorize a failed scan.
            raise _blocked(phase, error, guard) from None
        writer.active.guard = guard
        try:
            yield lambda: check(guard)
        finally:
            del writer.active.guard
