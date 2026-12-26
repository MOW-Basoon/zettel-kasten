"""Windows change notifications covering the inspected project while a batch is being removed."""
from __future__ import annotations

import ctypes
import hashlib
import os
import struct
from ctypes import wintypes
from pathlib import Path
from stat import S_ISDIR, S_ISREG


_FILE_LIST_DIRECTORY = 1
_SHARE_READ_WRITE_DELETE = 7
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS_OVERLAPPED = 0x42000000
_NAME_ATTRIBUTE_SIZE_WRITE_CREATION_SECURITY = 0x15F


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD), ("event", wintypes.HANDLE)]


def _api():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    h, d, p = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, d, d, p, d, d, h]
    api.CreateFileW.restype = h
    api.ReadDirectoryChangesW.argtypes = [h, p, d, wintypes.BOOL, d, p, ctypes.POINTER(_Overlapped), p]
    api.GetOverlappedResult.argtypes = [h, ctypes.POINTER(_Overlapped), ctypes.POINTER(d), wintypes.BOOL]
    api.CancelIoEx.argtypes = [h, ctypes.POINTER(_Overlapped)]
    api.CloseHandle.argtypes = [h]
    return api


class _Watch:
    def __init__(self, api, directory):
        self.api = api
        self.directory = directory
        self.buffer = ctypes.create_string_buffer(65536)
        self.overlap = _Overlapped()
        self.handle = api.CreateFileW(str(directory), _FILE_LIST_DIRECTORY, _SHARE_READ_WRITE_DELETE, None,
                                      _OPEN_EXISTING, _BACKUP_SEMANTICS_OVERLAPPED, None)
        if self.handle in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.arm()
        except BaseException:
            api.CloseHandle(self.handle)
            raise

    def arm(self):
        self.overlap = _Overlapped()
        if not self.api.ReadDirectoryChangesW(self.handle, self.buffer, len(self.buffer), True,
                                              _NAME_ATTRIBUTE_SIZE_WRITE_CREATION_SECURITY,
                                              None, ctypes.byref(self.overlap), None):
            raise ctypes.WinError(ctypes.get_last_error())

    def changes(self):
        used = wintypes.DWORD()
        while self.api.GetOverlappedResult(self.handle, ctypes.byref(self.overlap), ctypes.byref(used), False):
            if not used.value:
                raise ValueError("migration_git_review_change_monitor_overflow")
            raw = self.buffer.raw[:used.value]
            self.arm()
            at = 0
            while at + 12 <= len(raw):
                offset, action, length = struct.unpack_from("<III", raw, at)
                if length == 0 or length % 2 or at + 12 + length > len(raw):
                    raise ValueError("migration_git_review_change_monitor_overflow")
                path = Path(raw[at + 12:at + 12 + length].decode("utf-16-le"))
                if path.is_absolute() or ".." in path.parts or not path.parts:
                    raise ValueError("migration_git_review_change_monitor_overflow")
                yield action, self.directory / path
                if not offset:
                    break
                if offset < 12 + length or at + offset + 12 > len(raw):
                    raise ValueError("migration_git_review_change_monitor_overflow")
                at += offset
        if ctypes.get_last_error() != 996:  # ERROR_IO_INCOMPLETE means the next read is still armed.
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        self.api.CancelIoEx(self.handle, ctypes.byref(self.overlap))
        used = wintypes.DWORD()
        self.api.GetOverlappedResult(self.handle, ctypes.byref(self.overlap), ctypes.byref(used), True)
        self.api.CloseHandle(self.handle)


def _metadata(path, *, config=False):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    stamp = (s.st_dev, s.st_ino, s.st_mode, getattr(s, "st_file_attributes", 0), s.st_size, s.st_mtime_ns)
    if not config:
        return stamp
    if not S_ISREG(s.st_mode) or s.st_size > 1024 * 1024 or stamp[3] & 1024:
        raise ValueError("migration_git_review_configuration_unavailable")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) != s.st_size:
        raise ValueError("migration_git_review_configuration_unavailable")
    return (*stamp, hashlib.sha256(raw).digest())


