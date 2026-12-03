"""Core EZBak class: create, list, prune, and restore backups."""

from __future__ import annotations

import gzip
import hashlib
import os
import posixpath
import re
import shutil
import sys
import tarfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import IO, TYPE_CHECKING, Any, Literal, NoReturn, assert_never, cast

from loguru import logger
from nclutils.utils import new_uid
from pydantic import ValidationError
from whenever import PlainDateTime

from ezbak.checksums import HashingReader, HashingWriter
from ezbak.config import BackupConfig
from ezbak.constants import (
    COPY_CHUNK_SIZE,
    COPY_FSYNC_INTERVAL,
    DEFAULT_DATE_PATTERN,
    RESTORE_DATE_REGEX,
    RESTORE_POPULATED_IGNORE_FILENAMES,
    UTC_SUFFIX,
    RestoreOutcome,
    StorageType,
)
from ezbak.exceptions import (
    BackendNotFoundError,
    BackupFailedError,
    ConfigurationError,
    RestoreFailedError,
    SqliteSnapshotError,
    StorageDeleteError,
    StorageInitError,
    StorageReadError,
    StorageWriteError,
)
from ezbak.filters import (
    chown_files,
    compile_filter_patterns,
    passes_filters,
)
from ezbak.logging import escape_control_chars, instantiate_logger, log_validation_errors
from ezbak.naming import backup_name_prefix, new_staging_filename, resolve_timestamp
from ezbak.no_follow import open_regular_file
from ezbak.sources import (
    SourceHandle,
    add_directory_contents,
    add_regular_file,
    delete_source_contents,
    open_source,
)
from ezbak.sqlite import (
    SQLITE_SIDECAR_SUFFIXES,
    SqliteSnapshot,
    expand_sqlite_paths,
    is_sqlite_database,
    is_sqlite_sidecar,
    sidecar_paths,
    snapshot_databases,
)
from ezbak.storage import LocalBackend, S3Backend, StorageBackend
from ezbak.storage.aws import AWSService

if TYPE_CHECKING:
    from collections.abc import Callable

    from ezbak.backup import Backup, StorageLocation

PeriodUnit = Literal["years", "months", "days", "hours", "minutes", "seconds"]

# Prefix for the temporary staging dir created inside a restore target. Shared by
# the dir creation and the orphan-reaping glob so the two never drift apart.
_STAGING_PREFIX = ".ezbak-restore-"
# Written into the restore path before the commit and removed once the commit succeeds, so a
# restore that finds it knows the last commit stopped partway. It carries the staging prefix so
# the populated check ignores it and no archive member can take its name.
INCOMPLETE_RESTORE_MARKER = f"{_STAGING_PREFIX}incomplete"
# Warning logged, followed by the restore path, when a restore finds INCOMPLETE_RESTORE_MARKER.
INCOMPLETE_RESTORE_WARNING = "A previous restore did not finish"
# Line in the marker that records the unfinished restore emptied the restore path first, so a
# redo repeats it instead of leaving behind files that restore had not yet deleted.
_MARKER_CLEAN_LINE = "clean_before_restore: true"
# The marker holds a sentence and at most one mode line; reading more guards against a planted file.
_MARKER_READ_LIMIT = 4096
# Warning logged, followed by the member name, for an archive member that restore leaves out
# because its top-level name starts with the staging prefix.
SKIPPED_RESERVED_MEMBER_WARNING = "Skip restore of archive member with a name reserved for ezbak"

# tarfile stops reading at the end-of-archive marker, which leaves only the compressed
# record padding and the 8-byte gzip trailer unread in an archive ezbak wrote.
_MAX_TRAILING_ARCHIVE_BYTES = 1024 * 1024

# gzip raises EOFError, which is neither a TarError nor an OSError, for a truncated stream
_ARCHIVE_READ_ERRORS = (tarfile.TarError, OSError, EOFError)

# The first release on each Python line with the fixes for CVE-2025-4517, CVE-2025-4330,
# and CVE-2025-4138, which bypass the "data" extraction filter that restores rely on.
# Python 3.14 shipped with them.
_MIN_PATCHED_PYTHON: dict[tuple[int, int], tuple[int, int, int]] = {
    (3, 11): (3, 11, 13),
    (3, 12): (3, 12, 11),
    (3, 13): (3, 13, 4),
}

# The Linux mount table: each line names a mount's device, the directory of that device's
# filesystem it exposes, and where it is mounted. Other platforms have no such file.
_MOUNTINFO_PATH = Path("/proc/self/mountinfo")
_MOUNTINFO_MIN_FIELDS = 5
# The kernel writes a space, tab, newline, or backslash in a mount path as a 3-digit octal escape.
_MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")


def ezbak(**kwargs: Any) -> EZBak:  # ruff:ignore[any-type]
    """Build an ``EZBak`` from keyword options without importing ``BackupConfig``.

    Convenience for quick scripts. Validates via ``BackupConfig`` and returns a ready core. Prefer ``EZBak(BackupConfig(...))`` when you want an explicit, reusable config object.

    Returns:
        EZBak: A configured backup core.

    Raises:
        ValidationError: If provided settings are invalid.
    """
    try:
        config = BackupConfig(**kwargs)
    except ValidationError as e:
        log_validation_errors(e)
        raise

    return EZBak(config)


def _remove_path(path: Path) -> None:
    """Remove `path` if present, whether file, symlink, or directory, without following symlinks.

    A symlink is unlinked rather than followed, so its target is never touched.
    Absent paths are a no-op.
    """
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _remove_staged_path(path: Path) -> None:
    """Remove a staged archive or snapshot directory, logging instead of raising on failure.

    Staging lives in a temp directory that lasts as long as the EZBak instance, so anything
    left there outlives the run. A failed removal is logged rather than raised so it never
    replaces the run's own outcome.
    """
    try:
        _remove_path(path)
    except OSError as e:
        logger.warning(f"Failed to remove staged path {path}: {e}")
        # rmtree stops at the first error, so sweep again to drop every entry still removable
        shutil.rmtree(path, ignore_errors=True)


def _fail_restore(msg: str, cause: Exception | None = None) -> NoReturn:
    """Log `msg` at error level and raise RestoreFailedError, chaining `cause` when given.

    Centralizes the log-then-raise the restore flow repeats at each failure point.

    Raises:
        RestoreFailedError: Always.
    """
    logger.error(msg)
    if cause is None:
        raise RestoreFailedError(msg)
    raise RestoreFailedError(msg) from cause


def _expected_checksum(backend: StorageBackend, backup: Backup) -> str | None:
    """Return the sidecar digest to verify a restore against, or None to skip it.

    A missing or unreadable sidecar degrades to a warning rather than aborting,
    since checksums are an added safeguard, not a hard requirement for restoring
    an existing backup.
    """
    expected = backend.get_checksum(backup)
    if expected is None:
        logger.warning(
            f"No checksum sidecar for '{backup.logging_name}'; restoring without integrity verification"
        )
        return None
    logger.trace(f"Expected checksum for '{backup.logging_name}': {expected}")
    return expected


