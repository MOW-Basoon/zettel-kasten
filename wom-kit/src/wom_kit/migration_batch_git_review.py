"""Share current Git, worktree and filesystem alias evidence across historical migration copies."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from . import activity_cleanup as activity
from . import migration_project_evidence as git
from .migration_git_aliases import AliasReview


class _GroupAliases(AliasReview):
    """Discover the graph once. Relationships to individual candidates are evaluated by physical ID."""

    def __init__(self, project):
        super().__init__(project, None)

    def _candidate_ids(self):
        return set(), None

    def file_alias(self, path, info):
        # Every multi-link candidate is retained independently. A symlink to an
        # otherwise single-link file is recorded by inspect() with the target ID.
        return False


class Group:
    def __init__(self, project, source):
        self.project = project
        self.source = source
        self.aliases = _GroupAliases(project)
        self.admins = set()
        self.worktrees = set()
        self.tracked = set()
        self.tracked_parents = set()
        self.directory_checks = {}
        self.file_targets = set()
        self.directory_targets = set()

    def new_owner(self):
        return Group(self.project, self.source)

    def merge_owner(self, owner):
        self.admins.update(owner.admins)
        self.worktrees.update(owner.worktrees)
        self.tracked.update(owner.tracked)
        self.tracked_parents.update(owner.tracked_parents)

    def read_owner(self, worktree, head, row):
        self.worktrees.add(worktree)
        covers = self.source.is_relative_to(worktree) or worktree.is_relative_to(self.source)
        if covers:
            # Include tree entries by deriving the exact parents of files and gitlinks.
            # Each owner's index and immutable HEAD tree are read once for the group.
            _, index = git._git(worktree, "ls-files", "-z", limit=32 * 1024 * 1024)
            tree = (git._git(worktree, "ls-tree", "-rtz", "--full-tree", head,
                             limit=32 * 1024 * 1024)[1] if head else b"")
            def remember(name, paths):
                relative = Path(os.fsdecode(name))
                git._require(relative.parts and not relative.is_absolute() and ".." not in relative.parts)
                path = worktree / relative
                if path.is_relative_to(self.source) or self.source.is_relative_to(path):
                    paths.add(path)
            for name in index.split(b"\0"):
                if name:
                    remember(name, self.tracked)
            for row_bytes in tree.split(b"\0"):
                if row_bytes:
                    header, name = row_bytes.split(b"\t", 1)
                    _, kind, _ = header.split()
                    # An exact tree entry is protected even for an empty Git tree.
                    # A tree ancestor by itself does not track an untracked sibling.
                    remember(name, self.tracked_parents if kind == b"tree" else self.tracked)
            row.update(index="checked_per_copy", head="checked_per_copy" if head else "unborn")
        else:
            # Parsing the index detects damage even in a disjoint checkout.
            git._git(worktree, "ls-files", "-z", "--", ":(literal).git")
            row.update(index="disjoint", head="disjoint" if head else "unborn")
        row["path_relation"] = "overlaps_migration_folder" if covers else "disjoint"

    def finish(self):
        for path in self.tracked:
            self.tracked_parents.update(path.parents)
        for path, (_, identity) in self.aliases.bindings.items():
            row = self.aliases.rows[path]
            (self.directory_targets if row["kind"] == "directory" else self.file_targets).add(tuple(identity))
            row["relation"] = "checked_per_copy"

    def directory_reason(self, directory):
        if directory not in self.directory_checks:
            from .migration_offload import _git_admin_directory
            if directory == self.project:
                reason = None
                for parent in self.project.parents:
                    info = parent.lstat()
                    if (info.st_dev, info.st_ino) in self.directory_targets:
                        reason = "migration_git_review_alias_contains_copy"
                        break
            else:
                reason = self.directory_reason(directory.parent)
            if not reason:
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode) or not info.st_dev or not info.st_ino
                        or getattr(info, "st_file_attributes", 0) & 1024):
                    raise ValueError(git.UNAVAILABLE)
                if (info.st_dev, info.st_ino) in self.directory_targets:
                    reason = "migration_git_review_alias_contains_copy"
                elif directory in self.admins or _git_admin_directory(directory):
                    reason = "migration_git_review_administration"
                elif directory.is_relative_to(self.source) and os.path.lexists(directory/".git"):
                    reason = "protected_project_directory"
                elif directory in self.tracked:
                    reason = "migration_git_review_tracked"
            self.directory_checks[directory] = reason
        return self.directory_checks[directory]

    def reason(self, item):
        path = Path(item["path"])
        identity = item["state"]["identity"]
        git._require(path.is_relative_to(self.source) and path != self.source)
        if item["state"].get("link_count", 1) != 1:
            return "migration_copy_has_multiple_file_links"
        if (identity["device"], identity["inode"]) in self.file_targets:
            return "migration_git_review_alias_points_to_copy"
        if path in self.tracked or path in self.tracked_parents:
            return "migration_git_review_tracked"
        return self.directory_reason(path.parent)


def _anchor(archive, source):
    from .migration_offload import _git_admin_directory
    empty = []
    for directory in (source, *source.parents):
        if _git_admin_directory(directory):
            raise ValueError("migration_git_review_administration")
        if not archive.is_relative_to(directory):
            continue
        marker = directory / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 1024 and info.st_ino:
            with os.scandir(marker) as entries:
                if next(entries, None) is None:
                    empty.append((directory, (info.st_dev, info.st_ino, info.st_mtime_ns)))
    git._require(len(empty) == 1 and empty[0][0] not in {archive, source} and not archive.is_relative_to(source))
    return empty[0]


def observe(archive, source, related=()):
    project, marker = _anchor(archive, source)
    group = Group(project, source)
    evidence = git.project_evidence(project, archive, source, related, batch=group)
    git._require(_anchor(archive, source) == (project, marker))
    group.finish()
    # Scope binds repository identity, worktree HEAD/index, pin, empty marker and alias destinations.
    # A legitimate new local file or deletion of another selected copy does not change it.
    signed = {"project": str(project), "project_identity": activity._directory_state(project),
              "archive_identity": activity._directory_state(archive), "marker": list(marker),
              "related_worktrees": [str(p) for p in related],
              "sha256": activity.digest(evidence)}
    return group, signed, evidence["report"]


def classify(root, source, inventory, related):
    candidates = [item for item in inventory["held"] if item["reason"] == "migration_git_inventory_unavailable"]
    if not candidates:
        return
    try:
        group, signed, scope = observe(root, source, related)
    except (OSError, ValueError, RuntimeError) as error:
        scope = getattr(error, "report", None) or git.scope_report()
        if not scope["gaps"]:
            scope["gaps"] = [{"path": ".", "reason": "empty_project_marker_or_scope_unavailable"}]
        inventory["git_batch_review"] = {"candidate_count": len(candidates), "eligible_count": 0,
                                         "held_count": len(candidates), "scope": scope}
        return
    eligible = reconsider(group, inventory)
    inventory["git_batch_review"] = {"candidate_count": len(candidates), "eligible_count": eligible,
                                     "held_count": len(candidates) - eligible, "scope": scope}
    if eligible:
        inventory["batch_git_evidence"] = signed
        inventory["git_protection"] = {"state": "batch_reviewed", "reason_code": "current_git_scope_checked"}


def reconsider(group, inventory):
    kept, eligible = [], 0
    for item in inventory["held"]:
        if item["reason"] != "migration_git_inventory_unavailable":
            kept.append(item)
            continue
        try:
            reason = group.reason(item)
        except (ValueError, OSError, RuntimeError):
            reason = git.UNAVAILABLE
        if reason:
            kept.append({**item, "reason": reason})
        else:
            inventory["matches"].append({k: v for k, v in item.items() if k not in ("reason", "remote_check_only")})
            eligible += 1
    inventory["held"] = kept
    return eligible


def checked_group(root, source, signed):
    current, binding, _ = observe(root, source, tuple(map(Path, signed["related_worktrees"])))
    if binding != signed:
        raise ValueError("migration_git_review_evidence_changed")
    return current


def reassess(root, source, inventory):
    signed = inventory["batch_git_evidence"]
    try:
        group = checked_group(root, source, signed)
        error = None
    except (ValueError, OSError, RuntimeError):
        group = None
        error = "migration_git_review_evidence_changed"
    selected = []
    changed = 0
    for item in inventory["matches"]:
        try:
            reason = error or group.reason(item)
            if not reason:
                info = activity._safe_path(item["path"]).lstat()
                state = item["state"]
                identity = state["identity"]
                if not stat.S_ISREG(info.st_mode):
                    reason = "migration_local_copy_changed"
                elif info.st_nlink != 1:
                    reason = "migration_copy_has_multiple_file_links"
                elif (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
                    identity["device"], identity["inode"], state["size"], state["mtime_ns"]
                ):
                    reason = "migration_local_copy_changed"
        except (ValueError, OSError, RuntimeError):
            reason = "migration_local_copy_changed"
        if reason:
            inventory["held"].append({**item, "reason": reason, "remote_state": "verified_match"})
            changed += 1
        else:
            selected.append(item)
    inventory["matches"] = selected
    if error:
        review = inventory["git_batch_review"]
        review["scope"] = {**review["scope"], "decision": "held",
                           "gaps": [{"path": ".", "reason": "git_evidence_changed_since_review"}]}
        review["held_count"] += review["eligible_count"]
        review["eligible_count"] = 0
    elif changed:
        review = inventory["git_batch_review"]
        review["held_count"] += changed
        review["eligible_count"] -= changed
