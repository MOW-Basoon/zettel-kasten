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


class BatchGuard:
    def __init__(self, group):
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
            if (S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1
                    and not getattr(info, "st_file_attributes", 0) & 1024):
                self.journal = path, (info.st_dev, info.st_ino)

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
        if self.outside != self._outside_paths(group):
            raise ValueError("migration_git_review_evidence_changed")
        self.group = group
        self.check()

    def __enter__(self):
        api = _api()
        try:
            for root in self.roots:
                self.watches.append(_Watch(api, root))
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
        try:
            from .migration_project_evidence import _environment_supported
            _environment_supported()
            for root, identity in self.root_ids.items():
                info = root.lstat()
                if ((info.st_dev, info.st_ino) != identity or not S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & 1024 or root.resolve(strict=True) != root):
                    raise ValueError("migration_git_review_evidence_changed")
            events = 0
            for watch in self.watches:
                for action, path in watch.changes():
                    events += 1
                    if events > 4096:
                        raise ValueError("migration_git_review_change_monitor_overflow")
                    if action == 2 and (path == candidate or path in self.retired):
                        continue
                    if action == 3 and self.journal and path == self.journal[0]:
                        info = path.lstat()
                        if ((info.st_dev, info.st_ino) == self.journal[1] and S_ISREG(info.st_mode)
                                and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 1024):
                            continue  # The active operation appends progress to this bound file.
                    if action == 3 and (stamp := self.group.aliases.project_stamps.get(path)):
                        # NTFS can report the ordinary parent's timestamp when a
                        # child name is removed. Individual child events are armed.
                        info = path.lstat()
                        if ((info.st_dev, info.st_ino) == stamp[0][:2] and S_ISDIR(info.st_mode)
                                and not getattr(info, "st_file_attributes", 0) & 1024):
                            continue
                    raise ValueError("migration_git_review_evidence_changed")
            if self._environment() != self.environment or any(
                    _metadata(path, config=config) != stamp for (path, config), stamp in self.outside.items()):
                raise ValueError("migration_git_review_evidence_changed")
        except (ValueError, OSError, RuntimeError):
            self.changed = True
            raise
