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
from .version_policy import release_version_value
from .operation_cancellation import OperationCancelled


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
    _require(path.is_absolute() and ".." not in path.parts and not path.drive.startswith("\\\\"))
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


class ProjectPinError(ValueError):
    def __init__(self, path, reason):
        super().__init__(reason)
        self.path = path


def _project_pin(project, mirror):
    pins = {}
    for role, path in services.wom_kit_project_update_pin_locations(project, mirror):
        observed = services.wom_kit_real_path_kind_observation(project, path)
        if role != "project_pin" and observed["state"] == "passed" and observed["kind"] == "missing":
            continue
        if observed["state"] != "passed" or observed["kind"] != "file":
            raise ProjectPinError(path, "installed_version_file_unavailable")
        raw = services._wom_kit_read_bounded_real_bytes(
            project, path, max_bytes=services.WOM_KIT_VERSION_PIN_MAX_BYTES)
        if raw is None:
            raise ProjectPinError(path, "installed_version_file_unreadable")
        try:
            value = release_version_value(raw.decode("utf-8-sig").strip(), include_prefix=True)
        except UnicodeError:
            value = None
        if value is None:
            raise ProjectPinError(path, "installed_version_file_invalid")
        if role != "project_pin" and value != pins["project_pin"]:
            raise ProjectPinError(path, "installed_version_file_conflicts_with_project_pin")
        pins[role] = value
    tag = pins["project_pin"]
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
    return {"tag": tag, "commit": commit, "runtime_receipt": inspected["receipt_sha256"],
            "pin_roles": list(pins)}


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
    gaps = []
    for record in raw[:-2].split(b"\0\0"):
        fields = record.split(b"\0")
        _require(fields[0].startswith(b"worktree "))
        path = Path(os.fsdecode(fields[0][9:]))
        try:
            _require(b"bare" not in fields and not any(field.startswith(b"prunable") for field in fields))
            path = _safe_absolute(path)
            _require(path.is_dir() and path not in roots)
        except (ValueError, OSError, RuntimeError):
            gaps.append((path, "registered_worktree_unavailable"))
            continue
        roots.add(path)
    if root not in roots:
        gaps.append((root, "worktree_registration_mismatch"))
    # Bind Git's actual registration records too. A branch, worktree lock or
    # HEAD can change while another independent owner is still being read.
    return roots, sorted(gaps), hashlib.sha256(raw).digest()


def _index_stamp(path):
    if not _present(path):
        return None
    safe = _safe_absolute(path)
    info = safe.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def scope_report():
    return {"scope": "current_project_physical_copy", "decision": "held", "repositories": [], "aliases": [], "gaps": [],
            "limits": ["unregistered_external_repositories", "offline_disks_and_historical_git_settings"]}


class ScopeReviewError(ValueError):
    def __init__(self, code, report):
        super().__init__(code)
        self.report = report


def path_label(project, path):
    path = Path(path)
    if path.is_relative_to(project):
        return path.relative_to(project).as_posix()
    try:
        return Path(os.path.relpath(path, project)).as_posix()
    except ValueError:
        # No project-relative pathname exists across Windows drive boundaries.
        return path.as_posix()


def _head_covers(root, commit, relative):
    """Inspect only the trees on this physical path, including ancestor gitlinks."""
    tree = commit
    for index, part in enumerate(relative.parts):
        _, raw = _git(root, "ls-tree", "-z", tree, limit=16 * 1024 * 1024)
        matching = []
        for entry in raw.split(b"\0"):
            if entry:
                header, name = entry.split(b"\t", 1)
                if os.path.normcase(os.fsdecode(name)) == os.path.normcase(part):
                    matching.append(header.split())
        if not matching:
            return False
        _require(len(matching) == 1 and len(matching[0]) == 3)
        _, kind, oid = matching[0]
        if kind != b"tree" or index + 1 == len(relative.parts):
            return True
        tree = oid.decode("ascii")
    return True


