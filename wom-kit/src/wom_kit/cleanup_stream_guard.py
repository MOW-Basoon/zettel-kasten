"""Read-only Windows stream preflight for copies whose recovery covers only the body.

The final handle-bound delete must still check streams before and after disposition.
This early check neither opens named streams nor returns names, contents or paths.
"""
from __future__ import annotations

import os
from pathlib import Path
import stat

from . import legacy_cleanup_bound_delete as bound


ZONE = "windows_zone_identifier_requires_preservation"
NAMED = "windows_alternate_streams_require_preservation"
UNKNOWN = "windows_stream_inventory_unavailable"
MIXED = "zone_identifier_with_other_streams"


def stream_hold_reason(path: Path | str, *, distinguish_mixed: bool = False) -> str | None:
    """Return a local deletion hold. This must never restrict remote verification."""
    if os.name != "nt":
        return None
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or any(":" in p for p in path.parts[1:]):
        return UNKNOWN
    try:
        # Request attributes only, even if another application is reading the
        # file without delete sharing. A lock is distinct from missing ADS proof.
        api = bound._windows_api()
        with bound._activity_group_bound_directory_chain(Path(path.anchor), path.parent):
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or bound._is_reparse(before):
                return UNKNOWN
            share_all = api.FILE_SHARE_READ | 2 | 4  # FILE_SHARE_WRITE | FILE_SHARE_DELETE
            handle = api.create_file(
                bound._windows_extended_path(path), api.FILE_READ_ATTRIBUTES, share_all,
                None, api.OPEN_EXISTING, api.FILE_FLAG_OPEN_REPARSE_POINT, None,
            )
            handle = handle if isinstance(handle, int) else getattr(handle, "value", None)
            if handle in {None, api.invalid_handle}:
                return UNKNOWN
            try:
                info = api.query(handle)
                if (info.attributes & (api.FILE_ATTRIBUTE_DIRECTORY | api.FILE_ATTRIBUTE_REPARSE_POINT)
                        or info.volume_serial != bound._windows_volume_serial_from_stat_device(before.st_dev)
                        or not info.file_index or info.file_index != before.st_ino):
                    return UNKNOWN
                names = bound._windows_stream_names(handle, directory=False)
                if not os.path.samestat(before, path.lstat()) or info != api.query(handle):
                    return UNKNOWN
            finally:
                bound._windows_close(handle)
    except (OSError, ValueError):
        return UNKNOWN
    if names == ("::$DATA",):
        return None
    if names.count("::$DATA") != 1:
        return UNKNOWN
    if any(n.casefold() == ":zone.identifier:$data" for n in names):
        if len(names) == 2:
            return ZONE
        if distinguish_mixed:
            return MIXED
    return NAMED
