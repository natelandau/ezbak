"""Descriptor-based access to configured backup sources.

The backed-up application can rewrite its own data directory while ezbak runs, so a path
checked once and reused later can point somewhere else by the time it is read or deleted.
Every operation here works on file descriptors opened without following symlinks: a source
is opened one path component at a time, the archive walk opens each entry relative to its
parent, and deletion removes entries through the same descriptors. Type checks, archived
content, and deletions therefore all apply to the inode that was opened.
"""

from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from loguru import logger

from ezbak.exceptions import ConfigurationError
from ezbak.logging import escape_control_chars
from ezbak.no_follow import NO_FOLLOW_READ_FLAGS

if TYPE_CHECKING:
    import tarfile
    from collections.abc import Callable, Generator

    ArchiveNameFilter = Callable[[str], bool]

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# The directories above a source are opened for search only, so reaching a source needs
# only execute permission on its parents, as a path lookup does. Linux spells this O_PATH
# and macOS O_SEARCH.
_SEARCH_ONLY = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
_TRAVERSE_OPEN_FLAGS = _SEARCH_ONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# Errors an open with O_NOFOLLOW reports when the entry was replaced after it was lstat'd.
# Opening a socket fails with ENXIO on Linux and EOPNOTSUPP on macOS.
_REPLACED_ERRNOS = frozenset(
    {errno.ELOOP, errno.ENOTDIR, errno.ENOENT, errno.ENXIO, errno.EOPNOTSUPP}
)
# Warning logged, followed by the path, for each FIFO, socket, or device node left out
SKIPPED_SPECIAL_FILE_WARNING = "Skip backup of special file"
# Warning logged, followed by the path, for a file whose apparent size far exceeds the disk
# space it occupies. The backup reads holes as zeros, so reading such a file takes as long as
# reading a dense file of its apparent size.
SPARSE_FILE_WARNING = "Backing up a sparse file at its full apparent size"
# A file counts as sparse when its apparent size is at least this many times its allocated
# size and larger by at least the given number of bytes. The ratio is high because ZFS reports
# compressed allocation, so a compressible file there looks a few times sparser than it is.
_SPARSE_SIZE_RATIO = 16
_SPARSE_MIN_UNALLOCATED_BYTES = 1024**3


@dataclass(frozen=True)
class SourceHandle:
    """An open configured source, pinned to the inode it named when the run started.

    Hold one for the whole run so archiving and deletion act on the same directory or file,
    whatever the application does to the path meanwhile.
    """

    path: Path
    fd: int
    parent_fd: int
    is_dir: bool


@dataclass(slots=True)
class ArchivedEntry:
    """A regular file or directory the walk added to the archive, with the inode it read.

    Cleanup after a backup deletes only these entries, and only while each name still
    points at the recorded inode, so it never removes a file the archive does not hold.
    A directory holds the entries archived from inside it, keyed by name.
    """

    device: int
    inode: int
    children: dict[str, ArchivedEntry] | None
    # Size and modification time of a file as the walk read it, so cleanup keeps a file
    # rewritten in place. None for a directory, whose times change as cleanup empties it,
    # and for a live database the archive holds as a snapshot taken before this record.
    size_and_mtime_ns: tuple[int, int] | None = None

    @classmethod
    def from_stat(cls, st: os.stat_result, *, compare_content: bool = False) -> ArchivedEntry:
        """Record an archived file or directory from the stat result of the descriptor read.

        Args:
            st (os.stat_result): The entry's stat result, taken before its data was read.
            compare_content (bool): Whether cleanup also requires a regular file's size and
                modification time to be unchanged.

        Returns:
            ArchivedEntry: The entry's identity, with no children yet.
        """
        is_dir = stat.S_ISDIR(st.st_mode)
        return cls(
            device=st.st_dev,
            inode=st.st_ino,
            children={} if is_dir else None,
            size_and_mtime_ns=(st.st_size, st.st_mtime_ns)
            if compare_content and not is_dir
            else None,
        )

    @property
    def is_dir(self) -> bool:
        """Whether the entry is a directory."""
        return self.children is not None

    def matches(self, st: os.stat_result) -> bool:
        """Check that a fresh lstat shows the same inode and type the walk archived.

        Args:
            st (os.stat_result): The entry's current lstat result.

        Returns:
            bool: True if the entry was neither replaced nor rewritten since the walk.
        """
        expected_type = stat.S_ISDIR if self.is_dir else stat.S_ISREG
        return (
            expected_type(st.st_mode)
            and st.st_dev == self.device
            and st.st_ino == self.inode
            and (
                self.size_and_mtime_ns is None
                or self.size_and_mtime_ns == (st.st_size, st.st_mtime_ns)
            )
        )