def _check_owner(root, index, candidate, row, batch=None):
    rc, raw = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
    head = raw.strip().decode("ascii")
    if rc:
        _, branch = _git(root, "symbolic-ref", "-q", "HEAD")
        ref = branch.strip().decode("utf-8")
        _require(ref.startswith("refs/heads/"))
        _git(root, "show-ref", "--verify", "--quiet", ref, allowed=(1,))
    else:
        _git(root, "cat-file", "-e", "HEAD^{tree}")
    stamp = _index_stamp(index)
    _require(rc or stamp is not None)
    if batch is not None:
        batch.read_owner(root, head, row)
    elif candidate.is_relative_to(root):
        relative = candidate.relative_to(root)
        _require(relative.parts)
        _, names = _git(root, "ls-files", "-z", "--", ":(icase,literal)" + relative.parts[0],
                        limit=16 * 1024 * 1024)
        ancestors = {relative, *relative.parents}
        tracked = any(Path(os.fsdecode(name)) in ancestors or Path(os.fsdecode(name)).is_relative_to(relative)
                      for name in names.split(b"\0") if name)
        row["index"] = "tracked" if tracked else "not_tracked"
        row["head"] = "unborn" if rc else ("tracked" if _head_covers(root, head, relative) else "not_tracked")
    else:
        # Even a disjoint registration with a broken current index is a gap.
        _git(root, "ls-files", "-z", "--", ":(literal)" + candidate.name, limit=16 * 1024 * 1024)
        row.update(index="disjoint", head="unborn" if rc else "disjoint")
    final_head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allowed=(0, 1))
    _require(final_head == (rc, raw) and stamp == _index_stamp(index) and not _present(index.with_name("index.lock")))
    return {"root": str(root), "head": head, "index": stamp}


def _check_final_layout(layout, owner):
    """Recheck earlier reads after every owner and registration has finished."""
    admin, common = layout
    _require(owner["admin_identity"] == activity._directory_state(admin)["identity"]
             and owner["common_identity"] == activity._directory_state(common)["identity"])
    _require(owner["index"] == _index_stamp(admin / "index"))
    for lock in (admin / "HEAD.lock", common / "packed-refs.lock", admin / "index.lock"):
        _require(not _present(lock))


def _owner_observations(probes, candidate, batch):
    """Inspect independent Git owners without sharing mutable batch evidence.

    The caller takes and rechecks the registrations. Each owner independently
    checks its layout, HEAD and index before and after the read. Reduce in
    discovery order, even when a later owner finishes or fails first.
    """
    parallel = (batch is not None and 2 <= len(probes) <= 3
                and len({common for _, common, _ in probes}) == len(probes)
                and services._wom_kit_git_probe_budget_summary() is None)

    def observe(probe):
        worktree, common, row = probe
        local = batch.new_owner() if parallel else batch
        layout = ()
        try:
            admin, actual_common, index = _worktree_layout(worktree, () if local is not None else (candidate,))
            _require(actual_common == common)
            layout = admin, actual_common
            owner = _check_owner(worktree, index, candidate, row, local)
            if local is not None:
                local.admins.update(layout)
            owner["admin_identity"] = activity._directory_state(admin)["identity"]
            owner["common_identity"] = activity._directory_state(common)["identity"]
            return layout, owner, None, local
        except OperationCancelled:
            raise
        except (ValueError, RuntimeError, OSError) as error:
            return layout, None, str(error), local

    if not parallel:
        return list(map(observe, probes))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(probes), thread_name_prefix="wom-git-owner") as pool:
        return list(pool.map(observe, probes))


