"""Inspect live filesystem aliases that can affect one physical migration copy."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from . import activity_cleanup as activity


_MAX_ALIASES = 512
_MAX_HOPS = 32
_MAX_DIRECTORIES = 8192
_MAX_ENTRIES = 200_000


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 1024)


def _identity(info):
    if not info.st_ino or not info.st_dev:
        raise ValueError("alias_identity_unavailable")
    return info.st_dev, info.st_ino


def _check_local(path):
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("alias_nonlocal_or_device_target")
    if os.name == "nt":
        import ctypes
        # A drive letter may map to a network share. Inspect only fixed local drives.
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) != 3:
            raise ValueError("alias_nonlocal_or_device_target")


def _target_path(link, raw):
    if os.name == "nt":
        if raw.startswith("\\\\?\\") and len(raw) >= 7 and raw[5:7] == ":\\" and raw[4].isascii() and raw[4].isalpha():
            raw = raw[4:]  # os.readlink returns a DOS substitution path for an ordinary junction.
        target = Path(raw)
        if (target.drive or target.root) and not target.is_absolute():
            raise ValueError("alias_nonlocal_or_device_target")
    else:
        target = Path(raw)
    seen_name = False
    for part in (target.parts[1:] if target.anchor else target.parts):
        if part == ".." and seen_name:
            raise ValueError("alias_noncanonical_parent_traversal")
        seen_name |= part != ".."
    path = target if target.is_absolute() else link.parent / target
    _check_local(path)
    return path


def _resolve(link):
    # Inspect each hop before following it. Native resolve() alone could enter
    # a network share or an unknown reparse provider while classifying a link.
    path = link
    chain = []
    seen = set()
    while True:
        _check_local(path)
        current = Path(path.anchor)
        parts = path.parts[1:]
        for offset, part in enumerate(parts):
            if part == "..":
                current = current.parent
                continue
            current /= part
            info = current.lstat()
            if not _linked(info):
                continue
            if os.name == "nt" and getattr(info, "st_reparse_tag", 0) not in (
                    stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT):
                raise ValueError("alias_unsupported_reparse_tag")
            identity = _identity(info)
            if identity in seen or len(chain) >= _MAX_HOPS:
                raise ValueError("alias_cycle_or_hop_limit")
            seen.add(identity)
            raw = os.readlink(current)
            chain.append((current, identity, info.st_mtime_ns, raw))
            path = _target_path(current, raw).joinpath(*parts[offset + 1:])
            break
        else:
            actual = activity._safe_path(current).resolve(strict=True)
            _check_local(actual)
            info = actual.lstat()
            identity = _identity(info)
            for entry, key, mtime, raw in chain:
                checked = entry.lstat()
                if (_identity(checked), checked.st_mtime_ns, os.readlink(entry)) != (key, mtime, raw):
                    raise ValueError("alias_changed_during_review")
            if not chain:
                raise ValueError("alias_changed_during_review")
            return actual, info, [[str(p), list(key), mtime, raw] for p, key, mtime, raw in chain], identity


def _broad_target(directory):
    boundaries = {Path.home(), Path(directory.anchor)}
    for variable in ("USERPROFILE", "SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        if value := os.environ.get(variable):
            boundaries.add(Path(value))
    return any(boundary.is_relative_to(directory) for boundary in boundaries if boundary.is_absolute())


class _AliasGitPointerError(ValueError):
    def __init__(self, path, reason):
        super().__init__(reason)
        self.path = path


def _git_pointer(path, prefix):
    from .exact_operation_manifest import _read_plain_file

    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8192:
        raise ValueError("alias_git_pointer_unavailable")
    raw = _read_plain_file(path, max_bytes=8192, heartbeat=lambda: None).rstrip(b"\r\n")
    if not raw.startswith(prefix) or not raw[len(prefix):] or any(char in raw for char in (b"\0", b"\n", b"\r")):
        raise ValueError("alias_git_pointer_unavailable")
    target = _target_path(path, os.fsdecode(raw[len(prefix):]))
    # A relative gitdir/commondir may have ordinary leading ".." components.
    # Validate its full path before Git can follow it into a separate volume.
    actual = activity._safe_path(Path(os.path.normpath(target))).resolve(strict=True)
    _check_local(actual)
    if not actual.is_dir():
        raise ValueError("alias_git_pointer_unavailable")
    return actual


def _checked_pointer(path, prefix=b""):
    try:
        return _git_pointer(path, prefix)
    except (OSError, RuntimeError, ValueError) as error:
        reason = str(error) if str(error).startswith("alias_") else "alias_git_pointer_unavailable"
        raise _AliasGitPointerError(path, reason) from None


def _check_git_marker(marker, info):
    if _linked(info):
        raise ValueError("alias_linked_git_marker")
    if stat.S_ISREG(info.st_mode):
        admin = _checked_pointer(marker, b"gitdir: ")
    elif stat.S_ISDIR(info.st_mode):
        admin = marker
    else:
        raise ValueError("alias_git_pointer_unavailable")
    common = admin / "commondir"
    try:
        common.lstat()
    except FileNotFoundError:
        return
    _checked_pointer(common)


def _enclosing_git(directory, project):
    from .migration_offload import _git_admin_directory

    roots, admins = set(), set()
    for parent in (directory, *directory.parents):
        try:
            marker = (parent / ".git").lstat()
        except FileNotFoundError:
            pass
        else:
            _check_git_marker(parent / ".git", marker)
            if parent != project:
                roots.add(parent)
        if _git_admin_directory(parent):
            admins.add(parent)
    return roots, admins


def _next_check(reason):
    if reason in {"alias_points_to_copy", "alias_directory_contains_copy", "alias_target_contains_physical_copy"}:
        return "Keep the copy while this link exposes the selected file."
    if reason.startswith("alias_git_") or "git_marker" in reason or "git_administration" in reason:
        return "Check the reported Git directory, registered worktrees, index and HEAD for this link's target."
    if "limit" in reason or "too_broad" in reason:
        return "Check the breadth or cycle of this link's target and its nested links before repeating review."
    if "changed" in reason:
        return "Repeat the review when this link and its target are stable."
    if reason == "alias_noncanonical_parent_traversal":
        return "Check the relative parent segments after directory names in this link's destination."
    if reason == "alias_target_has_unresolved_or_related_link":
        return "Inspect the nested link identified in this report and keep the copy."
    return "Check this link's destination, local volume, link type and read access before repeating review."


def _entry_role(name, info):
    if _linked(info):
        return "link"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if os.path.normcase(name) in {".git", "head", "HEAD", "config", "objects", "refs", "commondir", "gitdir", "packed-refs"}:
        return "git-evidence"
    return None


def _ambiguous_name(seen, name):
    if os.name != "nt":
        return False
    # A case-sensitive NTFS directory can contain distinct entries which
    # WindowsPath would merge in the ownership maps.
    folded = name.casefold()
    if folded in seen:
        return True
    seen.add(folded)
    return False


class AliasReview:
    def __init__(self, project, candidate, candidate_identity=None):
        self.project = project
        self.candidate = candidate
        self.candidate_identity = candidate_identity
        self.parents = None
        self.rows = {}
        self.bindings = {}
        self.owners = {}
        self.trees = {}
        self.directory_stamps = {}
        self.project_stamps = {}
        self.directories = self.entries = 0
        self.project_recheck_entries = 0
        self.limit_reported = False

    def queue_link(self, collection, path):
        if len(collection) >= _MAX_ALIASES:
            return False
        collection.add(path)
        return True

    def remember_directory(self, directory, stamp, roles, *, external=False):
        collection = self.directory_stamps if external else self.project_stamps
        collection[directory] = stamp, roles
        return self._stable_directory(directory, collection[directory], external=external)

    def _stable_directory(self, directory, check, *, external):
        from .migration_git_discovery import _MAX_ENTRIES as project_entry_limit, _directory_stamp

        original, roles = check
        before = _directory_stamp(directory)
        if before == original:
            return True
        if before[:2] != original[:2]:
            return False
        # Proofs and journals may create ordinary files while a review is
        # running. Reinspect the changed directory for links, owner markers,
        # children and hard-linked copies before clearing the timestamp change.
        current = set()
        names = set()
        with os.scandir(directory) as listing:
            for entry in listing:
                if external:
                    self.entries += 1
                    if self.entries > _MAX_ENTRIES:
                        return False
                else:
                    self.project_recheck_entries += 1
                    if self.project_recheck_entries > project_entry_limit:
                        return False
                if _ambiguous_name(names, entry.name):
                    return False
                info = entry.stat(follow_symlinks=False)
                role = _entry_role(entry.name, info)
                if role:
                    current.add((entry.name, role))
                elif stat.S_ISREG(info.st_mode):
                    check_file = external or (self.candidate_identity and self.candidate_identity["link_count"] > 1)
                    if check_file and self.file_alias(directory / entry.name, info):
                        return False
        return current == roles and _directory_stamp(directory) == before

    def _candidate_ids(self):
        if self.parents is None:
            self.parents = {_identity(parent.lstat()) for parent in self.candidate.parents}
            if self.candidate_identity is None:
                info = self.candidate.lstat()
                dev, ino = _identity(info)
                self.candidate_identity = {"device": dev, "inode": ino, "size": info.st_size,
                                           "link_count": info.st_nlink}
        return self.parents, (self.candidate_identity["device"], self.candidate_identity["inode"])

    def file_alias(self, path, info):
        from .migration_project_evidence import path_label

        if path == self.candidate:
            return False
        _, expected = self._candidate_ids()
        if info.st_size != self.candidate_identity["size"]:
            return False
        # Windows directory enumeration omits the volume and file ID. Obtain
        # that evidence for each size match before calling an external tree disjoint.
        if not info.st_ino or not info.st_dev:
            info = path.lstat()
        if _identity(info) != expected:
            return False
        if len(self.rows) >= _MAX_ALIASES and path not in self.rows:
            raise ValueError("alias_count_or_hop_limit")
        self.rows[path] = {"path": path_label(self.project, path), "kind": "file",
                           "target": path_label(self.project, self.candidate), "relation": "same_file",
                           "status": "held", "reason": "alias_points_to_copy",
                           "next_check": _next_check("alias_points_to_copy")}
        return True

    def _collect_tree(self, target):
        from .migration_git_discovery import _directory_stamp
        from .migration_offload import _git_admin_directory

        if target in self.trees:
            return self.trees[target]
        if _broad_target(target):
            raise ValueError("alias_target_scope_too_broad")
        roots, admins = _enclosing_git(target, self.project)
        if admins:
            raise ValueError("alias_points_into_git_administration")
        nested = set()
        pending = [target]
        visited = set()
        parent_ids, _ = self._candidate_ids()
        target_device = target.stat().st_dev
        while pending:
            directory = pending.pop()
            activity._safe_path(directory)
            stamp = _directory_stamp(directory)
            if stamp[:2] in visited or stamp[:2] in parent_ids:
                raise ValueError("alias_directory_identity_overlap")
            if stamp[0] != target_device:
                raise ValueError("alias_mounted_directory")
            visited.add(stamp[:2])
            self.directories += 1
            if self.directories > _MAX_DIRECTORIES:
                raise ValueError("alias_directory_limit")
            if _git_admin_directory(directory):
                admins.add(directory)
                continue
            roles = set()
            names = set()
            with os.scandir(directory) as listing:
                for entry in listing:
                    self.entries += 1
                    if self.entries > _MAX_ENTRIES:
                        raise ValueError("alias_entry_limit")
                    if _ambiguous_name(names, entry.name):
                        raise ValueError("alias_ambiguous_path_case")
                    path = directory / entry.name
                    info = entry.stat(follow_symlinks=False)
                    if role := _entry_role(entry.name, info):
                        roles.add((entry.name, role))
                    if os.path.normcase(entry.name) == ".git":
                        _check_git_marker(path, info)
                        roots.add(directory)
                    elif _linked(info):
                        if not self.queue_link(nested, path):
                            raise ValueError("alias_count_or_hop_limit")
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif stat.S_ISREG(info.st_mode) and self.file_alias(path, info):
                        nested.add(path)
            if not self.remember_directory(directory, stamp, roles, external=True):
                raise ValueError("alias_target_changed_during_review")
        self.trees[target] = roots, admins, nested
        return roots, admins, nested

    def inspect(self, path, roots, admins, gaps, active=()):
        from .migration_project_evidence import path_label

        if path in active:
            gaps.add((path, "alias_cycle_or_hop_limit"))
            return False
        if path in self.rows:
            return self.rows[path]["status"] == "checked"
        if len(self.rows) >= _MAX_ALIASES or len(active) >= _MAX_HOPS:
            if not self.limit_reported:
                gaps.add((path, "alias_count_or_hop_limit"))
                self.limit_reported = True
            return False
        row = {"path": path_label(self.project, path), "kind": "unknown", "target": None,
               "relation": "unresolved", "status": "held"}
        self.rows[path] = row
        try:
            link_info = path.lstat()
            if os.name == "nt":
                row["kind"] = "directory" if getattr(link_info, "st_file_attributes", 0) & 16 else "file"
                if getattr(link_info, "st_reparse_tag", 0) not in (stat.IO_REPARSE_TAG_MOUNT_POINT, stat.IO_REPARSE_TAG_SYMLINK):
                    raise ValueError("alias_unsupported_reparse_tag")
            direct = _target_path(path, os.readlink(path))
            row["direct_target"] = path_label(self.project, direct)
            target, info, chain, identity = _resolve(path)
            row["target"] = path_label(self.project, target)
            self.bindings[path] = [chain, list(identity)]
            parent_ids, file_id = self._candidate_ids()
            if stat.S_ISREG(info.st_mode):
                row["kind"] = "file"
                if target == self.candidate or identity == file_id:
                    row["relation"] = "same_file"
                    raise ValueError("alias_points_to_copy")
                tree_roots, tree_admins = _enclosing_git(target.parent, self.project)
                if tree_admins:
                    raise ValueError("alias_points_into_git_administration")
                roots.update(tree_roots)
                admins.update(tree_admins)
                self.owners[path] = tree_roots | tree_admins
            elif stat.S_ISDIR(info.st_mode):
                row["kind"] = "directory"
                if (self.candidate is not None and self.candidate.is_relative_to(target)) or identity in parent_ids:
                    row["relation"] = "contains_copy"
                    raise ValueError("alias_directory_contains_copy")
                tree_roots, tree_admins, nested = self._collect_tree(target)
                roots.update(tree_roots)
                admins.update(tree_admins)
                self.owners[path] = tree_roots | tree_admins
                complete = True
                for child in sorted(nested):
                    if not self.inspect(child, roots, admins, gaps, (*active, path)):
                        complete = False
                    self.owners[path].update(self.owners.get(child, ()))
                if not complete:
                    raise ValueError("alias_target_has_unresolved_or_related_link")
            else:
                raise ValueError("alias_target_type_unavailable")
            row.update(relation="disjoint", status="checked")
            return True
        except (OSError, RuntimeError, ValueError) as error:
            reason = str(error) if isinstance(error, ValueError) and str(error).startswith("alias_") else "alias_target_unreadable"
            row["reason"] = reason
            if isinstance(error, _AliasGitPointerError):
                row["problem_path"] = path_label(self.project, error.path)
            row["next_check"] = _next_check(reason)
            gaps.add((path, reason))
            return False

    def report(self, report):
        from .migration_project_evidence import path_label

        def hold(path, reason):
            row = self.rows.get(path)
            if row is not None:
                row.update(status="held", reason=reason, next_check=_next_check(reason))
            gap = {"path": path_label(self.project, path), "reason": reason}
            if gap not in report["gaps"]:
                report["gaps"].append(gap)

        for path, original in self.bindings.items():
            try:
                _, _, chain, identity = _resolve(path)
                if [chain, list(identity)] != original:
                    raise ValueError("alias changed")
            except (ValueError, OSError, RuntimeError):
                hold(path, "alias_changed_during_review")
        for external, collection in ((False, self.project_stamps), (True, self.directory_stamps)):
            for directory, check in collection.items():
                try:
                    if not self._stable_directory(directory, check, external=external):
                        raise ValueError("directory changed")
                except (ValueError, OSError, RuntimeError):
                    hold(directory, "alias_search_directory_changed")

        for path, owners in self.owners.items():
            labels = {path_label(self.project, root) for root in owners}
            for repository in report["repositories"]:
                if repository["path"] in labels:
                    labels.update(wt["path"] for wt in repository["worktrees"])
            if any(gap["path"] in labels for gap in report["gaps"]):
                hold(path, "alias_git_ownership_unresolved")
        for path, row in self.rows.items():
            if row.get("status") == "held" and row.get("reason"):
                hold(path, row["reason"])
        for item in report["gaps"]:
            if item["reason"].startswith("alias_"):
                item["next_check"] = _next_check(item["reason"])
        report["aliases"] = [self.rows[path] for path in sorted(self.rows)]

    def digest(self):
        return activity.digest([[str(path), self.bindings[path]] for path in sorted(self.bindings)])