class _DescriptorFile:
    """Expose an open descriptor to `TarFile.gettarinfo` so it fstat()s that inode.

    `open(fd)` cannot stand in because it refuses a directory descriptor.
    """

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self.name = ""

    def fileno(self) -> int:
        return self._fd


# Text in the error raised for a source path that contains a symlink.
SOURCE_PATH_SYMLINK_REFUSED: str = "ezbak does not follow symlinks in a source path"


def _symlink_error(source: Path, component: Path) -> ConfigurationError:
    msg = (
        f"Source path {source} contains a symlink at {component}. "
        f"{SOURCE_PATH_SYMLINK_REFUSED}; configure the real path instead"
    )
    return ConfigurationError(msg)


def _component_open_flags(
    st: os.stat_result, *, source: Path, component: Path, is_last: bool
) -> int:
    if stat.S_ISLNK(st.st_mode):
        raise _symlink_error(source, component)
    if stat.S_ISDIR(st.st_mode):
        return _DIR_OPEN_FLAGS if is_last else _TRAVERSE_OPEN_FLAGS
    if is_last and stat.S_ISREG(st.st_mode):
        return NO_FOLLOW_READ_FLAGS
    if is_last:
        msg = f"Not a file or directory: {source}"
    else:
        msg = f"Source path {source} has a non-directory at {component}"
    raise ConfigurationError(msg)


def _open_component(name: str, *, dir_fd: int, source: Path, component: Path, is_last: bool) -> int:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError as e:
        msg = f"Source does not exist: {source}"
        raise ConfigurationError(msg) from e
    except OSError as e:
        msg = f"Cannot open source {source} at {component}: {e}"
        raise ConfigurationError(msg) from e

    flags = _component_open_flags(st, source=source, component=component, is_last=is_last)
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as e:
        # A component swapped for a symlink after the lstat above fails the open with ELOOP,
        # or with ENOTDIR when O_DIRECTORY is set alongside O_PATH on Linux.
        if e.errno in {errno.ELOOP, errno.ENOTDIR} and _is_symlink_now(name, dir_fd=dir_fd):
            raise _symlink_error(source, component) from e
        msg = f"Cannot open source {source} at {component}: {e}"
        raise ConfigurationError(msg) from e


