"""Locate present Git evidence for one project without traversing other disks."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services


# A truncated walk is a reportable gap and can never authorize removal.
_MAX_DIRECTORIES = 100_000
_MAX_ENTRIES = 2_000_000
_MAX_CONFIG_ROOTS = 128
_MAX_GAPS = 256


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 1024)


def _directory_stamp(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError("directory_identity_unavailable")
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _local_directory(path):
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\\\"):
        raise ValueError("unsupported_git_registration")
    path = activity._safe_path(path).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("git_registered_path_unavailable")
    return path


def _project_markers(project, roots, admins, gaps, aliases):
    from .migration_offload import _git_admin_directory
    from .migration_git_aliases import _ambiguous_name, _entry_role

    pending = [project]
    visited = set()
    project_device = None
    entries = 0
    while pending:
        directory = pending.pop()
        try:
            # A directory can be replaced or moved between listing its parent
            # and visiting it. Refuse an aliased or unstable search boundary.
            activity._safe_path(directory)
            before = _directory_stamp(directory)
            if project_device is None:
                project_device = before[0]
            elif before[0] != project_device:
                gaps.add((directory, "mounted_directory_not_scanned"))
                continue
            if before[:2] in visited:
                gaps.add((directory, "directory_identity_repeated"))
                continue
            if len(visited) >= _MAX_DIRECTORIES:
                gaps.add((directory, "project_directory_limit"))
                return
            visited.add(before[:2])
            children = []
            links = set()
            roles = set()
            names = set()
            signatures = set()
            with os.scandir(directory) as listing:
                for entry in listing:
                    entries += 1
                    if entries > _MAX_ENTRIES:
                        gaps.add((directory, "project_entry_limit"))
                        return
                    name = os.path.normcase(entry.name)
                    path = directory / entry.name
                    if _ambiguous_name(names, entry.name):
                        gaps.add((path, "alias_ambiguous_path_case"))
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        gaps.add((path, "project_entry_unreadable"))
                        continue
                    if role := _entry_role(entry.name, info):
                        roles.add((entry.name, role))
                    if len(gaps) >= _MAX_GAPS:
                        gaps.add((directory, "project_gap_limit"))
                        return
                    if name == ".git":
                        if directory != project:
                            if _linked(info):
                                gaps.add((path, "linked_git_marker"))
                            else:
                                roots.add(directory)
                        continue  # Worktree administration is inspected by Git.
                    if name in {"head", "HEAD", "objects", "commondir"}:
                        signatures.add(name)
                    try:
                        if _linked(info):
                            if not aliases.queue_link(links, path):
                                gaps.add((directory, "alias_count_or_hop_limit"))
                        elif stat.S_ISDIR(info.st_mode):
                            children.append(path)
                        elif (stat.S_ISREG(info.st_mode) and aliases.candidate_identity
                              and aliases.candidate_identity.get("link_count", 1) > 1):
                            if aliases.file_alias(path, info):
                                gaps.add((path, "alias_points_to_copy"))
                    except OSError:
                        gaps.add((path, "project_entry_unreadable"))
            if not aliases.remember_directory(directory, before, roles):
                gaps.add((directory, "directory_changed_during_scan"))
                continue
            if signatures and _git_admin_directory(directory):
                admins.add(directory)
                continue
            for link in sorted(links):
                aliases.inspect(link, roots, admins, gaps)
            pending.extend(sorted(children, reverse=True))
        except (OSError, ValueError):
            gaps.add((directory, "project_directory_unreadable"))


def _registered_paths(root):
    # Use Git's own include and path expansion rules. Read only these two
    # multi-valued settings, never credentials or arbitrary config output.
    warnings = []
    result = services._wom_kit_project_update_run_capped(
        ["git", "--no-pager", "--no-optional-locks", "-C", str(root), "config",
         "--includes", "--null", "--type=path", "--get-regexp", r"^(maintenance|scalar)\.repo$"],
        environment=services.wom_kit_project_update_git_environment(),
        timeout_seconds=15, max_output_bytes=128 * 1024, stderr_sink=warnings,
    )
    if any(warnings):
        raise ValueError("git_registration_unreadable")
    if result == (1, b""):
        return []
    if result is None or result[0] != 0 or not result[1].endswith(b"\0"):
        raise ValueError("git_registration_unreadable")
    paths = []
    for row in result[1][:-1].split(b"\0"):
        key, separator, value = row.partition(b"\n")
        if not separator or key not in (b"maintenance.repo", b"scalar.repo") or not value:
            raise ValueError("git_registration_unreadable")
        paths.append((key, Path(os.fsdecode(value))))
    return paths


def _inspect_registrations(project, roots, admins, gaps):
    from .migration_offload import _git_admin_directory

    pending = {project, *roots}
    checked = set()
    while pending:
        root = min(pending)
        pending.remove(root)
        if len(checked) >= _MAX_CONFIG_ROOTS:
            gaps.add((root, "git_registration_limit"))
            return
        checked.add(root)
        try:
            _local_directory(root)
            try:
                marker = (root / ".git").lstat()
            except FileNotFoundError:
                pass
            else:
                if _linked(marker):
                    raise ValueError("linked_git_marker")
            values = _registered_paths(root)
        except (OSError, ValueError):
            roots.discard(root)
            gaps.add((root, "git_registration_unreadable"))
            continue
        for key, path in values:
            try:
                path = _local_directory(path)
                if key == b"scalar.repo" and os.path.lexists(path / "src" / ".git"):
                    # A Scalar enlistment normally keeps the checkout in src.
                    if os.path.lexists(path / ".git"):
                        roots.add(path)
                        if path not in checked:
                            pending.add(path)
                    path = _local_directory(path / "src")
                if _git_admin_directory(path):
                    admins.add(path)
                    if path.name != ".git":
                        continue  # Must match a worktree's independently derived layout.
                    path = path.parent
                roots.add(path)
                if path not in checked:
                    pending.add(path)
            except (OSError, ValueError):
                gaps.add((path, "git_registered_path_unavailable"))


def discover(project, archive, candidate, supplied, *, aliases=None):
    """Return worktree roots, separate administration directories, and concrete gaps."""
    from .migration_git_aliases import AliasReview
    if aliases is None:
        aliases = AliasReview(project, candidate)
    roots = set()
    admins = set()
    gaps = set()
    for path in map(Path, supplied):
        try:
            roots.add(_local_directory(path))
        except (OSError, ValueError):
            gaps.add((path, "supplied_worktree_unavailable"))
    for ancestor in {*candidate.parents, archive, *archive.parents} - {project}:
        try:
            (ancestor / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            gaps.add((ancestor, "ancestor_git_marker_unreadable"))
        else:
            roots.add(ancestor)
    _project_markers(project, roots, admins, gaps, aliases)
    if len(roots) > _MAX_CONFIG_ROOTS:
        roots = set(sorted(roots)[:_MAX_CONFIG_ROOTS])
        gaps.add((project, "git_registration_limit"))
    _inspect_registrations(project, roots, admins, gaps)
    if len(roots) > _MAX_CONFIG_ROOTS:
        roots = set(sorted(roots)[:_MAX_CONFIG_ROOTS])
        gaps.add((project, "git_registration_limit"))
    return roots, admins, sorted(gaps)
