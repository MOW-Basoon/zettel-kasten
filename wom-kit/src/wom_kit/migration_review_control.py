"""Per-user, archive-authenticated controls for independent single-copy review."""
from __future__ import annotations

import ctypes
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
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or
            name not in {"selection", "intent", "done"}):
        raise ValueError(_ERROR)
    base = activity._safe_path(_local_state_root()).resolve(strict=True)
    archive_identity = hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve(strict=True))))).hexdigest()
    components = ("WOM", "single-copy-reviews", archive_identity, digest[7:])
    folder = base.joinpath(*components)
    return base, folder / (name + ".bin")


def read(root, digest, name, *, optional=False):
    if optional and os.name != "nt":
        return None
    base, path = _location(root, digest, name)
    try:
        path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError(_ERROR) from None
    try:
        with services._activity_group_bound_directory_chain(base, path.parent):
            raw = _read_plain_file(path, max_bytes=_MAX_CONTROL, heartbeat=lambda: None)
        envelope = json.loads(_crypt(raw, decrypt=True))
        document = envelope["document"]
        if (not isinstance(document, dict) or envelope["name"] != name or envelope["selection"] != digest or
                not hmac.compare_digest(envelope["mac"], cleanup._mac(root, [digest, name, document]))):
            raise ValueError(_ERROR)
    except (KeyError, TypeError, OSError, RuntimeError, ValueError):
        raise ValueError(_ERROR) from None
    return document


def save(root, digest, name, document):
    base, path = _location(root, digest, name)
    if name == "selection":
        project = Path(document["inventory"]["single_copy_evidence"]["project"])
        if path.is_relative_to(project):
            raise ValueError(_ERROR)
    with services._activity_group_bound_directory_chain(base, path.parent, create=True):
        _save_bound(root, digest, name, document, path)


def _save_bound(root, digest, name, document, path):
    existing = read(root, digest, name, optional=True)
    if existing is None:
        sealed = _crypt(activity.encoded({"document": document, "name": name, "selection": digest,
                         "mac": cleanup._mac(root, [digest, name, document])}), decrypt=False)
        if len(sealed) > _MAX_CONTROL:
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
        existing = read(root, digest, name)
    if existing != document:
        raise ValueError(_ERROR)