def project_evidence(project, archive, candidate, related_worktrees, *, initial_gaps=(), scan_project=True,
                     candidate_identity=None, batch=None):
    from .migration_git_aliases import AliasReview
    from .migration_git_discovery import discover

    report = scope_report()
    gaps = report["gaps"]

    def gap(path, reason):
        label = path if isinstance(path, str) else path_label(project, path)
        item = {"path": label, "reason": reason}
        if item not in gaps:
            gaps.append(item)

    for path, reason in initial_gaps:
        gap(path, reason)
    try:
        _environment_supported()
    except ValueError:
        gap("@git-environment", "git_ownership_or_configuration_redirect")
    try:
        _require(_safe_absolute(project) == project and _safe_absolute(archive) == archive
                 and _safe_absolute(candidate.parent) == candidate.parent and candidate.is_relative_to(project)
                 and archive.is_relative_to(project) and archive != project
                 and not candidate.is_relative_to(project / ".zettel-kasten"))
    except (OSError, RuntimeError, ValueError):
        gap(candidate.parent, "unsafe_project_or_copy_path")
        raise ScopeReviewError(UNAVAILABLE, report) from None
    profile = Path(os.environ.get("USERPROFILE") or Path.home())
    if project == project.parent or project in (profile, *profile.parents):
        scan_project = False
        gap(project, "project_boundary_too_broad")
    aliases = batch.aliases if batch is not None else AliasReview(project, candidate, candidate_identity)
    if scan_project:
        roots, admins, discovered_gaps = discover(project, archive, candidate, related_worktrees, aliases=aliases)
    else:
        # Without an identified project boundary, inspect supplied and exact
        # enclosing worktrees only. No recursive search or eligibility here.
        roots, admins, discovered_gaps = set(), set(), []
        for directory in related_worktrees:
            try:
                roots.add(_safe_absolute(directory))
            except (ValueError, OSError, RuntimeError):
                discovered_gaps.append((directory, "supplied_worktree_unavailable"))
        for directory in {*candidate.parents, archive, *archive.parents}:
            try:
                if _present(directory / ".git"):
                    roots.add(directory)
            except OSError:
                discovered_gaps.append((directory, "git_marker_unreadable"))
        gap(project, "project_discovery_boundary_unavailable")
    for path, reason in discovered_gaps:
        gap(path, reason)
    mirror = project / ".zettel-kasten" / "source"
    pin = None
    try:
        if _present(mirror.parent):
            roots.add(mirror)
            pin = _project_pin(project, mirror)
    except ProjectPinError as error:
        gap(error.path, str(error))
    except (OSError, ValueError, RuntimeError):
        gap(mirror, "installed_project_pin_unverified")
    report["project_pin"] = "verified" if pin else "unverified"
    owners, visited, known_admins = {}, set(), set()
    probes, registrations = [], []
    tracked = administration = False
    if len(roots) > 256:
        gap(project, "repository_limit_exceeded")
    for root in sorted(roots)[:256]:
        if root in visited:
            continue
        repository = {"path": path_label(project, root), "worktrees": []}
        report["repositories"].append(repository)
        try:
            _require(_safe_absolute(root) == root)
            admin, common, _ = _worktree_layout(root, () if batch is not None else (candidate,))
            known_admins.update((admin, common))
            registered, registration_gaps, stamp = _registered_roots(root)
            for path, reason in registration_gaps:
                gap(path, reason)
            _require(len(registered) <= 256 and len(visited | registered) <= 256)
        except (ValueError, OSError, RuntimeError) as error:
            is_admin = str(error) == "migration_git_review_administration"
            administration |= is_admin
            gap(root, "git_administration_contains_copy" if is_admin else "repository_or_registration_unreadable")
            continue
        registrations.append((root, registered, registration_gaps, stamp))
        for worktree in sorted(registered):
            visited.add(worktree)
            row = {"path": path_label(project, worktree),
                   "path_relation": "covers_copy" if candidate.is_relative_to(worktree) else "disjoint",
                   "index": "unavailable", "head": "unavailable"}
            repository["worktrees"].append(row)
            probes.append((worktree, common, row))

    observations = _owner_observations(probes, candidate, batch)
    for root, registered, registration_gaps, stamp in registrations:
        try:
            _require((registered, registration_gaps, stamp) == _registered_roots(root))
        except (ValueError, OSError, RuntimeError):
            gap(root, "worktree_registration_changed")
    for (worktree, _, row), (layout, owner, error, local) in zip(probes, observations, strict=True):
        known_admins.update(layout)
        if local is not batch:
            batch.merge_owner(local)
        if error is not None:
            is_admin = error == "migration_git_review_administration"
            administration |= is_admin
            gap(worktree, "git_administration_contains_copy" if is_admin else "index_head_or_worktree_unreadable")
            continue
        try:
            _check_final_layout(layout, owner)
        except (ValueError, OSError, RuntimeError):
            gap(worktree, "index_head_or_worktree_unreadable")
            continue
        owners[worktree] = owner
        if "tracked" in (row["head"], row["index"]):
            tracked = True
            gap(worktree, "exact_path_or_ancestor_tracked")
    for admin in sorted(admins - known_admins):
        gap(admin, "unresolved_git_administration")
    if not pin and not any(candidate.is_relative_to(owner) for owner in owners):
        gap(project, "installed_pin_or_covering_worktree_required")
    aliases.report(report)
    if gaps:
        gaps.sort(key=lambda item: (item["path"], item["reason"]))
        reason = "migration_git_review_tracked" if tracked else (
            "migration_git_review_administration" if administration else UNAVAILABLE)
        raise ScopeReviewError(reason, report)
    report["decision"] = "eligible"
    return {"project_pin": pin, "worktree_count": len(owners), "report": report, "aliases_sha256": aliases.digest(),
            "worktrees_sha256": activity.digest([owners[root] for root in sorted(owners)])}