class _FsyncTarFile(tarfile.TarFile):
    """TarFile that fsyncs periodically while writing large extracted members.

    NFS restore targets flush each file's dirty pages at close, but a single member
    larger than the container's memory limit dirties its full size before close and
    gets the extraction OOM-killed (NFS has no per-cgroup writeback accounting, so
    the kernel never starts writeback early). Interval-based fsync inside the write
    bounds the dirty footprint; small members never fsync, so restores of many
    small files pay no extra cost.
    """

    chunk_size = COPY_CHUNK_SIZE
    fsync_interval = COPY_FSYNC_INTERVAL

    def makefile(
        self,
        tarinfo: tarfile.TarInfo,
        targetpath: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> None:
        """Write a regular member to `targetpath`, fsyncing every `fsync_interval` bytes.

        Mirrors the stock implementation (same forward-only seek, so the non-seekable
        checksum reader keeps working) apart from the periodic flush.

        Args:
            tarinfo (tarfile.TarInfo): The member being extracted.
            targetpath (str | bytes | os.PathLike): Filesystem path to write the member to.

        Raises:
            tarfile.ReadError: If the member is sparse, which this writer cannot lay out, or
                the archive ends before the member's declared size.
        """
        if tarinfo.sparse is not None:
            # Not ExtractError: tarfile's default errorlevel skips the member on that silently
            msg = f"Sparse member is not supported: {escape_control_chars(tarinfo.name)}"
            raise tarfile.ReadError(msg)
        source = self.fileobj
        source.seek(tarinfo.offset_data)
        remaining = tarinfo.size
        with open(targetpath, "wb") as target:  # ruff:ignore[builtin-open] - bytes paths, like stock makefile
            unsynced = 0
            while remaining > 0:
                chunk = source.read(min(self.chunk_size, remaining))
                if not chunk:
                    msg = "unexpected end of data"
                    raise tarfile.ReadError(msg)
                target.write(chunk)
                remaining -= len(chunk)
                unsynced += len(chunk)
                if unsynced >= self.fsync_interval:
                    target.flush()
                    os.fsync(target.fileno())
                    unsynced = 0


@dataclass(frozen=True)
class _FreeCapacity:
    """Free space and inodes on a filesystem, as available to this process."""

    free_bytes: int
    free_inodes: int | None  # None when the filesystem does not report an inode count


def _free_capacity(path: Path) -> _FreeCapacity:
    """Measure how much a restore into `path` can write before the filesystem fills.

    Args:
        path (Path): A directory on the filesystem to measure.

    Returns:
        _FreeCapacity: The bytes and inodes this process can still allocate there.
    """
    stats = os.statvfs(path)
    # root may also use the blocks and inodes the filesystem reserves for it
    is_root = os.geteuid() == 0
    free_blocks = stats.f_bfree if is_root else stats.f_bavail
    free_inodes = stats.f_ffree if is_root else stats.f_favail
    return _FreeCapacity(
        free_bytes=free_blocks * stats.f_frsize,
        free_inodes=free_inodes if stats.f_files else None,
    )


def _is_reserved_member_name(name: str) -> bool:
    """Return True if an archive member's top-level name starts with the restore staging prefix.

    Returns:
        bool: True for a member that must not be restored.
    """
    # The substring test keeps path normalizing off nearly every member.
    if _STAGING_PREFIX not in name:
        return False
    # normpath, unlike pathlib, collapses "a/../", so such a name cannot reach the top level
    # unchecked.
    return posixpath.normpath(name).split("/")[0].startswith(_STAGING_PREFIX)


class _RestoreMemberFilter:
    """Extraction filter that applies the "data" filter and stops once the restore cannot fit.

    A restore stages the whole archive before committing it, so an archive whose files
    need more than the free space or inodes measured at the start can never succeed.
    Stopping at the first member past either limit fails the restore before the
    filesystem fills, instead of filling it and failing with ENOSPC.
    """

    def __init__(self, *, capacity: _FreeCapacity, restore_path: Path) -> None:
        self._capacity = capacity
        self._restore_path = restore_path
        self._needed_bytes = 0
        self._needed_inodes = 0
        self._counted_directories: set[str] = set()

    def __call__(self, member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo | None:
        """Filter one archive member, skipping special files and reserved names instead of failing.

        An archive can hold a FIFO or device node, which the "data" filter refuses
        outright. Skipping the member keeps one file that holds no data from failing the
        whole restore. A top-level member named with the staging prefix is skipped too:
        the populated check would ignore it and a later orphan reap would delete it. Such
        a name only reaches an archive when ezbak's own leftovers in a source were backed
        up, so it is left out rather than failing the restore.

        Fails through `_fail_restore` rather than a tarfile error, so the checksum path
        does not read the rest of a possibly huge archive just to verify a restore that
        cannot succeed whatever its digest.

        Args:
            member (tarfile.TarInfo): The archive member about to be extracted.
            dest_path (str): The extraction destination.

        Returns:
            tarfile.TarInfo | None: The filtered member, or None to skip it.
        """
        if member.sparse is not None:
            _fail_restore(
                f"Archive holds a sparse file, which ezbak never writes: {escape_control_chars(member.name)}"
            )
        try:
            filtered = tarfile.data_filter(member=member, dest_path=dest_path)
        except tarfile.SpecialFileError:
            logger.warning(f"Skip restore of special file: {escape_control_chars(member.name)}")
            return None
        if _is_reserved_member_name(filtered.name):
            logger.warning(
                f"{SKIPPED_RESERVED_MEMBER_WARNING}: {escape_control_chars(member.name)}"
            )
            return None

        if filtered.isdir():
            # extractall filters every directory a second time, after extracting, to set
            # its attributes, so count each directory's inode only once
            if filtered.name in self._counted_directories:
                return filtered
            self._counted_directories.add(filtered.name)
        if filtered.isreg():
            self._needed_bytes += filtered.size
        if not filtered.islnk():
            self._needed_inodes += 1
        capacity = self._capacity
        if self._needed_bytes > capacity.free_bytes:
            _fail_restore(
                f"Backup does not fit in '{self._restore_path}': its files need at least "
                f"{self._needed_bytes} bytes and the filesystem has {capacity.free_bytes} bytes free"
            )
        if capacity.free_inodes is not None and self._needed_inodes > capacity.free_inodes:
            _fail_restore(
                f"Backup does not fit in '{self._restore_path}': it holds at least "
                f"{self._needed_inodes} entries and the filesystem has {capacity.free_inodes} inodes free"
            )
        return filtered


def _extract_all(*, archive: tarfile.TarFile, staging: Path) -> None:
    """Extract every member into staging, so a broken archive fails as a TarError or OSError.

    tarfile raises a bare KeyError for a hard link whose target member is not in the
    archive. Translating it lets the callers' TarError handling turn it into a failed
    restore instead of an unhandled exception that skips the failure alert.

    Args:
        archive (tarfile.TarFile): The archive opened for reading.
        staging (Path): The directory to extract into.

    Raises:
        tarfile.ExtractError: If a hard link member names a target the archive lacks.
    """
    member_filter = _RestoreMemberFilter(
        capacity=_free_capacity(staging), restore_path=staging.parent
    )
    try:
        # The filter wraps tarfile.data_filter, which ruff only recognizes as the "data" literal
        archive.extractall(  # ruff:ignore[tarfile-unsafe-members]
            path=staging, filter=member_filter
        )
    except KeyError as e:
        # str() of a KeyError is the repr of its argument, so read the argument directly.
        detail = e.args[0] if e.args else e
        msg = f"Archive holds a hard link to a member it does not contain: {escape_control_chars(str(detail))}"
        raise tarfile.ExtractError(msg) from e
    # getmembers() is cached by extractall, so this is not a re-read.
    logger.trace(f"Extracted {len(archive.getmembers())} entries to staging dir '{staging}'")


def _extract_archive(
    *, tarfile_path: Path, staging: Path, expected_checksum: str | None, backup_name: str
) -> None:
    """Extract an archive into staging, verifying its checksum in the same read pass.

    When a checksum is expected, hash the compressed archive as tarfile reads it,
    rather than in a separate pre-extract read, and compare after extraction but
    before the caller commits staging into the live destination. A corrupt archive
    is caught without touching live data and without a second full read of a
    multi-gigabyte file (that re-read was OOM-killing the container). A digest
    mismatch aborts via `_fail_restore`, which logs and raises RestoreFailedError.
    """
    if expected_checksum is None:
        with open_regular_file(tarfile_path) as raw, _FsyncTarFile.open(fileobj=raw) as archive:
            _extract_all(archive=archive, staging=staging)
        return

    hasher = hashlib.sha256()
    extract_error: Exception | None = None
    with open_regular_file(tarfile_path) as raw:
        reader = HashingReader(fileobj=raw, hasher=hasher)
        try:
            # Explicit "r:gz" (not auto-detect "r") reads the stream forward-only, so
            # the non-seekable HashingReader sees every compressed byte exactly once.
            with _FsyncTarFile.open(fileobj=cast("IO[bytes]", reader), mode="r:gz") as archive:
                _extract_all(archive=archive, staging=staging)
        except _ARCHIVE_READ_ERRORS as e:
            extract_error = e
        # Drain whatever tarfile left unread so the digest spans the whole file:
        # the gzip trailer on success, or everything past a corrupt header on failure.
        drained = reader.drain(
            max_bytes=_MAX_TRAILING_ARCHIVE_BYTES if extract_error is None else None
        )
        if not drained:
            _fail_restore(
                f"Archive '{escape_control_chars(backup_name)}' holds more than "
                f"{_MAX_TRAILING_ARCHIVE_BYTES} bytes past its end: archive is corrupt, "
                f"refusing to restore"
            )

    actual = hasher.hexdigest()
    logger.trace(f"Computed checksum of '{tarfile_path.name}': {actual}")
    if actual != expected_checksum:
        _fail_restore(
            f"Checksum mismatch for '{backup_name}': archive is corrupt, refusing to "
            f"restore (expected {expected_checksum}, got {actual})"
        )
    if extract_error is not None:
        # The digest matched, so the archive is intact and the failure is a real
        # extraction problem (e.g. no space in staging). Re-raise for the caller.
        raise extract_error
    logger.debug(f"Checksum verified for '{escape_control_chars(backup_name)}'")


def _assert_patched_tarfile_filter() -> None:
    """Refuse to restore on a Python whose tarfile "data" filter can be bypassed.

    Raises:
        ConfigurationError: If the running Python predates its line's filter fixes.
    """
    running = sys.version_info[:3]
    required = _MIN_PATCHED_PYTHON.get(sys.version_info[:2])
    if required is not None and running < required:
        running_text = ".".join(str(part) for part in running)
        required_text = ".".join(str(part) for part in required)
        msg = (
            f"Restore requires Python {required_text} or later, but this is Python "
            f"{running_text}, whose tarfile extraction filter has known bypasses"
        )
        raise ConfigurationError(msg)


@dataclass(frozen=True)
class _Mount:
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


def _read_mount_table() -> list[_Mount]:
    """Read the mount table so the storage guard can see two mounts of one directory.

    Returns:
        list[_Mount]: Every mount in table order, or an empty list where there is no mount table.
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
        _Mount(
            device=fields[2],
            root=_unescape_mount_path(fields[3]),
            mount_point=_unescape_mount_path(fields[4]),
        )
        for fields in rows
        if len(fields) >= _MOUNTINFO_MIN_FIELDS
    ]


def _filesystem_location(path: Path, mounts: list[_Mount]) -> _FilesystemLocation | None:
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


def _is_within(inner: Path, outer: Path, mounts: list[_Mount]) -> bool:
    """Return True if `inner` is `outer` or is nested inside it.

    `resolve()` collapses symlinks and '..' but not bind mounts, so two distinct
    mount points can alias the same directory (common in containers). Fall back to
    comparing device+inode of `inner` and each of its ancestors against `outer`, which
    catches `outer` aliasing `inner` or one of its ancestors. A path that cannot be
    stat'd is skipped rather than treated as a match, to avoid a false rejection.
    Last, compare where each path lives inside its filesystem, which catches `inner`
    mounted on its own while `outer` is a mount of a directory above it.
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


def _assert_restore_path_clear_of_storage(dest: Path, storage_paths: list[Path] | None) -> None:
    """Reject a restore target that is or contains a local storage location.

    `dest` must already be resolved, so the guard checks the same directory every later
    restore step writes to.

    A clean restore empties `dest`, which destroys any backup archives at or below it.
    An overlay restore is no safer: an archive member named after the storage dir
    replaces it, and a backup whose source held the storage dir puts pruned archives
    and their sidecars back. Restoring into a subdirectory of a storage dir is fine,
    because the index only reads the top level of a storage location. The overlap
    test reads device+inode and the mount table, so two container mounts that alias the
    same host directory, or a directory and one inside it, are caught even though their
    paths differ.

    Raises:
        ConfigurationError: If `dest` is or contains a storage location.
    """
    if not storage_paths:
        return
    mounts = _read_mount_table()
    for storage_path in storage_paths:
        storage_resolved = Path(storage_path).expanduser().resolve()
        if _is_within(inner=storage_resolved, outer=dest, mounts=mounts):
            msg = (
                f"Restore path '{dest}' is or contains storage location "
                f"'{storage_resolved}'; restoring there could delete or overwrite the backups. "
                f"Choose a restore path that does not contain a storage location."
            )
            raise ConfigurationError(msg)


def _is_restore_target_populated(dest: Path) -> bool:
    """Return True if `dest` holds real data, ignoring benign noise and ezbak staging dirs.

    Lets the skip_restore_if_populated guard treat an orchestrator-provisioned volume
    (which ships lost+found) or a target littered with a hard-killed restore's staging dir
    as empty, so only genuine application data blocks a restore.
    """
    try:
        for entry in dest.iterdir():
            if entry.name in RESTORE_POPULATED_IGNORE_FILENAMES:
                continue
            if entry.name.startswith(_STAGING_PREFIX):
                continue
            return True
    except OSError as e:
        _fail_restore(f"Failed to inspect restore target '{dest}': {e}", e)
    return False


def _reap_orphaned_staging(destination: Path) -> None:
    """Remove staging dirs left inside `destination` by an earlier restore that did not finish.

    Never call it while the incomplete-restore marker is present and the commit has not yet
    succeeded: a failed commit's staging dir holds the restored files that commit had not yet
    moved, and nothing else does. Reaping is best effort, so a failure only logs a warning and
    never fails a restore whose commit already succeeded.
    """
    try:
        stale_dirs = list(destination.glob(f"{_STAGING_PREFIX}*"))
    except OSError as e:
        logger.warning(f"Failed to list orphaned staging dirs in '{destination}': {e}")
        return

    for stale in stale_dirs:
        if stale.is_dir() and not stale.is_symlink():
            logger.debug(f"Removing orphaned restore staging dir: {stale}")
            try:
                shutil.rmtree(stale)
            except OSError as e:
                logger.warning(f"Failed to remove orphaned staging dir '{stale}': {e}")


def _has_incomplete_restore_marker(destination: Path) -> bool:
    """Return True if a previous restore into `destination` stopped partway through its commit.

    An unreadable restore path aborts (via `_fail_restore`) rather than being read as no marker.
    """
    marker = destination / INCOMPLETE_RESTORE_MARKER
    try:
        marker.lstat()
    except FileNotFoundError:
        return False
    except OSError as e:
        _fail_restore(f"Failed to check for an incomplete restore marker at '{marker}': {e}", e)
    return True


def _refuse_symlinked_restore_path(destination: Path) -> None:
    """Fail the restore if the resolved restore path has since been replaced by a symlink.

    restore_backup resolves the configured path once, so a symlink the operator configured is
    already followed. A symlink found here appeared afterward, and writing through it would put
    the restored files, or a clean restore's deletions, in another directory. Aborts via
    `_fail_restore`.
    """
    if destination.is_symlink():
        _fail_restore(
            f"Restore path '{destination}' was replaced by a symlink during the restore; "
            f"refusing to write through it"
        )


def _mark_restore_incomplete(destination: Path, *, clean: bool) -> None:
    """Write the incomplete-restore marker just before the commit starts changing `destination`.

    A commit that fails, or a process killed mid-commit, leaves the marker behind, so the next
    restore knows the restore path is partly restored and whether to redo it as a clean
    restore. Aborts via `_fail_restore` when the marker cannot be written; the restore path is
    still untouched at that point.

    Args:
        destination (Path): The restore path about to be changed.
        clean (bool): Whether the commit empties the restore path first.
    """
    marker = destination / INCOMPLETE_RESTORE_MARKER
    body = (
        "An ezbak restore into this directory did not finish. "
        "The next restore ignores skip_restore_if_populated and restores again.\n"
    )
    if clean:
        body += f"{_MARKER_CLEAN_LINE}\n"
    try:
        # Exclusive create after removing any earlier marker, so a symlink planted at the
        # marker's name is replaced instead of written through.
        _remove_path(marker)
        with marker.open(mode="x", encoding="utf-8") as f:
            f.write(body)
    except OSError as e:
        _fail_restore(f"Failed to write incomplete restore marker '{marker}': {e}", e)


def _incomplete_restore_was_clean(destination: Path) -> bool:
    """Return True if the unfinished restore that left the marker emptied the restore path first.

    An unreadable marker counts as an overlay restore, because a redo that keeps extra files is
    recoverable and one that deletes them is not.
    """
    marker = destination / INCOMPLETE_RESTORE_MARKER
    try:
        with open_regular_file(marker) as f:
            lines = f.read(_MARKER_READ_LIMIT).decode(errors="replace").splitlines()
    except OSError as e:
        logger.warning(f"Failed to read '{marker}'; redoing the restore without cleaning: {e}")
        return False
    return _MARKER_CLEAN_LINE in lines


def _remove_staging_prefix_entries(destination: Path) -> None:
    """Remove every top-level entry named with the staging prefix, after a clean restore.

    The clean commit spares these names so it never deletes ezbak's own staging or marker,
    which would leave behind a file the job created under such a name. Symlinks are unlinked,
    never followed. Removal is best effort, so a failure only logs a warning and never fails a
    restore whose commit already succeeded.
    """
    try:
        entries = list(destination.glob(f"{_STAGING_PREFIX}*"))
    except OSError as e:
        logger.warning(f"Failed to list leftover staging entries in '{destination}': {e}")
        return

    for entry in entries:
        try:
            _remove_path(entry)
        except OSError as e:
            logger.warning(f"Failed to remove leftover staging entry '{entry}': {e}")


def _clear_incomplete_restore(destination: Path, *, clean: bool) -> None:
    """Remove leftover staging and the incomplete-restore marker after a successful commit.

    Args:
        destination (Path): The restore path the commit just completed in.
        clean (bool): Whether the commit emptied the restore path. A clean restore also
            removes files named with the staging prefix, so the restore path holds only the
            backup's files.
    """
    if clean:
        _remove_staging_prefix_entries(destination)
    else:
        _reap_orphaned_staging(destination)
    marker = destination / INCOMPLETE_RESTORE_MARKER
    try:
        marker.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(
            f"Restore succeeded but failed to remove '{marker}'; the next restore "
            f"will run again even if the restore path is populated: {e}"
        )


def _clear_stale_sqlite_sidecars(restored: Path, *, stale_candidates: set[str]) -> None:
    """Remove journal files an earlier deployment left beside a just-restored file.

    SQLite replays a `-wal` or `-journal` it finds next to a database when the database is
    next opened, so one left over at the destination silently rolls a restored snapshot
    back to older data and still passes an integrity check. Deleting files the caller never
    named calls for restraint, so a sidecar is only removed when the archive supplied its
    base file, the base file really is a SQLite database, the archive did not supply the
    sidecar itself, and the header confirms the file is the sidecar its name claims to be.

    Args:
        restored (Path): The destination file just moved into place.
        stale_candidates (set[str]): Names already in the destination directory that the
            archive does not supply. Nothing outside this set is inspected or removed.
    """
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        name = restored.name + suffix
        if name not in stale_candidates:
            continue

        sidecar = restored.with_name(name)
        if sidecar.is_symlink() or not sidecar.is_file():
            continue

        # Read the base file's header only once something beside it is named like a journal:
        # the set lookup above rules out all but a handful of files in a large restore. A
        # `-shm` is judged on its name alone, so this is the only thing standing between an
        # unrelated `notes-shm` and deletion.
        if not is_sqlite_database(restored):
            logger.debug(
                f"Keeping '{escape_control_chars(sidecar)}': "
                f"'{escape_control_chars(restored.name)}' is not a sqlite database"
            )
            return

        if not is_sqlite_sidecar(sidecar, suffix=suffix):
            logger.debug(f"Keeping '{escape_control_chars(sidecar)}': not a sqlite {suffix} file")
            continue

        try:
            sidecar.unlink()
        except OSError as e:
            logger.warning(
                f"Failed to remove stale sqlite journal '{escape_control_chars(sidecar)}': {e}"
            )
        else:
            logger.info(
                f"Removed stale sqlite journal beside restored file: {escape_control_chars(sidecar)}"
            )


def _merge_move(src: Path, dst: Path) -> None:
    """Move every entry from `src` into `dst`, overwriting collisions.

    Recurse into directories that exist on both sides so an overlay restore keeps
    non-colliding files already in `dst`. Both paths must be on the same
    filesystem, so each move is a metadata-only rename and stays cheap even for
    multi-gigabyte restores.
    """
    entries = list(src.iterdir())
    # A journal the archive itself supplies is restored normally, so only what is already
    # in the destination can be stale. Listing both sides once keeps the per-file sidecar
    # check a set lookup instead of a stat per journal suffix.
    stale_candidates = {entry.name for entry in dst.iterdir()} - {entry.name for entry in entries}

    for entry in entries:
        target = dst / entry.name
        entry_is_dir = entry.is_dir() and not entry.is_symlink()
        target_is_dir = target.is_dir() and not target.is_symlink()
        if entry_is_dir and target_is_dir:
            _merge_move(src=entry, dst=target)
            entry.rmdir()  # emptied by the recursive move above
        else:
            # rename() cannot overwrite a directory or (portably) an existing
            # file, so clear the target first.
            _remove_path(target)
            entry.rename(target)
            if not entry_is_dir:
                _clear_stale_sqlite_sidecars(target, stale_candidates=stale_candidates)


def _commit_restore(staging: Path, dest: Path, *, clean: bool) -> None:
    """Swap the extracted staging tree into the live destination.

    In clean mode, remove every existing entry in `dest` except ezbak's own staging
    dirs and incomplete-restore marker, then move the staged contents in. This runs
    only after a fully successful extract, so the destination is emptied at the last
    possible moment. Keeping the marker means a failure partway still shows on the
    next run. The caller removes staging, older staging dirs, and the marker afterward.
    """
    if clean:
        for entry in dest.iterdir():
            if entry.name.startswith(_STAGING_PREFIX):
                continue
            _remove_path(entry)
        logger.info("Cleaned all files in restore path before restore")

    logger.trace(f"Swapping restored files into '{dest}'")
    _merge_move(src=staging, dst=dest)


# Names every local path at once in a failure report
LOCAL_STORAGE_LABEL: str = "local storage paths"


class EZBak:
    """Manage and control backup operations for specified sources and storage_paths."""

    def __init__(self, config: BackupConfig) -> None:
        """Initialize the backup core with a validated `BackupConfig` and prepare logging, staging, and storage backends.

        Args:
            config (BackupConfig): Application configuration. Prefer using `ezbak()` to construct a validated configuration.
        """
        self.settings = config
        instantiate_logger(
            log_level=self.settings.log_level,
            log_file=self.settings.log_file,
            prefix=self.settings.log_prefix,
        )

        self.aws_service: AWSService | None = None
        self._storage_locations: list[StorageLocation] = []
        self._storage_locations_indexed = False
        self.rebuild_storage_locations = False
        self._failed_storage_locations: list[str] = []
        self._index_failures: list[str] = []

        # TemporaryDirectory registers its own finalizer, so the staging dir is removed
        # when this EZBak is garbage-collected or the process exits. Registering an extra
        # atexit callback bound to self would instead pin the whole EZBak (and its boto3
        # client and cached indexes) in memory until exit.
        self._tmp_dir_handle = TemporaryDirectory()
        self.tmp_dir = Path(self._tmp_dir_handle.name)

        self._build_backends()

    def _build_backends(self) -> None:
        """Construct one backend per configured destination, recording those that fail.

        Re-runnable, and re-run on every index pass: a destination that was unusable at
        startup (a not-yet-ready network, an instance role whose credentials had not
        landed) would otherwise stay broken for the life of the process, which for the
        container is the life of the job. A destination that failed here is recorded, so
        create_backup fails loudly for it and a restore refuses to run. Its backend is
        dropped from `self.backends`, except that the local backend stays while any of its
        paths is usable.

        Raises:
            ConfigurationError: If S3 storage is configured but no backup name is set.
        """
        self._failed_storage_locations = []
        self.backends: list[StorageBackend] = []

        if self.settings.storage_paths:
            local_backend = LocalBackend(self.settings)
            # Create the local directories up front so an unusable path (read-only mount,
            # permission denied) is recorded as a failed storage location and create_backup
            # fails loudly, while the other paths still receive the backup.
            unusable_storage_paths = local_backend.create_storage_directories()
            if unusable_storage_paths:
                self._failed_storage_locations.append(self._backend_label(local_backend))
            if len(unusable_storage_paths) < len(self.settings.storage_paths):
                self.backends.append(local_backend)

        if self.settings.aws_s3_bucket_name:
            # Only build the client when there is none: AWSService verifies the bucket
            # over the network at construction, a round trip a healthy backend must not
            # repeat on every index pass.
            if self.aws_service is None:
                if not self.settings.name:
                    msg = "An S3 storage location needs a backup name, got none"
                    raise ConfigurationError(msg)
                try:
                    self.aws_service = AWSService(
                        aws_access_key=self.settings.aws_access_key,
                        aws_secret_key=self.settings.aws_secret_key,
                        bucket_name=self.settings.aws_s3_bucket_name,
                        bucket_path=self.settings.aws_s3_bucket_prefix,
                        region=self.settings.aws_region,
                        endpoint_url=self.settings.aws_s3_endpoint_url,
                        server_side_encryption=self.settings.aws_s3_sse,
                        sse_kms_key_id=self.settings.aws_s3_sse_kms_key_id,
                        list_prefix=backup_name_prefix(self.settings.name),
                    )
                except StorageInitError:
                    # AWSService already logged the failure at the raise site; just record
                    # the storage location so create_backup fails loudly for it.
                    self._failed_storage_locations.append(
                        f"S3 bucket '{self.settings.aws_s3_bucket_name}'"
                    )

            if self.aws_service:
                self.backends.append(
                    S3Backend(self.settings, aws_service=self.aws_service, tmp_dir=self.tmp_dir)
                )

        self._backend_by_type: dict[StorageType, StorageBackend] = {
            backend.storage_type: backend for backend in self.backends
        }

    @property
    def storage_locations(self) -> list[StorageLocation]:
        """Find all existing backups in available storage locations.

        Scan configured storage locations to discover existing backup files and organize them by storage type and path. Use this to get an up-to-date inventory of all available backups for management operations like listing, pruning, or restoration.

        Returns:
            list[StorageLocation]: A list of StorageLocation objects containing discovered backups.
        """
        # Gate on an explicit flag rather than list truthiness: a failed index pass
        # leaves self._storage_locations empty on purpose, and list truthiness would
        # read that as "never indexed" and re-run the pass (and its failing network
        # calls) on every access instead of caching the failure like a successful pass.
        if not self.rebuild_storage_locations and self._storage_locations_indexed:
            return self._storage_locations

        logger.trace(f"Indexing storage locations for: {self.settings.name}")
        # Retry the destinations that could not even be constructed, for the same reason
        # the failure lists below are rebuilt rather than appended.
        self._build_backends()

        # Rebuilt every pass rather than appended: the container reuses one EZBak for its
        # whole lifetime, so a failure recorded permanently would keep failing every later
        # run after the destination recovered.
        self._index_failures = []
        self._storage_locations = []
        for backend in self.backends:
            try:
                self._storage_locations.extend(backend.index())
            except (StorageReadError, OSError) as e:
                # A destination that cannot be enumerated must not read as "no backups":
                # record it so create_backup fails loudly and a restore refuses to run.
                label = self._backend_label(backend)
                logger.error(f"Could not index {label}: {e}")
                self._index_failures.append(label)
        logger.trace(f"Indexed {len(self._storage_locations)} storage locations")
        self.rebuild_storage_locations = False
        self._storage_locations_indexed = True
        return self._storage_locations

    def _backend_label(self, backend: StorageBackend) -> str:
        """Name a backend's destination the way a failure report should refer to it.

        One vocabulary for every stage, so a destination that fails to index and then
        fails to write is reported under a single name rather than two.

        Args:
            backend (StorageBackend): The backend to name.

        Returns:
            str: The destination name used in failure messages.
        """
        if backend.storage_type is StorageType.AWS:
            return f"S3 bucket '{self.settings.aws_s3_bucket_name}'"
        return LOCAL_STORAGE_LABEL

    def _unreadable_locations(self) -> list[str]:
        """Every configured destination ezbak could not use or enumerate.

        A destination that fails during construction is dropped from `self.backends`, so
        it never reaches an index pass; unioning the two records is what keeps such a
        destination visible to the guards instead of silently absent. Deduplicated because
        all local paths share one name: one path can fail creation while another fails
        indexing.

        Returns:
            list[str]: Names of the unusable and unreadable storage locations.
        """
        return list(dict.fromkeys(self._failed_storage_locations + self._index_failures))

    @property
    def unreadable_locations(self) -> list[str]:
        """Destinations ezbak could not use or enumerate.

        Consult this alongside `list_backups`: a non-empty result means the inventory is
        incomplete, so a backup absent from the list may still exist in a destination that
        could not be read.

        Returns:
            list[str]: Names of the storage locations that could not be used or read.
        """
        # Touch the index first; the index failures only describe a completed pass.
        _ = self.storage_locations

        # dict.fromkeys builds a fresh list, so a caller cannot edit the manager's record.
        return self._unreadable_locations()

    def _create_tmp_backup_file(
        self, sources: list[SourceHandle]
    ) -> tuple[Path, str | None] | None:
        """Create a temporary backup file in the temporary directory.

        Compress all configured source files and directories into a single tar.gz archive in the temporary directory. Use this to prepare backup data before distributing it to storage locations.

        Any configured SQLite database is snapshotted first and the snapshot is archived in
        the live file's place, so the archive matches one taken of a quiesced tree.

        Args:
            sources (list[SourceHandle]): The configured sources, opened for this run.

        Returns:
            tuple[Path, str | None] | None: The temporary backup path and its
            SHA-256 hex digest (None when checksums are disabled), or None if
            archive creation failed.
        """
        temp_tarfile = self.tmp_dir / new_staging_filename()
        logger.trace(f"Attempting to create tmp tarfile: {temp_tarfile}")

        # Staged inside tmp_dir, which lives as long as this EZBak instance, so a large
        # snapshot must not survive the run that created it.
        snapshot_dir = self.tmp_dir / f"sqlite-{new_uid(bits=24)}"
        source_paths = [source.path for source in sources]
        archive_created = False
        try:
            # Expanded per run, not at configuration time: a cron sidecar lives for weeks, and
            # a set frozen at startup would silently miss every database created afterwards.
            # Inside the try so a pattern that the filesystem or interpreter rejects fails the
            # run through the normal path instead of escaping into the caller's scheduler.
            sqlite_paths = expand_sqlite_paths(
                self.settings.sqlite_paths or [], source_paths=source_paths
            )
            # Every configured database is kept out of the walk, snapshotted or not, along
            # with its journal siblings: a sidecar has no meaning without the live database
            # beside it, so it must never reach the archive on its own.
            excluded_paths = frozenset(
                path for db in sqlite_paths for path in (db, *sidecar_paths(db))
            )
            snapshots = snapshot_databases(
                self._sqlite_paths_to_snapshot(sqlite_paths),
                source_paths=source_paths,
                strip=self.settings.strip_source_paths,
                dest_dir=snapshot_dir,
            )
            checksum = self._write_archive(
                temp_tarfile, sources=sources, snapshots=snapshots, excluded_paths=excluded_paths
            )
            archive_created = True
        except (tarfile.TarError, OSError, SqliteSnapshotError, ValueError) as e:
            # Fail the whole backup loudly rather than write a partial archive: an
            # unreadable directory, a file that vanished mid-walk, or a database that could
            # not be snapshotted consistently must not silently shrink the backup. OSError
            # is not a TarError, so it needs its own clause. ValueError covers a glob pattern
            # the interpreter rejects; the container's scheduler only handles EZBakError, so
            # anything escaping here is a backup that fails with no log and no alert.
            logger.error(f"Failed to create backup: {e}")
            return None
        finally:
            _remove_staged_path(snapshot_dir)
            if not archive_created:
                _remove_staged_path(temp_tarfile)

        logger.trace(f"Created temporary tarfile: {temp_tarfile}")
        return temp_tarfile, checksum

    def _sqlite_paths_to_snapshot(self, sqlite_paths: list[Path]) -> list[Path]:
        """Drop the configured databases the include/exclude filters leave out of the archive.

        Filter before snapshotting rather than before adding to the tar, so a database that
        cannot reach the archive is never copied and the run's snapshot count is honest. The
        live path is what the filters see, exactly as they would have seen it during the walk.

        Args:
            sqlite_paths (list[Path]): The configured database paths.

        Returns:
            list[Path]: The paths that survive the filters.
        """
        include_pattern, exclude_pattern = compile_filter_patterns(
            self.settings.include_regex, self.settings.exclude_regex
        )
        kept: list[Path] = []
        for path in sqlite_paths:
            if passes_filters(
                path=path, include_pattern=include_pattern, exclude_pattern=exclude_pattern
            ):
                kept.append(path)
            else:
                logger.debug(
                    f"Skip sqlite snapshot of filtered-out database: {escape_control_chars(path)}"
                )

        return kept

    def _write_archive(
        self,
        destination: Path,
        *,
        sources: list[SourceHandle],
        snapshots: list[SqliteSnapshot],
        excluded_paths: frozenset[Path],
    ) -> str | None:
        """Write the tar.gz holding every configured source and every SQLite snapshot.

        Each snapshot is added at the archive position its live database would have held, so
        the layout, and therefore every existing restore, is unchanged.

        When checksums are enabled, the archive's SHA-256 is computed inline while the tar is
        written, so no separate read pass over the finished archive is needed (that re-read
        inflated the container's page-cache footprint).

        Args:
            destination (Path): The archive file to write.
            sources (list[SourceHandle]): The configured sources, opened for this run.
            snapshots (list[SqliteSnapshot]): Snapshots to add in place of their live databases.
            excluded_paths (frozenset[Path]): Live files a snapshot replaces, skipped in the walk.

        Returns:
            str | None: The archive's SHA-256 hex digest, or None when checksums are disabled.
        """
        hasher = hashlib.sha256() if self.settings.use_checksums else None

        with destination.open("wb") as raw:
            # Tee the compressed bytes through the hash as tarfile writes them.
            stream = HashingWriter(fileobj=raw, hasher=hasher) if hasher is not None else raw
            # Identical sources must give identical bytes so skip_unchanged can compare
            # checksums, so the gzip header carries no write time and no staging filename.
            with (
                gzip.GzipFile(
                    filename="",
                    mode="wb",
                    compresslevel=self.settings.compression_level,
                    fileobj=cast("IO[bytes]", stream),
                    mtime=0,
                ) as compressed,
                tarfile.open(fileobj=compressed, mode="w") as tar,
            ):
                for source in sources:
                    self._archive_source(tar, source, excluded_paths=excluded_paths)
                for snapshot in snapshots:
                    self._add_snapshot(tar=tar, snapshot=snapshot)

        return hasher.hexdigest() if hasher is not None else None

    @staticmethod
    def _add_snapshot(*, tar: tarfile.TarFile, snapshot: SqliteSnapshot) -> None:
        """Add a SQLite snapshot to the archive under its live database's mtime.

        The snapshot file is new on every run, so its own mtime would make the archive
        differ even when the database did not.

        Args:
            tar (tarfile.TarFile): The open archive to add to.
            snapshot (SqliteSnapshot): The snapshot and the archive name it belongs at.
        """
        logger.trace("Add sqlite snapshot to tar: {}", snapshot.arcname)
        with open_regular_file(snapshot.snapshot) as snapshot_file:
            tarinfo = tar.gettarinfo(arcname=snapshot.arcname, fileobj=snapshot_file)
            tarinfo.mtime = snapshot.source.stat().st_mtime
            tar.addfile(tarinfo=tarinfo, fileobj=snapshot_file)

    def _archive_name_filter(
        self, source: Path, *, strip: bool, excluded_paths: frozenset[Path]
    ) -> Callable[[str], bool]:
        """Build the predicate the source walk asks before archiving a non-directory entry.

        The walk calls it with the entry's archive name before opening the entry, so an
        excluded file is never opened or read: an unreadable file that the filters leave
        out cannot fail the backup. The name is mapped back to the real source path so the
        regex filters match the full filesystem path. Directories never reach the
        predicate: the walk always descends into them so a non-matching parent never
        prunes the matching files beneath it.

        The predicate runs once per file, so the per-file costs are kept off the hot loop:
        the regexes are compiled once here, the full filesystem path is a single f-string
        on a precomputed prefix rather than Path parsing per entry, and trace messages use
        loguru's deferred formatting.

        Args:
            source (Path): The source directory the entries are walked from.
            strip (bool): Whether the archive names omit the source directory name.
            excluded_paths (frozenset[Path]): Live files that a snapshot replaces, which
                must not be archived from the walk.

        Returns:
            Callable[[str], bool]: True for an archive name the walk should archive.
        """
        include_pattern, exclude_pattern = compile_filter_patterns(
            self.settings.include_regex, self.settings.exclude_regex
        )
        # With strip, archive names are relative to the source itself; without, they
        # start with the source's own directory name, so anchor one level higher.
        prefix = str(source if strip else source.parent)
        # Translate once to archive names so the per-entry check is a set lookup on the
        # archive name rather than another path reconstruction. Mirror _archive_source's
        # arcname construction exactly, empty prefix included, so a source at the
        # filesystem root cannot make the two disagree.
        name_prefix = "" if strip else source.name
        excluded_names = {
            f"{name_prefix}/{path.relative_to(source).as_posix()}"
            if name_prefix
            else path.relative_to(source).as_posix()
            for path in excluded_paths
            if path != source and path.is_relative_to(source)
        }

        def _keep(arcname: str) -> bool:
            if arcname in excluded_names:
                logger.trace("Skip live sqlite file: {}", arcname)
                return False
            return passes_filters(
                path=f"{prefix}/{arcname}",
                include_pattern=include_pattern,
                exclude_pattern=exclude_pattern,
            )

        return _keep

    def _archive_source(
        self, tar: tarfile.TarFile, source: SourceHandle, *, excluded_paths: frozenset[Path]
    ) -> None:
        """Add one configured source (a file or a directory tree) to the open archive.

        Walk the tree from the descriptor opened at the start of the run, so the archive
        holds only what lies beneath that directory even if the application swaps a path
        for a symlink mid-walk. A walk error fails the backup rather than silently
        truncating it.

        Args:
            tar (tarfile.TarFile): The open archive to add to.
            source (SourceHandle): The configured source, opened for this run.
            excluded_paths (frozenset[Path]): Live files that a snapshot replaces, which
                must not be archived from the walk.
        """
        path = source.path
        if source.is_dir:
            # Add each top-level child under its arcname prefix so the strip_source_paths
            # layout is preserved while the walk recurses through the rest of the tree.
            strip = self.settings.strip_source_paths
            add_directory_contents(
                tar,
                dir_fd=source.fd,
                dir_path=path,
                arcname_prefix="" if strip else path.name,
                keep_file=self._archive_name_filter(
                    path, strip=strip, excluded_paths=excluded_paths
                ),
            )
            return

        if path in excluded_paths:
            logger.trace(f"Skip live sqlite file: {escape_control_chars(path)}")
            return
        include_pattern, exclude_pattern = compile_filter_patterns(
            self.settings.include_regex, self.settings.exclude_regex
        )
        if passes_filters(
            path=path, include_pattern=include_pattern, exclude_pattern=exclude_pattern
        ):
            add_regular_file(tar, fd=source.fd, path=path, arcname=path.name)

    def _backend_for_type(self, storage_type: StorageType) -> StorageBackend:
        """Return the backend for a storage type, or fail with a clear message.

        Args:
            storage_type (StorageType): The storage type to route.

        Returns:
            StorageBackend: The matching backend.

        Raises:
            BackendNotFoundError: If no configured backend handles the storage type.
        """
        backend = self._backend_by_type.get(storage_type)
        if backend is None:
            msg = f"No configured backend for storage type: {storage_type.value}"
            raise BackendNotFoundError(msg)
        return backend

    def _backend_for(self, backup: Backup) -> StorageBackend:
        """Return the backend that owns a backup, or fail with a clear message.

        Args:
            backup (Backup): The backup to route.

        Returns:
            StorageBackend: The matching backend.
        """
        return self._backend_for_type(backup.storage_type)

    def _do_restore(self, backup: Backup, destination: Path, *, clean: bool) -> bool:
        """Restore a backup archive into the destination directory.

        Extract the archive into a staging directory created inside `destination`,
        change ownership of the staged files if configured, then swap the staged
        contents into `destination`. Staging inside `destination` keeps the swap a
        same-filesystem rename even when `destination` is a mount point, and means
        the live directory is not touched until the extract fully succeeds.

        Args:
            backup (Backup): The backup to restore.
            destination (Path): The destination path to restore the backup to.
            clean (bool): Remove existing contents of `destination` during the
                commit before moving the restored files in.

        Returns:
            bool: True if the backup was successfully restored.
        """
        logger.debug(f"Restoring backup: {backup.logging_name} ({backup.storage_type.value})")
        backend = self._backend_for(backup)
        tarfile_path = backend.prepare_for_restore(backup)
        if tarfile_path is None:
            _fail_restore(f"Backup archive is missing from storage: {backup.name}")

        # From here the backend may hold a staged download, so every exit path,
        # including failures before the extract starts (sidecar fetch, symlink check,
        # staging mkdtemp), must run cleanup_restore_artifact or the download leaks.
        try:
            # use_checksums is the master switch: when off, skip verification entirely
            # and ignore any sidecar in storage, rather than verifying whenever one is
            # present. The digest is checked during extraction (see _extract_archive),
            # not here, so the archive is read only once.
            expected_checksum = (
                _expected_checksum(backend=backend, backup=backup)
                if self.settings.use_checksums
                else None
            )

            # Checked before staging too, so a swapped restore path never receives the extract.
            _refuse_symlinked_restore_path(destination)

            # Without the marker, every staging dir is a throwaway from a restore that never
            # reached its commit. Reaping it before the extract keeps the volume from holding
            # two restores' worth of files at once.
            if not _has_incomplete_restore_marker(destination):
                _reap_orphaned_staging(destination)

            # Stage inside the destination (a child, not a sibling) so the commit is a
            # same-filesystem rename even when the destination is itself a mount point.
            try:
                staging = Path(mkdtemp(dir=destination, prefix=_STAGING_PREFIX))
            except OSError as e:
                _fail_restore(
                    f"Failed to create restore staging directory in '{destination}': {e}", e
                )

            logger.trace(f"Attempting to extract backup to staging dir '{staging}'")
            commit_failed = False
            try:
                # Catch OSError alongside TarError so a missing or unreadable archive
                # fails loudly rather than escaping as a raw error. The extract runs
                # entirely in staging, so a failure here never touches the live data. A
                # checksum mismatch raises RestoreFailedError from inside and propagates
                # past this handler unchanged.
                try:
                    _extract_archive(
                        tarfile_path=tarfile_path,
                        staging=staging,
                        expected_checksum=expected_checksum,
                        backup_name=backup.name,
                    )
                except _ARCHIVE_READ_ERRORS as e:
                    _fail_restore(f"Failed to extract backup archive: {tarfile_path}: {e}", e)

                # chown the staging tree, not the destination: in overlay mode only the
                # restored files change ownership; in clean mode staging becomes the
                # whole destination. Compare against None, not truthiness: uid/gid 0
                # (root) is a valid target and must not be treated as "unset".
                if self.settings.chown_uid is not None and self.settings.chown_gid is not None:
                    chown_files(
                        directory=staging,
                        uid=self.settings.chown_uid,
                        gid=self.settings.chown_gid,
                    )

                # Commit only after a fully successful extract.
                _refuse_symlinked_restore_path(destination)
                _mark_restore_incomplete(destination, clean=clean)
                try:
                    _commit_restore(staging=staging, dest=destination, clean=clean)
                except OSError as e:
                    # The commit deletes then moves, so a failure here can leave the
                    # destination partial. Keep the extracted staging tree so an operator
                    # can recover the restored files by hand; make the failure loud.
                    commit_failed = True
                    _fail_restore(
                        f"Restore failed while swapping files into '{destination}'; "
                        f"the directory may be in an inconsistent state. The extracted "
                        f"files are preserved at '{staging}' for manual recovery: {e}",
                        e,
                    )
            finally:
                # Remove staging on success and on extract failure (throwaway). Only a
                # commit failure preserves it (see above), because the destination is
                # then partial and staging holds the restored files it had not yet moved.
                if not commit_failed:
                    try:
                        shutil.rmtree(staging)
                    except OSError as e:
                        logger.warning(f"Failed to remove restore staging dir '{staging}': {e}")

            _clear_incomplete_restore(destination, clean=clean)
        finally:
            backend.cleanup_restore_artifact(tarfile_path)

        logger.info(f"Backup restored to '{destination}'")
        return True

    def _identify_backups_to_delete(self) -> list[Backup]:
        """Identify backups to delete under the union retention policy.

        Analyze each storage location and return the backups that no keep rule marks. A backup survives if any rule keeps it; everything else is a deletion candidate. When an active policy would delete every backup in a location, log an error and skip that location rather than emptying it.

        Returns:
            list[Backup]: A list of Backup objects that should be deleted to comply with retention policy.
        """
        logger.trace("Identifying backups to delete")
        backups_to_delete: list[Backup] = []
        policy = self.settings.retention_policy

        if not policy.is_active:
            logger.info("Will not delete backups because no retention policy is set")
            return backups_to_delete

        for storage_location in self.storage_locations:
            location_backups = storage_location.backups
            if not location_backups:
                continue

            to_keep = policy.backups_to_keep(location_backups)
            if not to_keep:
                # Refuse loudly: an active policy that keeps zero would empty the
                # location and break pre-start restore. Log and skip, never raise.
                logger.error(
                    f"retention policy would delete every backup in "
                    f"'{storage_location.logging_name}'; keeping all backups and "
                    f"skipping prune. Set a keep rule to a positive value, or leave "
                    f"all keep rules unset to keep everything."
                )
                continue

            to_delete = [b for b in location_backups if b not in to_keep]
            if to_delete:
                logger.trace(
                    f"Found {len(to_delete)} backups to prune from "
                    f"'{storage_location.logging_name}'"
                )
                for backup in to_delete:
                    logger.trace(f"Pruning '{backup.logging_name}': kept by no retention rule")
                backups_to_delete.extend(to_delete)

        logger.trace(
            f"Identified {len(backups_to_delete)} backups to delete across {len(self.storage_locations)} storage locations"
        )
        return backups_to_delete

    def create_backup(self) -> list[Backup]:
        """Create compressed backup archives of all configured sources and distribute them to all storage_paths.

        Generate new backup files by compressing all source files and directories into tar.gz archives, then copy these archives to each configured storage location. Use this to perform the core backup operation that preserves your data with configurable compression and redundancy across multiple storage locations.

        Returns:
            list[Backup]: The backups written. Empty when skip_unchanged found identical
                content already in every storage location.

        Raises:
            BackupFailedError: If the backup archive could not be created or any configured storage location could not be written.
            ConfigurationError: If no source paths are configured, or a source is missing, contains a symlink, or is neither a file nor a directory.
        """
        if not self.settings.source_paths:
            msg = "No source paths provided"
            raise ConfigurationError(msg)

        # Opened once and held for the whole run, so the archive and any source deletion
        # act on the directories that existed at the start, whatever the application does
        # to the paths meanwhile.
        with ExitStack() as open_sources:
            sources = [
                open_sources.enter_context(open_source(path)) for path in self.settings.source_paths
            ]
            # Index fresh: this run reports the recorded index failures as its own failures
            # and names the new archive against the backups that exist now, so a pass cached
            # from an earlier moment must not decide either.
            self.rebuild_storage_locations = True

            logger.trace("Creating new backup")
            result = self._create_tmp_backup_file(sources)
            if result is None:
                logger.error("Backup creation aborted: temporary archive was not created")
                raise BackupFailedError(["backup archive could not be created"])

            tmp_backup, checksum = result
            if checksum is not None:
                logger.trace(f"Computed checksum of staged archive: {checksum}")
            try:
                created_backups, write_failures = self._write_to_backends(tmp_backup, checksum)
            finally:
                _remove_staged_path(tmp_backup)
                # Writing indexes the storage locations, so even a write that raised partway
                # may have added backups the cached index does not hold.
                logger.trace("Require storage location re-index on next call")
                self.rebuild_storage_locations = True

            # A storage location that was requested but unusable (bad creds) or that failed
            # mid-write must fail the run loudly. Raise only after writing to healthy
            # storage locations so their backups are preserved.
            failed_storage_locations = self._unreadable_locations() + write_failures
            if failed_storage_locations:
                # Attach the backups that did land so a library caller can observe the
                # copies that succeeded even though the run as a whole failed.
                raise BackupFailedError(failed_storage_locations, created_backups=created_backups)

            # Clean sources only on a fully successful run: for an S3-only run with bad
            # credentials this guard prevents deleting the only copy of the data.
            if self.settings.delete_source_after_backup:
                for source in sources:
                    delete_source_contents(source)

            return created_backups

    def _write_to_backends(
        self, tmp_backup: Path, checksum: str | None
    ) -> tuple[list[Backup], list[str]]:
        """Write the staged archive to every configured destination, tolerating per-backend failures.

        Use this to attempt every destination independently so one unhealthy backend
        does not block backups from being written to the others. Destinations come from
        the backends rather than from the index, so a destination that could not be
        enumerated still receives the archive.

        Args:
            tmp_backup (Path): The staged tar.gz archive to distribute.
            checksum (str | None): Precomputed hex SHA-256 of `tmp_backup` to store as
                a sidecar on each backend, or None to skip sidecar creation.

        Returns:
            tuple[list[Backup], list[str]]: The backups successfully written, and the
                logging names of storage locations that failed to write.
        """
        indexed_locations = self.storage_locations
        # None when this run cannot skip, so no location is compared. A run that deletes
        # the sources afterwards never skips: the deletion must follow an archive this run
        # wrote, not an older one that only matches in size and checksum.
        can_skip = (
            self.settings.skip_unchanged
            and not self.settings.delete_source_after_backup
            and checksum is not None
        )
        staged_size = tmp_backup.stat().st_size if can_skip else None
        to_write: list[tuple[StorageBackend, StorageLocation]] = []
        skipped: list[tuple[StorageBackend, StorageLocation]] = []

        for backend in self.backends:
            # Fall back to the configured destinations when the index pass produced
            # none for this backend, so a bucket that could not be listed still
            # receives the archive: listing and writing are separate requests, one can
            # fail while the other succeeds, and an S3-only final backup gets no retry.
            locations = [
                x for x in indexed_locations if x.storage_type is backend.storage_type
            ] or backend.write_locations()
            for storage_location in locations:
                is_identical = (
                    staged_size is not None
                    and checksum is not None
                    and self._holds_identical_backup(
                        backend=backend,
                        storage_location=storage_location,
                        checksum=checksum,
                        staged_size=staged_size,
                    )
                )
                (skipped if is_identical else to_write).append((backend, storage_location))

        created_backups, failed_targets = self._write_to_locations(
            to_write, tmp_backup=tmp_backup, checksum=checksum
        )
        # A skipped location's newest backup can be older than the newest backup in a
        # location this run did not update, whether its write failed or its backend could
        # not be built, and a restore picks the newest across all locations. Writing the
        # skipped locations keeps the live content newest.
        if skipped and (failed_targets or self._failed_storage_locations):
            logger.info(
                "A storage location was not written, so write to the unchanged locations too"
            )
            more_backups, more_failed_targets = self._write_to_locations(
                skipped, tmp_backup=tmp_backup, checksum=checksum
            )
            created_backups.extend(more_backups)
            failed_targets.extend(more_failed_targets)

        # The backend already logged each failure with its destination context. A
        # destination whose index already failed is recorded under that label, so naming
        # it again here would report one failure as two. Local writes name the specific
        # directory, since one of several can fail.
        write_failures = [
            self._backend_label(backend)
            if backend.storage_type is StorageType.AWS
            else str(storage_location.logging_name)
            for backend, storage_location in failed_targets
            if self._backend_label(backend) not in self._index_failures
        ]
        return created_backups, write_failures

    @staticmethod
    def _write_to_locations(
        targets: list[tuple[StorageBackend, StorageLocation]],
        *,
        tmp_backup: Path,
        checksum: str | None,
    ) -> tuple[list[Backup], list[tuple[StorageBackend, StorageLocation]]]:
        """Write the staged archive to each storage location, collecting each failure.

        Args:
            targets (list[tuple[StorageBackend, StorageLocation]]): Each storage location
                with the backend that writes it.
            tmp_backup (Path): The staged tar.gz archive to distribute.
            checksum (str | None): Hex SHA-256 of `tmp_backup` for the sidecar, or None.

        Returns:
            tuple[list[Backup], list[tuple[StorageBackend, StorageLocation]]]: The backups
                written, and the targets whose write failed.
        """
        created_backups: list[Backup] = []
        failed_targets: list[tuple[StorageBackend, StorageLocation]] = []
        for backend, storage_location in targets:
            try:
                created_backups.append(
                    backend.write(
                        tmp_backup=tmp_backup,
                        storage_location=storage_location,
                        checksum=checksum,
                    )
                )
            except StorageWriteError:
                failed_targets.append((backend, storage_location))

        return created_backups, failed_targets

    @staticmethod
    def _holds_identical_backup(
        *,
        backend: StorageBackend,
        storage_location: StorageLocation,
        checksum: str,
        staged_size: int,
    ) -> bool:
        """Report whether skip_unchanged lets this run skip writing to a storage location.

        Only the location's own newest backup counts, so a location that missed an earlier
        write still catches up. A newest backup without a readable checksum never matches.
        The stored archive's size must match too, because the checksum file alone does not
        prove that the archive beside it is intact.

        Args:
            backend (StorageBackend): The backend that owns the storage location.
            storage_location (StorageLocation): The storage location about to be written.
            checksum (str): The staged archive's hex SHA-256.
            staged_size (int): The staged archive's size in bytes.

        Returns:
            bool: True when the newest backup there has the same checksum and size.
        """
        if not storage_location.backups:
            return False
        # Backups are sorted oldest to newest when the location is indexed
        newest = storage_location.backups[-1]
        # Size first: it is cheaper than fetching the checksum file, and it catches a
        # truncated archive whose checksum file still matches
        if backend.archive_size(newest) != staged_size:
            return False
        if backend.get_checksum(newest) != checksum:
            return False
        logger.info(
            f"Skip writing to {storage_location.logging_name}: newest backup "
            f"'{newest.name}' already holds this content"
        )
        return True

    def get_latest_backup(self) -> Backup | None:
        """Get the latest backup from the storage locations.

        Find the most recent backup across all configured storage locations based on timestamp. Use this to identify the newest backup for restoration operations or to determine if new backups are needed.

        Returns:
            Backup | None: The latest backup, or None if no backups exist.
        """
        all_backups = [x for y in self.storage_locations for x in y.backups]
        if not all_backups:
            # A getter finding nothing is not itself an error; the caller decides the
            # severity (a plain restore treats it as a failure, skip_if_no_backup does not).
            logger.debug("No backups found")
            return None

        latest_backup = max(all_backups, key=lambda x: x.zoned_datetime.timestamp())
        logger.debug(
            f"Identified latest backup: {latest_backup.logging_name} ({latest_backup.storage_type.value})"
        )
        return latest_backup

    def list_backups(self) -> list[Backup]:
        """Retrieve all existing backup files for this backup configuration.

        Get a complete list of backup objects sorted by creation time to enable backup inventory management, cleanup operations, or user display of available backups. Use this when you need to work with backup metadata rather than just file paths.

        Returns:
            list[Backup]: A list of backup objects sorted by creation time from oldest to newest.
        """
        return sorted(
            (x for y in self.storage_locations for x in y.backups), key=lambda b: b.zoned_datetime
        )

    @staticmethod
    def _add_one_unit(period_start: PlainDateTime, unit: PeriodUnit) -> PlainDateTime:
        """Advance a plain date/time by one calendar or exact unit.

        Dispatched on the literal ``unit`` string (rather than **kwargs-unpacked) so
        each ``add()`` call has a literal keyword a type checker can match against its
        overloads.

        Args:
            period_start (PlainDateTime): The start-of-period instant to advance.
            unit (PeriodUnit): One of "years", "months", "days", "hours", "minutes", "seconds".

        Returns:
            PlainDateTime: `period_start` advanced by one unit.
        """
        # naive_arithmetic_ok: hour/minute/second are exact units; adding them to a
        # plain datetime is intentional here because the caller converts the result
        # to a zoned instant immediately.
        match unit:
            case "years":
                return period_start.add(years=1, naive_arithmetic_ok=True)
            case "months":
                return period_start.add(months=1, naive_arithmetic_ok=True)
            case "days":
                return period_start.add(days=1, naive_arithmetic_ok=True)
            case "hours":
                return period_start.add(hours=1, naive_arithmetic_ok=True)
            case "minutes":
                return period_start.add(minutes=1, naive_arithmetic_ok=True)
            case "seconds":
                return period_start.add(seconds=1, naive_arithmetic_ok=True)
            case _:
                assert_never(unit)

    def _resolve_upper_boundary(self, point_in_time: str) -> float:
        """Convert a partial date/time to an exclusive upper-boundary timestamp.

        Pad the value to the start of its period, then advance by one unit of that
        period so an "at or before" match is a strict "less than" the returned
        instant. The "+1 unit" boundary avoids end-of-month, leap-year, and
        59-second edge cases.

        Args:
            point_in_time (str): A no-dash date/time, e.g. "202506" or "20250701T0330", read in
                the configured tz, or in UTC when it ends in "Z".

        Returns:
            float: POSIX timestamp of the exclusive upper boundary.

        Raises:
            ConfigurationError: If the value is not a recognized date/time shape, has an out-of-range field, or overflows the boundary calculation.
            AssertionError: If the value's length doesn't match one of the six recognized shapes (unreachable given the regex check above).
        """
        if not RESTORE_DATE_REGEX.match(point_in_time):
            msg = f"Invalid restore date: {point_in_time!r} (expected YYYY[MM[DD[THH[MM[SS]]]]][Z])"
            raise ConfigurationError(msg)
        is_utc = point_in_time.endswith(UTC_SUFFIX)
        date_digits = point_in_time.removesuffix(UTC_SUFFIX)

        # Single source of truth: shape length determines both the start-of-period
        # padding and the unit to advance by one for the exclusive boundary.
        suffix: str
        unit: PeriodUnit
        match len(date_digits):
            case 4:
                suffix, unit = "0101T000000", "years"
            case 6:
                suffix, unit = "01T000000", "months"
            case 8:
                suffix, unit = "T000000", "days"
            case 11:
                suffix, unit = "0000", "hours"
            case 13:
                suffix, unit = "00", "minutes"
            case 15:
                suffix, unit = "", "seconds"
            case _:
                # Unreachable: RESTORE_DATE_REGEX above only matches these six
                # lengths, so no other length can reach this branch. `len()`
                # returns plain `int`, not a Literal, so a type checker cannot prove this
                # via `assert_never`; fail loudly instead of a silent fallback.
                msg = f"Unhandled restore date length: {len(date_digits)}"
                raise AssertionError(msg)

        try:
            period_start = PlainDateTime.parse(date_digits + suffix, pattern=DEFAULT_DATE_PATTERN)
            # Advance inside the try: an out-of-range field (e.g. month 13) fails the
            # parse, and a boundary past PlainDateTime's max year (e.g. "9999" + 1 year)
            # fails the add. Both must surface as a clean ConfigurationError, not a raw
            # ValueError that escapes the CLI/container EZBakError handlers.
            boundary_plain = self._add_one_unit(period_start=period_start, unit=unit)
        except ValueError as e:
            msg = f"Invalid restore date: {point_in_time!r}"
            raise ConfigurationError(msg) from e

        return resolve_timestamp(
            plain=boundary_plain, is_utc=is_utc, tz=self.settings.tz
        ).timestamp()

    def get_backup_as_of(self, point_in_time: str) -> Backup | None:
        """Find the newest backup at or before a point in time for point-in-time recovery.

        Select the most recent backup whose timestamp falls at or before the end of the
        period named by ``point_in_time``, so an older backup can be restored instead of
        only the latest. Accepts the no-dash filename timestamp shape at any granularity:
        ``YYYY``, ``YYYYMM``, ``YYYYMMDD``, ``YYYYMMDDTHH``, ``YYYYMMDDTHHMM``, or
        ``YYYYMMDDTHHMMSS``, read in the configured tz, or in UTC with a trailing ``Z``.

        Args:
            point_in_time (str): The moment to restore as of, e.g. "20250102".

        Returns:
            Backup | None: The newest qualifying backup, or None when none is old enough.
        """
        boundary = self._resolve_upper_boundary(point_in_time)

        candidates = [
            backup for backup in self.list_backups() if backup.zoned_datetime.timestamp() < boundary
        ]
        if not candidates:
            # A getter finding nothing is not itself an error; the caller decides the
            # severity (a plain restore treats it as a failure, skip_if_no_backup does not).
            logger.debug(f"No backup at or before {point_in_time}")
            return None

        selected = max(candidates, key=lambda b: b.zoned_datetime.timestamp())
        logger.debug(f"Selected backup as of {point_in_time}: {selected.logging_name}")
        return selected

    def _log_no_backup(self, message: str) -> None:
        """Log a "nothing to restore" outcome at the severity the config implies.

        A missing backup is an error for a plain restore, but an expected no-op when
        skip_if_no_backup is set (a fresh deployment), so keep it out of the error stream
        in that case to avoid a misleading error line on a successful run.
        """
        if self.settings.skip_if_no_backup:
            logger.debug(message)
        else:
            logger.error(message)

    def _assert_all_locations_readable(self) -> None:
        """Raise when a configured destination could not be used or enumerated.

        Use before selecting a backup to restore: a destination that could not be read
        must fail the restore rather than report "no backup", which skip_if_no_backup
        would otherwise absorb into a successful start with no data staged.

        Raises:
            RestoreFailedError: If any configured storage location is unreadable.
        """
        # Touch the index first; the index failures only describe a completed pass.
        _ = self.storage_locations

        if unreadable := self._unreadable_locations():
            locations = ", ".join(unreadable)
            msg = f"Cannot determine available backups; could not read: {locations}"
            logger.error(msg)
            raise RestoreFailedError(msg)

    def _select_restore_target(self, restore_date: str) -> Backup | None:
        """Pick the backup a non-explicit restore should use, or None when nothing matches.

        Covers both ways `restore_backup` selects a target when the caller did not
        supply one directly: a configured point in time, or otherwise the latest
        backup. Centralizing them here gives the destination-readability check one call
        site that both share, rather than one the reader must confirm is reached by
        every path that needs it.

        Args:
            restore_date (str): A point in time to restore as of, or "" for the latest backup.

        Returns:
            Backup | None: The selected backup, or None when no backup matches.

        Raises:
            RestoreFailedError: If a configured storage location could not be read to
                determine which backups exist.
        """  # ruff:ignore[docstring-extraneous-exception]
        self._assert_all_locations_readable()

        if restore_date:
            target = self.get_backup_as_of(restore_date)
            if target is None:
                # Fail rather than silently falling back to the newest backup, which would
                # restore the wrong data. A miss is a failure for a plain restore but a
                # tolerated no-op when skip_if_no_backup is set (like the latest branch).
                self._log_no_backup(f"No backup at or before {restore_date}")
            return target

        target = self.get_latest_backup()
        if target is None:
            self._log_no_backup("No backup found to restore")
        return target

    def prune_backups(self, *, dry_run: bool = False) -> list[Backup]:
        """Remove old backup files according to configured retention policies to manage storage usage.

        Delete excess backup files while preserving the most important backups based on the retention policy configuration. Use this to automatically clean up old backups and prevent unlimited storage growth while maintaining appropriate historical coverage.

        Args:
            dry_run (bool): Report the backups that would be deleted without removing anything. Use this to preview the impact of a prune before running it for real. Defaults to False.

        Returns:
            list[Backup]: On a dry run, the backups targeted for deletion; otherwise the backups confirmed deleted from storage.
        """
        logger.trace("Pruning backups")
        backups_to_delete = self._identify_backups_to_delete()
        logger.debug(
            f"Prune targets ({len(backups_to_delete)}): {[x.logging_name for x in backups_to_delete]}"
        )

        # Dry run stops here: the caller inspects the returned targets (the CLI lists
        # them per-file) and nothing is deleted.
        # Neither this log line nor the one below may touch self.storage_locations:
        # after create_backup invalidates the cache, that property re-indexes every
        # backend (a full S3 LIST), far too expensive to pay for a log message.
        if dry_run:
            logger.info(f"Dry run: would prune {len(backups_to_delete)} backups")
            return backups_to_delete

        # Collect the backups each backend confirms it deleted, so the return value and
        # the logged count reflect what was actually removed, not merely what was
        # targeted. A backend that fails contributes nothing rather than being reported
        # as deleted.
        deleted_backups: list[Backup] = []
        for backend in self.backends:
            targets = [x for x in backups_to_delete if x.storage_type == backend.storage_type]
            try:
                deleted_backups.extend(backend.delete_many(targets))
            except StorageDeleteError as e:
                # Tolerate a failing backend so one unhealthy destination does not
                # block pruning the others; the backend already logged the details.
                logger.error(f"Pruning failed for {backend.storage_type.value}: {e}")

        logger.info(f"Pruned {len(deleted_backups)} backups")

        logger.trace("Require storage location re-index on next call")
        self.rebuild_storage_locations = True
        return deleted_backups

    def restore_backup(
        self,
        restore_path: Path | str | None = None,
        *,
        clean_before_restore: bool = False,
        backup: Backup | None = None,
    ) -> RestoreOutcome:
        """Restore the latest or specified backup to `restore_path`.

        Decompress and extract the latest backup archive to recover files and directories to their original structure. Use this for disaster recovery, file restoration, or migrating backup contents to a new location.

        Args:
            restore_path (Path | str | None): Target directory to restore into. When None, restore the latest backup to its original path or default target. Defaults to None.
            clean_before_restore (bool): Remove existing contents at the target before restoring. Defaults to False.
            backup (Backup | None): Restore this specific backup instead of selecting one. When None, use the configured restore_date if set, else the latest backup. Defaults to None.

        Returns:
            RestoreOutcome: RESTORED when a backup was extracted; NO_BACKUP when no backup
                matched the restore criteria; SKIPPED_POPULATED when skip_restore_if_populated
                is set and the target already contains data.

        Raises:
            ConfigurationError: If the running Python's tarfile extraction filter has known bypasses, no restore path is provided and none is configured, the restore path does not exist or is not a directory, or the restore path is or contains a storage location.
            RestoreFailedError: If the backup archive is missing or corrupt, extraction fails, the restore target cannot be read to check whether it is populated, or a configured storage location could not be read to determine which backups exist.
        """  # ruff:ignore[docstring-extraneous-exception]
        target_path = restore_path or self.settings.restore_path
        if not target_path:
            msg = "No restore path provided and none configured"
            raise ConfigurationError(msg)

        # Resolve once and use the result for every later step, so a symlink the operator
        # configured is followed exactly once and the storage guard checks the directory
        # the restore writes to.
        try:
            dest = Path(target_path).expanduser().resolve()
        except (TypeError, ValueError, OSError, RuntimeError) as e:
            # Covers a bad-type restore path (TypeError), an unresolvable ~ home
            # (RuntimeError from expanduser), a symlink loop (RuntimeError or OSError from
            # resolve()), and a removed cwd for a relative path, all of which mean the
            # restore path is unusable.
            msg = f"Invalid restore path: {target_path}"
            raise ConfigurationError(msg) from e

        if not dest.exists() or not dest.is_dir():
            msg = f"Restore path does not exist: {dest}"
            raise ConfigurationError(msg)

        # Clean happens inside the commit, after a successful extract, so a failed
        # restore never empties the destination.
        effective_clean = clean_before_restore or self.settings.clean_before_restore

        _assert_restore_path_clear_of_storage(dest, self.settings.storage_paths)

        # A restore whose commit failed left the target partly restored, which the populated
        # guard below would mistake for real data.
        prior_commit_failed = _has_incomplete_restore_marker(dest)
        if prior_commit_failed:
            redo_clean = not effective_clean and _incomplete_restore_was_clean(dest)
            notes = [
                note
                for note, applies in (
                    (
                        "ignoring skip_restore_if_populated",
                        self.settings.skip_restore_if_populated and not effective_clean,
                    ),
                    ("cleaning the restore path as the unfinished restore did", redo_clean),
                )
                if applies
            ]
            logger.warning(
                f"{INCOMPLETE_RESTORE_WARNING} in '{dest}', which may be partly restored"
                + "".join(f"; {note}" for note in notes)
            )
            effective_clean = effective_clean or redo_clean

        # Leave existing data alone: a populated target is a success no-op.
        # clean_before_restore bypasses it (an explicit replace).
        if (
            self.settings.skip_restore_if_populated
            and not effective_clean
            and not prior_commit_failed
            and _is_restore_target_populated(dest)
        ):
            logger.info(f"Restore target '{dest}' already contains data; skipping restore")
            return RestoreOutcome.SKIPPED_POPULATED

        # A blank restore_date (empty or whitespace, e.g. an unset EZBAK_RESTORE_DATE
        # templated to "") means no point in time was requested: fall through to the
        # latest backup, consistently for "" and "  ", rather than one silently
        # restoring latest while the other raises on the whitespace.
        restore_date = (self.settings.restore_date or "").strip()

        # Precedence: an explicit Backup wins; else a configured restore_date selects a
        # point in time; else the latest. Confirm a target before cleaning, so
        # clean_before_restore never empties the restore path with nothing to restore.
        if backup is not None:
            target = backup
        else:
            target = self._select_restore_target(restore_date)
            if target is None:
                return RestoreOutcome.NO_BACKUP

        # Checked only once there is an archive to extract, so the no-op outcomes above
        # still work on an older Python
        _assert_patched_tarfile_filter()
        # _do_restore returns True or raises RestoreFailedError; a return means success.
        self._do_restore(
            backup=target,
            destination=dest,
            clean=effective_clean,
        )
        return RestoreOutcome.RESTORED
