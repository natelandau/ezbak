"""Compare paths the way the filesystem sees them, across symlinks, bind mounts, and aliases.

Containers often mount one host directory at several paths, so two different-looking paths
can name the same directory. The guards that keep sources and restores away from storage use
this module to catch that overlap.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

# The Linux mount table: each line names a mount's device, the directory of that device's
# filesystem it exposes, and where it is mounted. Other platforms have no such file.
_MOUNTINFO_PATH = Path("/proc/self/mountinfo")
_MOUNTINFO_MIN_FIELDS = 5
# The kernel writes a space, tab, newline, or backslash in a mount path as a 3-digit octal escape.
_MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class Mount:
    """One mount table entry: which directory of which filesystem appears at a mount point."""

    device: str
    root: Path
    mount_point: Path


@dataclass(frozen=True)
class _FilesystemLocation:
    """Where a path lives inside its filesystem, independent of the mount used to reach it."""

    device: str
    path: Path


def _unescape_mount_path(field: str) -> Path:
    """Decode a mount table path so it compares equal to the same path from the filesystem.

    Returns:
        Path: The decoded path.
    """
    return Path(_MOUNTINFO_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), field))


def read_mount_table() -> list[Mount]:
    """Read the mount table so the storage guard can see two mounts of one directory.

    Returns:
        list[Mount]: Every mount in table order, or an empty list where there is no mount table.
    """
    try:
        raw = _MOUNTINFO_PATH.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.debug(f"Cannot read mount table '{_MOUNTINFO_PATH}'; comparing paths only: {e}")
        return []

    # fsdecode matches how Path decodes non-UTF-8 names, so those paths still compare equal.
    rows = (line.split(" ") for line in os.fsdecode(raw).splitlines())
    return [
        Mount(
            device=fields[2],
            root=_unescape_mount_path(fields[3]),
            mount_point=_unescape_mount_path(fields[4]),
        )
        for fields in rows
        if len(fields) >= _MOUNTINFO_MIN_FIELDS
    ]


def _filesystem_location(path: Path, mounts: list[Mount]) -> _FilesystemLocation | None:
    """Find the device and in-filesystem path behind a resolved `path`.

    Returns:
        _FilesystemLocation | None: The location, or None when no mount holds `path`.
    """
    holders = [mount for mount in mounts if path.is_relative_to(mount.mount_point)]
    if not holders:
        return None
    # The deepest mount point holds the path. Of mounts stacked on one point, the last is
    # the visible one, and max() over the reversed list keeps the last of equal depth.
    holder = max(reversed(holders), key=lambda mount: len(mount.mount_point.parts))
    return _FilesystemLocation(
        device=holder.device, path=holder.root / path.relative_to(holder.mount_point)
    )


def is_within(*, inner: Path, outer: Path, mounts: list[Mount]) -> bool:
    """Check whether `inner` is `outer` or lies inside it, so a guard can refuse an overlap.

    Pass resolved paths. `resolve()` collapses symlinks and '..' but not bind mounts, so two distinct
    mount points can alias the same directory (common in containers). Fall back to
    comparing device+inode of `inner` and each of its ancestors against `outer`, which
    catches `outer` aliasing `inner` or one of its ancestors. A path that cannot be
    stat'd is skipped rather than treated as a match, to avoid a false rejection.
    Last, compare where each path lives inside its filesystem, which catches `inner`
    mounted on its own while `outer` is a mount of a directory above it.

    Args:
        inner (Path): The path that may lie inside `outer`.
        outer (Path): The path that may contain `inner`.
        mounts (list[Mount]): The mount table from `read_mount_table`.

    Returns:
        bool: True if `inner` is `outer` or lies inside it.
    """
    if inner.is_relative_to(outer):
        return True
    for candidate in (inner, *inner.parents):
        try:
            if candidate.samefile(outer):
                return True
        except OSError:
            continue
    inner_location = _filesystem_location(inner, mounts)
    outer_location = _filesystem_location(outer, mounts)
    return (
        inner_location is not None
        and outer_location is not None
        and inner_location.device == outer_location.device
        and inner_location.path.is_relative_to(outer_location.path)
    )
