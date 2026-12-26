"""Per-user, archive-authenticated migration controls and remote-open receipts."""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import tempfile
from ctypes import wintypes
from pathlib import Path

from . import activity_cleanup as activity
from . import archive_services as services
from . import object_storage_cleanup as cleanup
from . import object_storage_restore as restore
from .exact_operation_manifest import _read_plain_file

_MAX_CONTROL = 1024 * 1024
_PAIR_CONTROLS = {"paired-selection", "paired-intent", "paired-done", "paired-origin"}
_BATCH_CONTROLS = {"batch-selection", "batch-intent", "batch-done", "location-report"}
_STAGED_CONTROLS = {"staged-selection", "staged-approval", "staged-intent", "staged-done", "staged-result",
                    "staged-restored", "staged-operation", "staged-recovered"}
_ERROR = "migration_single_copy_control_unavailable"


def _local_state_root() -> Path:
    if os.name != "nt":
        raise ValueError(_ERROR)
    # CSIDL_LOCAL_APPDATA is an OS-known user folder, independent of shell overrides.
    buffer = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x001C, None, 0, buffer) or not buffer.value:
        raise ValueError(_ERROR)
    return Path(buffer.value)


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(raw, *, decrypt):
    block = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    input_blob, output_blob = _Blob(len(raw), block), _Blob()
    api = ctypes.windll.crypt32
    crypt = api.CryptUnprotectData if decrypt else api.CryptProtectData
    crypt.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                      ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    crypt.restype = wintypes.BOOL
    if not crypt(ctypes.byref(input_blob), None, None, None, None, 1, ctypes.byref(output_blob)):
        raise ValueError(_ERROR)
    try:
        return ctypes.string_at(output_blob.data, output_blob.size)
    finally:
        release = ctypes.windll.kernel32.LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(output_blob.data)


def _location(root, digest, name):
    namespace = "remote-open-receipts" if name in {"open-intent", "open-result"} else "single-copy-reviews"
    if name in _BATCH_CONTROLS:
        namespace = "batch-copy-reviews"
    if name in _PAIR_CONTROLS:
        namespace = "paired-copy-reviews"
    if name in _STAGED_CONTROLS:
        namespace = "staged-copy-reviews"
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or
            name not in {"selection", "intent", "done", "open-intent", "open-result"}
            | _BATCH_CONTROLS | _STAGED_CONTROLS | _PAIR_CONTROLS):
        raise ValueError(_ERROR)
    base = activity._safe_path(_local_state_root()).resolve(strict=True)
    archive_identity = hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve(strict=True))))).hexdigest()
    components = ("WOM", namespace, archive_identity, digest[7:])
    folder = base.joinpath(*components)
    return base, folder / (name + ".bin")


def location_report_refs(root, selection, progress=None):
    """Find private report locators, including pre-index releases. Never trust the locator as evidence."""
    import stat
    from .operation_cancellation import checkpoint
    from .operation_control import MAX_RESULT_SCAN_BYTES, MAX_RESULT_SCAN_ENTRIES

    base, existing = _location(root, selection, "batch-selection")
    directory = existing.parent.parent
    if progress:
        progress("migration-report-search", "start looking for a matching private cleanup result", 0, None)
    with services._activity_group_bound_directory_chain(base, directory), os.scandir(directory) as entries:
        found = scanned_bytes = 0
        for index, entry in enumerate(entries, 1):
            if index > 100_000:
                raise ValueError(_ERROR)
            if index % 250 == 0:
                checkpoint()
                if progress:
                    progress("migration-report-search", f"checked {index} private record folders", index, None)
            if not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                continue
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                continue
            try:
                report = (Path(entry.path) / "location-report.bin").lstat()
            except FileNotFoundError:
                continue
            # Registration observation pages share this namespace. Several
            # large batches can legitimately leave hundreds of those pages.
            found += 1
            scanned_bytes += report.st_size
            if found > MAX_RESULT_SCAN_ENTRIES or scanned_bytes > MAX_RESULT_SCAN_BYTES:
                raise ValueError(_ERROR)
            yield "sha256:" + entry.name


@contextmanager
def batch_receipt_reader(root, parent):
    """Hold the common private directory chain once during a synchronous reconciliation.

    Each receipt still binds its own directory, reads the current encrypted
    bytes, and verifies their MAC. No receipt or filesystem state is cached.
    """
    base, selection = _location(root, parent, "batch-selection")
    directory = selection.parent.parent

    def read_one(digest, name):
        if name not in {"batch-done", "batch-intent"} or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(_ERROR)
        path = directory / digest[7:] / (name + ".bin")
        return _read_control(root, digest, name, directory, path, optional=True, key_provider=None)

    with services._activity_group_bound_directory_chain(base, directory):
        yield read_one


def read(root, digest, name, *, optional=False, key_provider=None):
    if optional and os.name != "nt":
        return None
    base, path = _location(root, digest, name)
    return _read_control(root, digest, name, base, path, optional=optional, key_provider=key_provider)


def _read_control(root, digest, name, base, path, *, optional, key_provider):
    try:
        path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError(_ERROR) from None
    try:
        with services._activity_group_bound_directory_chain(base, path.parent):
            raw = _read_plain_file(path, max_bytes=_limit(name), heartbeat=lambda: None)
        envelope = json.loads(_crypt(raw, decrypt=True))
        document = envelope["document"]
        if (not isinstance(document, dict) or envelope["name"] != name or envelope["selection"] != digest or
                not hmac.compare_digest(envelope["mac"], cleanup._mac(root, [digest, name, document], key_provider))):
            raise ValueError(_ERROR)
    except (KeyError, TypeError, OSError, RuntimeError, ValueError):
        raise ValueError(_ERROR) from None
    return document


def save(root, digest, name, document, *, outside=None, key_provider=None):
    base, path = _location(root, digest, name)
    if name == "selection":
        outside = Path(document["inventory"]["single_copy_evidence"]["project"])
    if name == "batch-selection":
        outside = Path(document["inventory"]["batch_git_evidence"]["project"])
    if name in _PAIR_CONTROLS and (outside is None or path.is_relative_to(root.resolve(strict=True))):
        raise ValueError(_ERROR)
    if name in {"open-intent", "open-result"} and outside is None:
        raise ValueError(_ERROR)
    if outside is not None and path.is_relative_to(outside):
        raise ValueError(_ERROR)
    with services._activity_group_bound_directory_chain(base, path.parent, create=True):
        _save_bound(root, digest, name, document, path, key_provider)


def _limit(name):
    # A sealed bulk selection contains many physical files. Per-file journals
    # and the original single-copy controls retain their small read limit.
    bulk = {"paired-selection", "batch-selection", "location-report", "staged-selection", "staged-result"}
    return cleanup.MAX_DOCUMENT + _MAX_CONTROL if name in bulk else _MAX_CONTROL


def _save_bound(root, digest, name, document, path, key_provider):
    existing = read(root, digest, name, optional=True, key_provider=key_provider)
    if existing is None:
        sealed = _crypt(activity.encoded({"document": document, "name": name, "selection": digest,
                         "mac": cleanup._mac(root, [digest, name, document], key_provider)}), decrypt=False)
        if len(sealed) > _limit(name):
            raise ValueError(_ERROR)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".sealed-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(sealed)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                restore._atomic_move_file_no_replace(Path(temporary), path)
            except FileExistsError:
                pass
        finally:
            Path(temporary).unlink(missing_ok=True)
        existing = read(root, digest, name, key_provider=key_provider)
    if existing != document:
        raise ValueError(_ERROR)
