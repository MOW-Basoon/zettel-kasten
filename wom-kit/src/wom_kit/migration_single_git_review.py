"""Independent Git evidence for exactly one historical migration copy."""
import os
import stat
from pathlib import Path

from . import activity_cleanup as activity


def observe(archive, source, candidate, repositories, *, candidate_identity=None):
    from .migration_offload import _git_admin_directory
    from .migration_project_evidence import ScopeReviewError, UNAVAILABLE, path_label, project_evidence, scope_report

    empty = []
    gaps = []
    enclosing = []
    for directory in (candidate.parent, *candidate.parent.parents):
        if _git_admin_directory(directory):
            gaps.append((directory, "git_administration_contains_copy"))
        marker = directory / ".git"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            gaps.append((marker, "git_marker_unreadable"))
            continue
        if directory.is_relative_to(source):
            gaps.append((marker, "nested_repository_in_migration_export"))
        if archive.is_relative_to(directory) and source.is_relative_to(directory):
            enclosing.append(marker)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            gaps.append((marker, "linked_git_marker"))
            continue
        if stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(marker) as scan:
                    is_empty = next(scan, None) is None
                if is_empty and info.st_ino and archive.is_relative_to(directory) and source.is_relative_to(directory):
                    empty.append((directory, {"identity": activity._directory_state(marker),
                                              "mtime_ns": info.st_mtime_ns}))
            except (OSError, ValueError):
                gaps.append((marker, "git_marker_unreadable"))
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            gaps.append((marker, "invalid_git_marker"))
    if (len(empty) != 1 or empty[0][0] in {source, archive} or source.is_relative_to(archive)
            or archive.is_relative_to(source)):
        common = Path(os.path.commonpath((archive, source))) if archive.drive == source.drive else archive.parent
        marker = enclosing[0] if enclosing else common / ".git"
        gaps.append((marker, "unique_empty_project_marker_required"))
        if common != archive and candidate.is_relative_to(common) and source.is_relative_to(common):
            # An unqualified anchor can still report the specific known peers.
            # The explicit gap prevents eligibility even for a healthy owner.
            project_evidence(common, archive, candidate, repositories, initial_gaps=gaps, scan_project=False)
        report = scope_report()
        report["gaps"] = [{"path": path_label(common, path), "reason": code} for path, code in gaps]
        raise ScopeReviewError(UNAVAILABLE, report)
    project, marker_info = empty[0]
    evidence = project_evidence(project, archive, candidate, repositories, initial_gaps=gaps,
                                candidate_identity=candidate_identity)
    marker = project / ".git"
    try:
        current = {"identity": activity._directory_state(marker), "mtime_ns": marker.lstat().st_mtime_ns}
        with os.scandir(marker) as entries:
            stable = current == marker_info and next(entries, None) is None
    except (ValueError, OSError):
        stable = False
    if not stable:
        report = evidence["report"]
        report.update(decision="held", gaps=[{"path": ".git", "reason": "git_marker_changed_during_review"}])
        raise ScopeReviewError("migration_git_review_evidence_changed", report)
    return {"project": str(project), "project_identity": activity._directory_state(project),
            "archive_identity": activity._directory_state(archive),
            "marker": marker_info, "evidence": evidence, "candidate": str(candidate),
            "candidate_identity": candidate_identity,
            "related_worktrees": [str(item) for item in repositories]}


def revalidate(archive, source, candidate, recorded):
    from .migration_project_evidence import ScopeReviewError
    if str(candidate) != recorded.get("candidate"):
        raise ValueError("migration_git_review_evidence_unavailable")
    observed = observe(archive, source, candidate, tuple(Path(p) for p in recorded["related_worktrees"]),
                       candidate_identity=recorded.get("candidate_identity"))
    if observed != recorded:
        report = observed["evidence"]["report"]
        report["decision"] = "held"
        report["gaps"].append({"path": candidate.relative_to(source).as_posix(),
                               "reason": "git_evidence_changed_since_review"})
        raise ScopeReviewError("migration_git_review_evidence_changed", report)
