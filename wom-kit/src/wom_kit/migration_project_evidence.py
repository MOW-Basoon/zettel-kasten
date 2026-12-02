"""Inspect the Git ownership of one migration copy without repairing the project."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from . import activity_cleanup as activity
from . import archive_services as services
from . import project_runtime, release_origin


UNAVAILABLE = "migration_git_review_evidence_unavailable"


def _require(condition):
    if not condition:
        raise ValueError(UNAVAILABLE)


def _git(root, *args, allowed=(0,), limit=1024 * 1024):
    command = ["git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
               "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.allow=never", "-C", str(root), *args]
    result = services._wom_kit_project_update_run_capped(
        command, environment=services.wom_kit_project_update_git_environment(),
        timeout_seconds=30, max_output_bytes=limit)
    _require(result is not None and result[0] in allowed)
    return result


def _safe_absolute(path):
    path = Path(path)
    _require(path.is_absolute() and ".." not in path.parts)
    return activity._safe_path(path).resolve(strict=True)


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _environment_supported():
    # Scrubbing an alternate index before inspection could hide an owner's staged file.
    redirects = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_PARAMETERS",
                 "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
                 "GIT_CEILING_DIRECTORIES"}
    _require(not redirects.intersection(key.upper() for key in os.environ))
    # Transport settings and the safe-directory allowlist do not redirect an index or worktree.
    count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    _require(0 <= count <= 256)
    for number in range(count):
        name = os.environ.get(f"GIT_CONFIG_KEY_{number}", "").lower()
        _require(name == "safe.directory" or name.startswith(("credential.", "http.")))


def _project_pin(project, mirror):
    def read_pin(path):
        safe = _safe_absolute(path)
        _require(safe.is_file() and safe.stat().st_size <= 64)
        return safe.read_text(encoding="utf-8").strip()

    tag = read_pin(mirror.parent / "installed-version.txt")
    _require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:b[1-9][0-9]*)?", tag))
    _require(tag == read_pin(mirror / "installed-version.txt"))
    _, raw_origin = _git(mirror, "config", "--local", "--get-all", "remote.origin.url")
    origin = urlsplit(raw_origin.rstrip(b"\r\n").decode("ascii"))
    _require(origin.scheme == "https" and origin.netloc == "github.com" and not origin.query and not origin.fragment)
    repo = origin.path.removesuffix(".git")
    wheel = f"{tag}/wom_kit-{tag[1:]}-py3-none-any.whl"
    _require(release_origin.official_wheel_match(f"https://github.com{repo}/releases/download/{wheel}"))
    _, head = _git(mirror, "rev-parse", "--verify", "HEAD^{commit}")
    _, pinned = _git(mirror, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    _require(head == pinned)
    commit = head.strip().decode("ascii")
    _require(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit))
    _, lock = _git(mirror, "cat-file", "blob", f"{commit}:wom-kit/project-runtime-supply-lock-{tag}.json")
    inspected = project_runtime.inspect_runtime(project, tag[1:], expected_commit=commit,
                                                expected_supply_lock_sha256=hashlib.sha256(lock).hexdigest())
    _require(inspected.get("receipt_candidate_valid") and inspected.get("receipt_sha256"))
    _require(project_runtime.launcher_snapshot(project, tag[1:])["already_target"])
    return {"tag": tag, "commit": commit, "runtime_receipt": inspected["receipt_sha256"]}


def _worktree_layout(root, protected_paths):
    _, raw = _git(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir",
                  "--git-common-dir", "--git-path", "index")
    rows = raw.splitlines()
    _require(len(rows) == 4)
    top, admin, common = (_safe_absolute(os.fsdecode(row)) for row in rows[:3])
    _require(root == top and admin.is_dir() and common.is_dir())
    # A separate gitdir can have any name and be physically inside the export.
    # Its refs, objects and worktree control files are never migration copies.
    if any(path.is_relative_to(directory) for path in protected_paths for directory in (admin, common)):
        raise ValueError("migration_git_review_administration")
    # An alternate object database may itself be inside the migration folder.
    # Until the full chain can be bound, the owner cannot certify this scope.
    objects = _safe_absolute(common / "objects")
    _require(objects.is_dir())
    for name in ("alternates", "http-alternates"):
        _require(not _present(objects / "info" / name))
    index = Path(os.fsdecode(rows[3]))
    _require(index == admin / "index")
    for lock in (admin / "HEAD.lock", common / "packed-refs.lock", admin / "index.lock"):
        _require(not _present(lock))
    return admin, common, index


def _registered_roots(root):
    _, raw = _git(root, "worktree", "list", "--porcelain", "-z")
    _require(raw.endswith(b"\0\0"))
    roots = set()
    for record in raw[:-2].split(b"\0\0"):
        fields = record.split(b"\0")
        _require(fields[0].startswith(b"worktree ") and b"bare" not in fields
                 and not any(field.startswith(b"prunable") for field in fields))
        path = _safe_absolute(os.fsdecode(fields[0][9:]))
        _require(path.is_dir() and path not in roots)
        roots.add(path)
    _require(root in roots)
    return roots


def _index_stamp(path):
    if not _present(path):
        return None
    safe = _safe_absolute(path)
    info = safe.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _check_owner(root, index, candidate):
    rc, head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
    if rc:
        _, branch = _git(root, "symbolic-ref", "-q", "HEAD")
        ref = branch.strip().decode("utf-8")
        _require(ref.startswith("refs/heads/"))
        _git(root, "show-ref", "--verify", "--quiet", ref, allowed=(1,))
    stamp = _index_stamp(index)
    _require(rc or stamp is not None)
    if candidate.is_relative_to(root):
        relative = candidate.relative_to(root)
        _require(relative.parts)
        # Include gitlinks and tracked ancestor entries as well as staged removals.
        pathspec = ":(icase,literal)" + relative.parts[0]
        tree = [] if rc else ["--with-tree=HEAD"]
        _, names = _git(root, "ls-files", "-z", *tree, "--", pathspec, limit=16 * 1024 * 1024)
        ancestors = {relative, *relative.parents}
        if any(Path(os.fsdecode(name)) in ancestors for name in names.split(b"\0") if name):
            raise ValueError("migration_git_review_tracked")
    _require(stamp == _index_stamp(index) and not _present(index.with_name("index.lock")))
    return {"root": str(root), "head": head.strip().decode("ascii"), "index": stamp}


def project_evidence(project: Path, archive: Path, candidate: Path, related_worktrees: tuple[Path, ...],
                     *, check_path: Path | None = None) -> dict:
    """Bind a complete owner-declared scope to observable project and worktree records.

    Return no private paths. The caller independently checks the empty marker,
    both file handles, and the two operator declarations every time it uses this result.
    """
    try:
        _environment_supported()
        project, archive = _safe_absolute(project), _safe_absolute(archive)
        candidate = Path(candidate)
        _require(_safe_absolute(candidate.parent) == candidate.parent and candidate.is_relative_to(project)
                 and archive.is_relative_to(project) and archive != project
                 and not candidate.is_relative_to(project / ".zettel-kasten"))
        roots = {_safe_absolute(path) for path in related_worktrees}
        for ancestor in {*candidate.parents, archive, *archive.parents} - {project}:
            if _present(ancestor / ".git"):
                roots.add(_safe_absolute(ancestor))
        mirror = project / ".zettel-kasten" / "source"
        pin = None
        if _present(mirror.parent):
            roots.add(_safe_absolute(mirror))
            pin = _project_pin(project, mirror)
        owners = {}
        visited = set()
        protected_paths = (candidate, check_path) if check_path is not None else (candidate,)
        for root in sorted(roots):
            _, common, _ = _worktree_layout(root, protected_paths)
            if (root, common) in visited:
                continue
            for registered in sorted(_registered_roots(root)):
                admin, actual_common, index = _worktree_layout(registered, protected_paths)
                _require(actual_common == common)
                visited.add((registered, common))
                owners[registered] = _check_owner(registered, index, check_path or candidate)
                owners[registered]["admin_identity"] = activity._directory_state(admin)["identity"]
                owners[registered]["common_identity"] = activity._directory_state(common)["identity"]
        _require(pin or any(candidate.is_relative_to(owner) for owner in owners))
        return {"project_pin": pin, "worktree_count": len(owners),
                "worktrees_sha256": activity.digest([owners[root] for root in sorted(owners)])}
    except ValueError as error:
        if str(error) in {"migration_git_review_tracked", "migration_git_review_administration"}:
            raise
        raise ValueError(UNAVAILABLE) from None
    except (OSError, RuntimeError, UnicodeError):
        raise ValueError(UNAVAILABLE) from None