def _is_symlink_now(name: str, *, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


@contextmanager
def open_source(path: Path) -> Generator[SourceHandle]:
    """Open a configured absolute source without following a symlink in any path component.

    Enter this at the start of a run and pass the handle to every later step, so a symlink
    the application plants at the source or at any parent directory cannot redirect the
    backup or the deletion of source files. The descriptors close when the block exits.
    A path that does not exist, contains a symlink, or is neither a regular file nor a
    directory raises ConfigurationError.

    Args:
        path (Path): The configured absolute source path.

    Yields:
        SourceHandle: The open source.
    """
    names = path.parts[1:]
    with ExitStack() as descriptors:
        # The root is its own parent, so a source of "/" still has a parent descriptor.
        root_flags = _TRAVERSE_OPEN_FLAGS if names else _DIR_OPEN_FLAGS
        parent_fd = current_fd = os.open(path.anchor, root_flags)
        descriptors.callback(os.close, current_fd)
        component = Path(path.anchor)
        for index, name in enumerate(names):
            component /= name
            parent_fd, current_fd = (
                current_fd,
                _open_component(
                    name,
                    dir_fd=current_fd,
                    source=path,
                    component=component,
                    is_last=index == len(names) - 1,
                ),
            )
            descriptors.callback(os.close, current_fd)

        yield SourceHandle(
            path=path,
            fd=current_fd,
            parent_fd=parent_fd,
            is_dir=stat.S_ISDIR(os.fstat(current_fd).st_mode),
        )


def _warn_if_sparse(file_stat: os.stat_result, *, path: Path) -> None:
    """Warn that a file is mostly holes, so an operator can see why a backup is slow or large.

    Args:
        file_stat (os.stat_result): The file's metadata.
        path (Path): The file's path, named in the warning.
    """
    allocated = file_stat.st_blocks * 512
    apparent = file_stat.st_size
    if (
        apparent >= _SPARSE_SIZE_RATIO * allocated
        and apparent - allocated >= _SPARSE_MIN_UNALLOCATED_BYTES
    ):
        logger.warning(
            f"{SPARSE_FILE_WARNING}: {path} "
            f"({apparent} bytes apparent, {allocated} bytes allocated)"
        )


def _add_from_descriptor(
    tar: tarfile.TarFile, *, fd: int, path: Path, arcname: str
) -> tarfile.TarInfo | None:
    """Add the inode behind `fd` as one member, with metadata and data from that descriptor.

    Returns:
        tarfile.TarInfo | None: The member added, or None if it was skipped.
    """
    tarinfo = tar.gettarinfo(arcname=arcname, fileobj=cast("IO[bytes]", _DescriptorFile(fd)))
    # Recheck the opened inode: the entry may have been swapped for a special file after the
    # walk listed it, and restore cannot extract one.
    if tarinfo is None or not (tarinfo.isreg() or tarinfo.islnk() or tarinfo.isdir()):
        logger.warning(f"{SKIPPED_SPECIAL_FILE_WARNING}: {escape_control_chars(path)}")
        return None
    logger.trace("Add to tar: {}", arcname)
    if tarinfo.isreg():
        # Only a file this large can qualify, which spares a second fstat for every other file.
        if tarinfo.size >= _SPARSE_MIN_UNALLOCATED_BYTES:
            _warn_if_sparse(os.fstat(fd), path=path)
        with open(fd, "rb", closefd=False) as fileobj:
            tar.addfile(tarinfo, fileobj)
    else:
        tar.addfile(tarinfo)
    return tarinfo


def add_regular_file(
    tar: tarfile.TarFile, *, fd: int, path: Path, arcname: str, record: bool
) -> ArchivedEntry | None:
    """Add an open regular file to the archive, reading metadata and data from its descriptor.

    Args:
        tar (tarfile.TarFile): The open archive.
        fd (int): Descriptor of the regular file.
        path (Path): The file's path, used in logs.
        arcname (str): The member name in the archive.
        record (bool): Whether to return what was archived, for cleanup after the backup.

    Returns:
        ArchivedEntry | None: The file as archived, or None if it was skipped or `record`
            is False.
    """
    read_stat = os.fstat(fd) if record else None
    if _add_from_descriptor(tar, fd=fd, path=path, arcname=arcname) is None or read_stat is None:
        return None
    return ArchivedEntry.from_stat(read_stat, compare_content=True)


@dataclass(frozen=True)
class EntrySelection:
    """Decide which entries of a directory walk the archive holds.

    Attributes:
        keep_file (ArchiveNameFilter): Decide by archive name whether to archive a
            non-directory entry.
        snapshot_names (frozenset[str]): Archive names of live SQLite files the archive
            holds as a snapshot instead. The walk skips them but records them, so cleanup
            deletes them with the rest of the source.
    """

    keep_file: ArchiveNameFilter
    snapshot_names: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _DirectoryWalk:
    """The settings shared by every level of one source walk."""

    tar: tarfile.TarFile
    selection: EntrySelection


def add_directory_contents(
    tar: tarfile.TarFile,
    *,
    dir_fd: int,
    dir_path: Path,
    arcname_prefix: str,
    selection: EntrySelection,
    record: bool,
) -> ArchivedEntry | None:
    """Recursively add every entry below an open directory, never following a symlink.

    Each entry is opened relative to its parent's descriptor with O_NOFOLLOW, and its
    archive metadata and data come from that descriptor. An entry swapped for a symlink
    mid-walk fails to open and is skipped instead of being read through the link. Every
    directory is walked; a file that the selection rejects is never opened.

    Args:
        tar (tarfile.TarFile): The open archive.
        dir_fd (int): Descriptor of the directory to walk.
        dir_path (Path): The directory's path, used in logs and filter paths.
        arcname_prefix (str): Archive name of the directory, or "" to add entries at the top.
        selection (EntrySelection): Which entries the archive holds.
        record (bool): Whether to return what was archived, for cleanup after the backup.
            A run that keeps its sources skips the record, which grows with every file.

    Returns:
        ArchivedEntry | None: The directory with everything archived below it, or None when
            `record` is False.
    """
    walk = _DirectoryWalk(tar=tar, selection=selection)
    root = ArchivedEntry.from_stat(os.fstat(dir_fd)) if record else None
    _walk_directory(
        walk, dir_fd=dir_fd, dir_path=dir_path, arcname_prefix=arcname_prefix, node=root
    )
    return root


def _walk_directory(
    walk: _DirectoryWalk,
    *,
    dir_fd: int,
    dir_path: Path,
    arcname_prefix: str,
    node: ArchivedEntry | None,
) -> None:
    # scandir's directory-entry type rules out symlinks and special files without a stat.
    with os.scandir(dir_fd) as listing:
        entries = sorted(listing, key=lambda entry: entry.name)
    for entry in entries:
        _add_entry(
            walk,
            dir_fd=dir_fd,
            entry=entry,
            path=dir_path / entry.name,
            arcname=f"{arcname_prefix}/{entry.name}" if arcname_prefix else entry.name,
            parent=node,
        )


def _open_entry(
    *,
    dir_fd: int,
    entry: os.DirEntry[str],
    path: Path,
    arcname: str,
    keep_file: ArchiveNameFilter,
) -> int | None:
    """Open a walk entry relative to its parent without following a symlink.

    Returns:
        int | None: The open descriptor, or None when the entry is not archived.
    """
    if entry.is_symlink():
        logger.warning(f"Skip backup of symlink: {escape_control_chars(path)}")
        return None
    # Skip FIFOs, sockets, and device nodes before opening them: opening a device can have
    # side effects, and a restore's "data" extraction filter rejects every special file.
    if not (entry.is_dir(follow_symlinks=False) or entry.is_file(follow_symlinks=False)):
        logger.warning(f"{SKIPPED_SPECIAL_FILE_WARNING}: {escape_control_chars(path)}")
        return None
    if entry.is_dir(follow_symlinks=False):
        return os.open(entry.name, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    if not keep_file(arcname):
        return None
    return os.open(entry.name, NO_FOLLOW_READ_FLAGS, dir_fd=dir_fd)


def _record_snapshot_file(*, dir_fd: int, name: str, parent: ArchivedEntry) -> None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISREG(st.st_mode) and parent.children is not None:
        parent.children[name] = ArchivedEntry.from_stat(st)


def _add_entry(
    walk: _DirectoryWalk,
    *,
    dir_fd: int,
    entry: os.DirEntry[str],
    path: Path,
    arcname: str,
    parent: ArchivedEntry | None,
) -> None:
    if arcname in walk.selection.snapshot_names and entry.is_file(follow_symlinks=False):
        if parent is not None:
            _record_snapshot_file(dir_fd=dir_fd, name=entry.name, parent=parent)
        return
    try:
        fd = _open_entry(
            dir_fd=dir_fd,
            entry=entry,
            path=path,
            arcname=arcname,
            keep_file=walk.selection.keep_file,
        )
    except OSError as e:
        if e.errno in _REPLACED_ERRNOS:
            logger.warning(f"Skip entry replaced during backup: {escape_control_chars(path)}")
            return
        raise
    if fd is None:
        return

    try:
        # Stat before the read, so a write that lands during the read keeps the file.
        read_stat = os.fstat(fd) if parent is not None else None
        added = _add_from_descriptor(walk.tar, fd=fd, path=path, arcname=arcname)
        if added is None:
            return
        node = None
        if parent is not None and parent.children is not None and read_stat is not None:
            node = parent.children[entry.name] = ArchivedEntry.from_stat(
                read_stat, compare_content=True
            )
        if added.isdir():
            _walk_directory(walk, dir_fd=fd, dir_path=path, arcname_prefix=arcname, node=node)
    finally:
        os.close(fd)


def delete_archived_entries(handle: SourceHandle, archived: ArchivedEntry | None) -> None:
    """Delete the parts of an opened source that the backup archived, and nothing else.

    Deletion goes through the descriptors opened at the start of the run, so it acts on the
    directory or file that was archived, whatever now sits at the path. Each archived file
    is unlinked only while its name still points at the inode the walk read, with the size
    and modification time the walk saw. Each archived
    directory is removed only once it is empty, so a file the filters left out, a symlink,
    a special file, or a file written after the walk keeps its directory. A source
    directory itself is never removed. A failure to remove one entry is logged and the rest
    are still removed, because the backup itself already succeeded.

    Args:
        handle (SourceHandle): The source opened for this run.
        archived (ArchivedEntry | None): What the walk archived from this source, or None
            when the backup left a file source out.
    """
    if archived is None:
        logger.info(f"Keep source the backup left out: {escape_control_chars(handle.path)}")
        return
    if handle.is_dir:
        _delete_children(dir_fd=handle.fd, directory=archived, path=handle.path)
        logger.info(f"Cleaned source: {escape_control_chars(handle.path)}")
        return
    if _delete_file(
        dir_fd=handle.parent_fd, name=handle.path.name, entry=archived, path=handle.path
    ):
        logger.info(f"Deleted source: {escape_control_chars(handle.path)}")


def _log_delete_failed(*, path: Path, error: OSError) -> None:
    logger.error(f"Failed to delete source entry {escape_control_chars(path)}: {error}")


def _log_replaced(path: Path) -> None:
    logger.warning(
        f"Keep source entry changed or replaced after the backup: {escape_control_chars(path)}"
    )


def _log_vanished(path: Path) -> None:
    logger.debug(f"Source entry already removed: {escape_control_chars(path)}")


def _is_unchanged(*, dir_fd: int, name: str, entry: ArchivedEntry, path: Path) -> bool:
    """Check by lstat that `name` still points at the inode the walk archived.

    Returns:
        bool: True if the entry is still the one archived; False if it is gone, replaced,
            or cannot be read.
    """
    try:
        current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        _log_vanished(path)
        return False
    except OSError as e:
        _log_delete_failed(path=path, error=e)
        return False
    if not entry.matches(current):
        _log_replaced(path)
        return False
    return True


def _delete_file(*, dir_fd: int, name: str, entry: ArchivedEntry, path: Path) -> bool:
    if not _is_unchanged(dir_fd=dir_fd, name=name, entry=entry, path=path):
        return False
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError as e:
        _log_delete_failed(path=path, error=e)
        return False
    return True


def _delete_children(*, dir_fd: int, directory: ArchivedEntry, path: Path) -> None:
    for name, child in (directory.children or {}).items():
        if child.is_dir:
            _delete_directory(dir_fd=dir_fd, name=name, entry=child, path=path / name)
        else:
            _delete_file(dir_fd=dir_fd, name=name, entry=child, path=path / name)


def _delete_directory(*, dir_fd: int, name: str, entry: ArchivedEntry, path: Path) -> None:
    try:
        child_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        _log_vanished(path)
        return
    except OSError as e:
        # O_NOFOLLOW and O_DIRECTORY fail on a directory swapped for a symlink or a file.
        if e.errno in _REPLACED_ERRNOS:
            _log_replaced(path)
        else:
            _log_delete_failed(path=path, error=e)
        return
    try:
        if not entry.matches(os.fstat(child_fd)):
            _log_replaced(path)
            return
        _delete_children(dir_fd=child_fd, directory=entry, path=path)
    finally:
        os.close(child_fd)

    if not _is_unchanged(dir_fd=dir_fd, name=name, entry=entry, path=path):
        return
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except OSError as e:
        if e.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            logger.debug(
                f"Keep source directory holding unarchived entries: {escape_control_chars(path)}"
            )
            return
        _log_delete_failed(path=path, error=e)