def _config_paths(root):
    from .migration_project_evidence import _git
    from .migration_git_aliases import _check_local

    paths = set()
    for var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        code, raw = _git(root, "var", var, allowed=(0, 1))
        if code and (var != "GIT_CONFIG_SYSTEM" or os.environ.get("GIT_CONFIG_NOSYSTEM") != "1"):
            raise ValueError("migration_git_review_configuration_unavailable")
        if not code:
            for name in raw.splitlines():
                paths.add(Path(os.fsdecode(name)))
    if program_data := os.environ.get("PROGRAMDATA"):
        paths.add(Path(program_data) / "Git" / "config")
    _, raw = _git(root, "config", "--includes", "--null", "--show-origin", "--name-only", "--list")
    entries = raw.rstrip(b"\0").split(b"\0") if raw else []
    if len(entries) % 2:
        raise ValueError("migration_git_review_configuration_unavailable")
    for origin in entries[::2]:
        if origin.startswith(b"file:"):
            paths.add((root / os.fsdecode(origin[5:])).absolute())
        elif origin != b"command line:":
            raise ValueError("migration_git_review_configuration_unavailable")
    # Current default system/global config may be absent. Git var supplies
    # those paths too. Include paths need guarding even if an include is empty.
    _, raw = _git(root, "config", "--includes", "--null", "--show-origin", "--type=path",
                  "--get-regexp", r"^include(if\..*)?\.path$", allowed=(0, 1))
    fields = raw.rstrip(b"\0").split(b"\0") if raw else []
    if len(fields) % 2:
        raise ValueError("migration_git_review_configuration_unavailable")
    for origin, setting in zip(fields[::2], fields[1::2]):
        if not origin.startswith(b"file:") or b"\n" not in setting:
            raise ValueError("migration_git_review_configuration_unavailable")
        owner = Path(os.fsdecode(origin[5:]))
        owner = (root / owner).absolute()
        target = Path(os.fsdecode(setting.split(b"\n", 1)[1]))
        paths.update((owner, (owner.parent / target).absolute()))
    for path in paths:
        _check_local(path)
    return paths


_GIT_FIELDS = {
    "git_check_phase": frozenset({"baseline_comparison", "watch_start", "change_detection", "before_deletion"}),
    "git_change_kind": frozenset({
        "signed_scope_changed", "configuration_unavailable", "watch_limit", "watch_overflow",
        "git_administration", "scope_unavailable", "watch_unavailable", "watch_root_changed",
        "git_configuration", "git_index", "git_reference", "git_metadata", "git_environment",
        "alias_or_external", "migration_source", "project_file", "journal_changed", "progress_log_changed",
        "tracked_copy", "repository_unavailable", "registration_changed", "project_pin_unverified",
    }),
    "git_event_action": frozenset({"added", "removed", "modified", "renamed_from", "renamed_to", "unknown"}),
}


def public_git_diagnostic(value):
    """Allow only a closed, path-free vocabulary, including on durable result reads."""
    if (type(value) is not dict or not {"git_check_phase", "git_change_kind"} <= value.keys()
            or any(type(key) is not str or key not in _GIT_FIELDS or type(item) is not str
                   or item not in _GIT_FIELDS[key] for key, item in value.items())):
        return {}
    return value.copy()


def diagnostic(phase, error, guard=None):
    """Return only fixed vocabulary publicly. Paths belong in the sealed per-item review."""
    if guard is not None and guard.failure:
        return guard.failure
    reason = {
        "migration_git_review_evidence_changed": "signed_scope_changed",
        "migration_git_review_configuration_unavailable": "configuration_unavailable",
        "migration_git_review_change_monitor_limit": "watch_limit",
        "migration_git_review_change_monitor_overflow": "watch_overflow",
        "migration_git_review_administration": "git_administration",
        "migration_git_review_tracked": "tracked_copy",
        "migration_git_inventory_unavailable": "scope_unavailable",
        "migration_git_review_evidence_unavailable": "scope_unavailable",
    }.get(str(error), "watch_unavailable" if phase in ("watch_start", "change_detection") else "scope_unavailable")
    return {"git_check_phase": phase, "git_change_kind": reason}, None


def _ordinary_file_id(info):
    if (S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 1024):
        return info.st_dev, info.st_ino
    return None


