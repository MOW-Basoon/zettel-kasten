"""Independent Git evidence for exactly one historical migration copy."""
import os
import stat
from pathlib import Path

from . import activity_cleanup as activity


def _unavailable():
    return ValueError("migration_git_review_evidence_unavailable")


def observe(archive, source, candidate, repositories):
    from .migration_offload import _git_admin_directory, _worktree_tracked_files
    from .migration_project_evidence import project_evidence

    empty = []
    for directory in (candidate.parent, *candidate.parent.parents):
        if _git_admin_directory(directory):
            raise _unavailable()
        marker = directory / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        if directory.is_relative_to(source):
            # A nested repository inside a migration export is a protected
            # project. This route handles only an empty enclosing marker.
            raise _unavailable()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise _unavailable()
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(marker) as scan:
                if next(scan, None) is None:
                    if not info.st_ino:
                        raise _unavailable()
                    empty.append((directory, {"identity": activity._directory_state(marker),
                                              "mtime_ns": info.st_mtime_ns}))
                    continue
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _unavailable()
        if _worktree_tracked_files(directory, candidate):
            raise ValueError("migration_git_review_tracked")
    if len(empty) != 1:
        raise _unavailable()
    project, marker_info = empty[0]
    if (project == source or project == archive or not archive.is_relative_to(project)
            or not source.is_relative_to(project) or source.is_relative_to(archive)
            or archive.is_relative_to(source)):
        raise _unavailable()
    evidence = project_evidence(project, archive, candidate, repositories)
    return {"project": str(project), "project_identity": activity._directory_state(project),
            "archive_identity": activity._directory_state(archive),
            "marker": marker_info, "evidence": evidence, "candidate": str(candidate),
            "related_worktrees": [str(item) for item in repositories]}


def revalidate(archive, source, candidate, recorded):
    if str(candidate) != recorded.get("candidate"):
        raise _unavailable()
    observed = observe(archive, source, candidate, tuple(Path(p) for p in recorded["related_worktrees"]))
    if observed != recorded:
        raise ValueError("migration_git_review_evidence_changed")