class BatchGuard:
    def __init__(self, group, *, progress=None):
        self.failure = None
        self.watches = []
        self.retired = set()
        self.changed = False
        self.group = group
        roots = {group.project, *group.admins, *group.aliases.directory_stamps}
        # A project's regular directories are covered by one recursive handle.
        roots = sorted(roots, key=lambda p: len(p.parts))
        self.roots = set()
        for path in roots:
            if not any(path.is_relative_to(known) for known in self.roots):
                self.roots.add(path)
        if len(self.roots) > 512:
            raise ValueError("migration_git_review_change_monitor_limit")
        self.root_ids = {}
        for p in self.roots:
            info = p.lstat()
            self.root_ids[p] = info.st_dev, info.st_ino
        self.outside = self._outside_paths(group)
        self.environment = self._environment()
        self.journal = None
        from .operation_cancellation import ACTIVE
        active = ACTIVE.get()
        if active is not None and active[0].operation_kind == "object_storage_offload":
            path = active[0].journal_path
            info = path.lstat()
            if identity := _ordinary_file_id(info):
                self.journal = path, identity
        self.progress_log = None
        handle = getattr(progress, "_exclusive_log_handle", None)
        if handle is not None:
            path = Path(handle.name).absolute()
            # The CLI preserves an existing name by appending .1, .2 etc.
            log_name = path.with_suffix("") if path.suffix[1:].isdigit() else path
            identity = _ordinary_file_id(os.fstat(handle.fileno()))
            if (identity and identity == _ordinary_file_id(path.lstat()) and path.resolve(strict=True) == path
                    and self._kind(path) == "project_file" and not path.is_relative_to(group.source)
                    and path.name.lower() not in {".gitignore", ".gitmodules", ".gitattributes"}
                    and log_name.suffix.lower() in {".jsonl", ".ndjson", ".log", ".txt"}):
                self.progress_log = path, identity, handle

    def _kind(self, path):
        if path in self.configs:
            return "git_configuration"
        if ".git" in (part.lower() for part in path.parts) or any(path.is_relative_to(p) for p in self.group.admins):
            if path.name.lower() in ("index", "index.lock"):
                return "git_index"
            if path.name.lower() in ("head", "packed-refs") or "refs" in path.parts:
                return "git_reference"
            return "git_metadata"
        if path in self.group.aliases.bindings or not path.is_relative_to(self.group.project):
            return "alias_or_external"
        if path.is_relative_to(self.group.source):
            return "migration_source"
        return "project_file"

    def _stop(self, phase, kind, path=None, action=None):
        detail = {"git_check_phase": phase, "git_change_kind": kind}
        if action is not None:
            detail["git_event_action"] = {1: "added", 2: "removed", 3: "modified", 4: "renamed_from",
                                          5: "renamed_to"}.get(action, "unknown")
        self.failure = detail, path
        self.changed = True
        raise ValueError("migration_git_review_evidence_changed")

    def _outside_paths(self, group):
        paths = set()
        configs = set()
        for root in {group.project, *group.worktrees}:
            configs.update(_config_paths(root))
            paths.update(p / ".git" for p in (root, *root.parents))
        for parent in group.project.parents:
            paths.update(parent / name for name in ("HEAD", "refs", "objects", "gitdir", "commondir", "packed-refs"))
        for path, (chain, _) in group.aliases.bindings.items():
            paths.add(path.resolve(strict=True))
            paths.update(Path(hop[0]) for hop in chain)
        # Track outside marker/alias/config paths as named entries, including
        # currently missing entries. Nothing outside the scoped roots is walked.
        self.configs = configs
        outside = {(p, p in configs): _metadata(p, config=p in configs) for p in paths | configs
                   if not any(p.is_relative_to(r) for r in self.roots)}
        if len(outside) > 2048:
            raise ValueError("migration_git_review_change_monitor_limit")
        return outside

    @staticmethod
    def _environment():
        names = {"HOME", "USERPROFILE", "XDG_CONFIG_HOME", "PROGRAMDATA", "SYSTEMROOT", "PATH"}
        return {k: v for k, v in os.environ.items() if k.upper() in names or k.upper().startswith("GIT_")}

    def seal(self, group):
        fresh = self._outside_paths(group)
        if self.outside != fresh:
            for key in self.outside.keys() | fresh.keys():
                if key not in self.outside or key not in fresh or self.outside[key] != fresh[key]:
                    self._stop("watch_start", self._kind(key[0]), key[0])
        self.group = group
        self.check()

    def __enter__(self):
        api = _api()
        try:
            for root in self.roots:
                try:
                    self.watches.append(_Watch(api, root))
                except OSError:
                    self._stop("watch_start", "watch_unavailable", root)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        while self.watches:
            self.watches.pop().close()

    def check(self, candidate=None):
        if self.changed:
            raise ValueError("migration_git_review_evidence_changed")
        phase = "before_deletion" if candidate is not None else "change_detection"
        try:
            from .migration_project_evidence import _environment_supported
            _environment_supported()
            for root, identity in self.root_ids.items():
                info = root.lstat()
                if ((info.st_dev, info.st_ino) != identity or not S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & 1024 or root.resolve(strict=True) != root):
                    self._stop(phase, "watch_root_changed", root)
            events = 0
            for watch in self.watches:
                for action, path in watch.changes():
                    events += 1
                    if events > 4096:
                        raise ValueError("migration_git_review_change_monitor_overflow")
                    if action == 2 and (path == candidate or path in self.retired):
                        continue
                    if self.journal and path == self.journal[0]:
                        if action == 3 and _ordinary_file_id(path.lstat()) == self.journal[1]:
                            continue
                        self._stop(phase, "journal_changed", path, action)
                    if self.progress_log and path == self.progress_log[0]:
                        _, identity, handle = self.progress_log
                        if action == 3 and self._kind(path) == "project_file" and not handle.closed:
                            info = path.lstat()
                            if (identity == _ordinary_file_id(info) == _ordinary_file_id(os.fstat(handle.fileno()))
                                    and info.st_size == handle.tell()):
                                continue
                        self._stop(phase, "progress_log_changed", path, action)
                    if action == 3 and (stamp := self.group.aliases.project_stamps.get(path)):
                        # NTFS can report the ordinary parent's timestamp when a
                        # child name is removed. Individual child events are armed.
                        info = path.lstat()
                        if ((info.st_dev, info.st_ino) == stamp[0][:2] and S_ISDIR(info.st_mode)
                                and not getattr(info, "st_file_attributes", 0) & 1024):
                            continue
                    self._stop(phase, self._kind(path), path, action)
            if self._environment() != self.environment:
                self._stop(phase, "git_environment")
            for (path, config), stamp in self.outside.items():
                if _metadata(path, config=config) != stamp:
                    self._stop(phase, self._kind(path), path)
        except (ValueError, OSError, RuntimeError) as error:
            self.changed = True
            if not self.failure:
                self.failure = diagnostic(phase, error)
            raise
