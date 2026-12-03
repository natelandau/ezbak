"""Local-filesystem storage backend for backup operations."""

import errno
import glob
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from loguru import logger
from nclutils.utils import new_uid

from ezbak.backup import Backup, StorageLocation
from ezbak.checksums import MAX_SIDECAR_BYTES, SidecarTooLargeError, decode_sidecar, sidecar_name
from ezbak.config import BackupConfig
from ezbak.constants import (
    BACKUP_EXTENSION,
    COPY_CHUNK_SIZE,
    COPY_FSYNC_INTERVAL,
    StorageType,
)
from ezbak.exceptions import ConfigurationError, StorageDeleteError, StorageWriteError
from ezbak.logging import escape_control_chars
from ezbak.naming import backup_name_prefix
from ezbak.no_follow import NO_FOLLOW_DIRECTORY_FLAGS, open_regular_file
from ezbak.storage.base import StorageBackend

# O_EXCL refuses any existing name, a planted symlink included, and
# O_NOFOLLOW guards the same case on filesystems with weak O_EXCL semantics.
_CREATE_NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

# A found file another process deleted, or a link loop, is not a backup. Any other error means
# the directory cannot be read, which must never look like a directory without backups.
_NOT_A_BACKUP_ERRNOS = frozenset({errno.ENOENT, errno.ESTALE, errno.ELOOP})


def _publish_new_file(*, dst: Path, write: Callable[[BinaryIO], object], mode: int) -> None:
    """Write a fresh regular file and atomically publish it as `dst`, never following a link.

    Use this for every write into a storage directory, which other principals can write to.
    A failed or killed write never leaves a truncated file under the final name.

    Args:
        dst (Path): The final path to publish.
        write (Callable[[BinaryIO], object]): Writes the content into the open staging file.
        mode (int): Permission bits of the published file, whatever the umask.

    Raises:
        OSError: If the write or rename fails, or if `dst` is not the staged file after the
            rename; the staging file and any link or special file at `dst` are removed
            before raising.
    """
    # Unique per writer so concurrent backups to the same destination never clobber each
    # other's staging file; the leading dot keeps it out of the `{name}-*.tgz` index glob.
    tmp_dst = dst.with_name(f".{dst.name}.{new_uid(bits=64)}.partial")
    try:
        written = _write_staging_file(path=tmp_dst, write=write, mode=mode)
        tmp_dst.replace(dst)
        _require_published_file(dst=dst, written=written)
    except OSError:
        tmp_dst.unlink(missing_ok=True)
        raise


def _write_staging_file(
    *, path: Path, write: Callable[[BinaryIO], object], mode: int
) -> os.stat_result:
    """Create `path` exclusively with exactly `mode` and fill it.

    Args:
        path (Path): The staging path, which must not exist.
        write (Callable[[BinaryIO], object]): Writes the content into the open file.
        mode (int): Permission bits to set, whatever the umask.

    Returns:
        os.stat_result: The fstat of the written file, to check the published name against.
    """
    fd = os.open(path=path, flags=_CREATE_NEW_FILE_FLAGS, mode=0o600)
    with os.fdopen(fd=fd, mode="wb") as f:
        # The umask can only clear bits from the create mode, so set the mode exactly.
        os.fchmod(fd=f.fileno(), mode=mode)
        write(f)
        return os.fstat(f.fileno())


def _require_published_file(*, dst: Path, written: os.stat_result) -> None:
    """Raise unless `dst` is the file ezbak just wrote, removing it if it is not a regular file.

    A storage-directory writer can swap the staging file for a link between the
    write and the rename. Checking after the rename, not before, leaves no window
    in which the swapped name stays published.

    Args:
        dst (Path): The just-published path.
        written (os.stat_result): The fstat of the file ezbak wrote.

    Raises:
        OSError: If `dst` is a different file than the one ezbak wrote.
    """
    published = dst.lstat()
    # Positional: Python 3.15 makes samestat's parameters positional-only.
    if os.path.samestat(published, written):
        return
    # A regular file here is a concurrent writer's complete copy under the same
    # name, so leave it published; only a link or special file is removed.
    if not stat.S_ISREG(published.st_mode):
        dst.unlink(missing_ok=True)
    msg = (
        f"Refusing to publish '{dst}': it is not the file ezbak wrote "
        f"(expected device {written.st_dev} inode {written.st_ino}, "
        f"found device {published.st_dev} inode {published.st_ino})"
    )
    raise OSError(msg)


def copy_with_periodic_fsync(
    *,
    src: Path,
    dst: Path,
    mode: int,
    fsync_interval: int = COPY_FSYNC_INTERVAL,
    chunk_size: int = COPY_CHUNK_SIZE,
) -> None:
    """Copy `src` to `dst`, forcing dirty pages to storage every `fsync_interval` bytes.

    NFS has no per-cgroup writeback accounting, so a memory-limited container
    copying a large archive to an NFS destination accumulates dirty page cache
    charged to its cgroup until the kernel OOM-kills it; periodic fsync caps the
    dirty footprint at the interval size regardless of archive size. The final
    fsync also guarantees the archive is durable before the copy is reported
    successful.

    The copy is published with `_publish_new_file`, so a truncated archive never
    appears under the final backup name, where the next index would treat it as
    the newest backup and hand it to a restore.

    Args:
        src (Path): Source file to copy.
        dst (Path): Destination path for the copy.
        mode (int): Permission bits of the copy, whatever the umask.
        fsync_interval (int): Bytes written between forced flushes.
        chunk_size (int): Bytes read per iteration.
    """
    with src.open("rb") as fsrc:
        _publish_new_file(
            dst=dst,
            write=lambda fdst: _write_chunks_with_fsync(
                src=fsrc, dst=fdst, fsync_interval=fsync_interval, chunk_size=chunk_size
            ),
            mode=mode,
        )


def _write_chunks_with_fsync(
    *, src: BinaryIO, dst: BinaryIO, fsync_interval: int, chunk_size: int
) -> None:
    """Stream `src` into `dst` in chunks, fsyncing every `fsync_interval` bytes.

    Args:
        src (BinaryIO): Open source file.
        dst (BinaryIO): Open destination file.
        fsync_interval (int): Bytes written between forced flushes.
        chunk_size (int): Bytes read per iteration.
    """
    unsynced = 0
    while chunk := src.read(chunk_size):
        dst.write(chunk)
        unsynced += len(chunk)
        if unsynced >= fsync_interval:
            dst.flush()
            os.fsync(dst.fileno())
            unsynced = 0
    dst.flush()
    os.fsync(dst.fileno())


def _create_storage_directory(*, path: Path, mode: int) -> None:
    """Create a storage directory with `mode`, leaving one another task created alone.

    Args:
        path (Path): The directory to create, with any missing parents.
        mode (int): Permission bits to set, whatever the umask.

    Raises:
        FileExistsError: If something other than a directory is at `path`.
    """
    try:
        path.mkdir(mode=mode, parents=True)
    except FileExistsError:
        if path.is_dir():
            return
        raise

    # Use one descriptor for the check and the change, so a swapped-in link is never followed
    fd = os.open(path=path, flags=NO_FOLLOW_DIRECTORY_FLAGS)
    try:
        created_mode = stat.S_IMODE(os.fstat(fd).st_mode)
        # A mode change can drop the setgid bit, so make one only when the umask cleared bits
        if created_mode & 0o777 == mode:
            return
        # The path can name another directory by now; widening one that holds files exposes them
        if os.listdir(fd):  # ruff:ignore[os-listdir]
            logger.warning(
                f"Storage directory '{path}' is not empty right after its creation, so its mode "
                f"stays {created_mode:04o} (expected {mode:04o})"
            )
            return
        inherited_setgid = created_mode & stat.S_ISGID
        os.fchmod(fd=fd, mode=mode | inherited_setgid)
        # Linux drops the bit without an error when the user is outside the directory's group
        if inherited_setgid and not os.fstat(fd).st_mode & stat.S_ISGID:
            logger.warning(
                f"Storage directory '{path}' lost the setgid bit of its parent, so backups in it "
                "do not inherit its group"
            )
    finally:
        os.close(fd)


class LocalBackend(StorageBackend):
    """Back up to and manage archives on local filesystem directories."""

    storage_type = StorageType.LOCAL

    def __init__(self, settings: BackupConfig) -> None:
        """Treat every configured storage directory as usable until creating one fails.

        Args:
            settings (BackupConfig): The validated backup configuration.
        """
        super().__init__(settings)
        self._unusable_storage_paths: list[Path] = []

    @property
    def _storage_paths(self) -> list[Path]:
        """Configured storage directories, without those that could not be created.

        Returns:
            list[Path]: The storage directories to index and write.

        Raises:
            ConfigurationError: If no storage paths are configured.
        """
        if not self.settings.storage_paths:
            msg = "Local storage needs at least one storage path, got none"
            raise ConfigurationError(msg)
        return [
            path for path in self.settings.storage_paths if path not in self._unusable_storage_paths
        ]

    def create_storage_directories(self) -> list[Path]:
        """Create each missing storage directory with the mode derived from the backup file mode.

        Call this before any other operation, and report the returned paths as failed. Later
        operations leave them out, so one unusable path does not block the others.

        Returns:
            list[Path]: The storage directories that could not be created.
        """
        unusable_storage_paths: list[Path] = []
        for storage_path in self._storage_paths:
            try:
                if not storage_path.exists():
                    _create_storage_directory(
                        path=storage_path, mode=self.settings.storage_directory_mode
                    )
            except OSError as e:
                logger.error(f"Cannot use local storage path '{storage_path}': {e}")
                unusable_storage_paths.append(storage_path)
        self._unusable_storage_paths.extend(unusable_storage_paths)
        return unusable_storage_paths

    def index(self) -> list[StorageLocation]:
        """Scan each configured storage directory for matching backup files.

        Returns:
            list[StorageLocation]: One storage location per usable storage path.
        """
        # A set name containing "/" lives in a subdirectory, so filter on the name as the set
        # spells it, not the bare filename. Take the directory from the set name rather than the
        # found path, which the glob normalizes ("./app" matches as "app").
        set_directory = self._set_name.rpartition("/")[0]
        name_prefix = f"{set_directory}/" if set_directory else ""
        locations: list[StorageLocation] = []
        for storage_path in self._storage_paths:
            logger.trace(f"Indexing: {storage_path}")
            _require_listable(directory=storage_path / set_directory, storage_path=storage_path)
            # The glob only narrows the scan; `_backup_names` decides which files belong to the
            # set. A plain glob, not a filter that follows links, so every symlink at a backup
            # name, dangling or not, reaches the warning in `_is_regular_file`.
            found_files = list(
                storage_path.glob(
                    f"{glob.escape(backup_name_prefix(self._set_name))}*.{BACKUP_EXTENSION}"
                )
            )
            files_by_name = {f"{name_prefix}{f.name}": f for f in found_files}
            found_files = [
                files_by_name[n]
                for n in self._backup_names(list(files_by_name))
                if _is_regular_file(files_by_name[n])
                and _is_inside_storage(path=files_by_name[n], storage_path=storage_path)
            ]
            location = self._build_storage_location(
                storage_path=storage_path,
                backups=[
                    Backup(
                        storage_type=StorageType.LOCAL,
                        name=x.name,
                        path=x,
                        storage_path=storage_path,
                        tz=self.settings.tz,
                    )
                    for x in found_files
                ],
            )
            logger.debug(f"Indexed {len(location.backups)} existing backups in '{storage_path}'")
            for backup in location.backups:
                logger.trace(f"Indexed: {backup}")
            locations.append(location)

        return locations

    def write_locations(self) -> list[StorageLocation]:
        """Return one destination per usable storage directory, without scanning them.

        Returns:
            list[StorageLocation]: One naming context per usable storage path.
        """
        return [
            self._build_storage_location(storage_path=storage_path, backups=[])
            for storage_path in self._storage_paths
        ]

    def write(
        self, *, tmp_backup: Path, storage_location: StorageLocation, checksum: str | None
    ) -> Backup:
        """Copy the staged archive into the storage directory.

        Args:
            tmp_backup (Path): The staged archive to copy.
            storage_location (StorageLocation): The destination directory and naming context.
            checksum (str | None): Precomputed hex SHA-256 to store as a sidecar, or
                None to skip sidecar creation.

        Returns:
            Backup: The created backup.

        Raises:
            StorageWriteError: If the storage location has no directory or the copy fails.
        """
        if storage_location.storage_path is None:
            msg = f"Local write needs a storage directory, got none for '{storage_location.name}'"
            raise StorageWriteError(msg)
        backup_name = storage_location.generate_new_backup_name()
        backup_path = Path(storage_location.storage_path) / backup_name
        # Build the Backup first: an unknown tz raises here, before an archive is left behind
        backup = Backup(
            storage_type=StorageType.LOCAL,
            name=backup_path.name,
            path=backup_path,
            storage_path=storage_location.storage_path,
            tz=self.settings.tz,
        )
        logger.debug(f"Copy tmp backup to local: {backup_path}")
        try:
            copy_with_periodic_fsync(
                src=tmp_backup, dst=backup_path, mode=self.settings.backup_file_mode
            )
        except OSError as e:
            msg = f"Local write failed for '{backup_path}': {e}"
            logger.error(msg)
            raise StorageWriteError(msg) from e
        logger.info(f"Created: {backup_path}")

        self._store_sidecar(backup=backup, checksum=checksum)
        return backup

    def delete(self, backup: Backup) -> bool:
        """Unlink a local backup file, tolerating one already removed elsewhere.

        Also removes the archive's .sha256 sidecar, best-effort and idempotent
        for a backup with no sidecar.

        Args:
            backup (Backup): The backup whose file should be removed.

        Returns:
            bool: True if the file was unlinked, False if it was already gone.

        Raises:
            StorageDeleteError: If the backup has no file path.
        """
        path = backup.path
        if path is None:
            msg = f"Local delete needs a file path, got none for backup '{backup.name}'"
            raise StorageDeleteError(msg)
        # Catch instead of missing_ok so the whole job does not abort when another
        # process already pruned this file from a shared storage location. Catch the
        # broader OSError (not just FileNotFoundError) so an NFS stale handle (ESTALE,
        # errno 116) degrades to a warning instead of aborting the job.
        try:
            path.unlink()
            logger.info(f"Deleted: {escape_control_chars(path)}")
            self._remove_sidecar(backup)
        except OSError as e:
            logger.warning(
                f"Missing, not deleted: {escape_control_chars(path)} (errno={e.errno}: {e.strerror})"
            )
            # Forensics for shared-storage cache skew: if the directory listing still
            # shows this file after the unlink proved it gone, the client mount cache
            # is serving a stale 'present' view rather than racing a live delete.
            try:
                parent = path.parent
                still_listed = path.name in {p.name for p in parent.iterdir()}
                logger.debug(
                    f"Post-failure check: exists()={path.exists()}, "
                    f"present_in_parent_listing={still_listed}, parent={parent}"
                )
            except OSError as check_error:
                logger.debug(f"Post-failure check failed: {check_error}")
            return False
        return True

    def _write_sidecar(self, *, backup: Backup, content: str) -> None:
        """Write the sidecar file next to a local archive; a failure warns and is tolerated.

        Args:
            backup (Backup): The backup the sidecar belongs to.
            content (str): The sidecar file content.
        """
        if backup.path is None:
            return
        sidecar_path = backup.path.parent / sidecar_name(backup.path.name)
        try:
            _publish_new_file(
                dst=sidecar_path,
                write=lambda f: f.write(content.encode()),
                mode=self.settings.backup_file_mode,
            )
        except OSError as e:
            # Best-effort: the archive is intact, just unverifiable later.
            logger.warning(f"Failed to write checksum sidecar '{sidecar_path}': {e}")

    def _remove_sidecar(self, backup: Backup) -> None:  # ruff:ignore[no-self-use]
        """Remove the checksum sidecar next to a local archive; tolerate its absence.

        Args:
            backup (Backup): The backup whose sidecar should be removed.
        """
        if backup.path is None:
            return
        sidecar_path = backup.path.parent / sidecar_name(backup.path.name)
        try:
            sidecar_path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Failed to delete checksum sidecar '{sidecar_path}': {e}")

    def delete_many(self, backups: list[Backup]) -> list[Backup]:
        """Delete each local backup individually.

        Args:
            backups (list[Backup]): The backups to remove.

        Returns:
            list[Backup]: The backups confirmed removed from disk.
        """
        logger.debug(f"Deleting {len(backups)} local backups")
        return [backup for backup in backups if self.delete(backup)]

    def prepare_for_restore(self, backup: Backup) -> Path | None:  # ruff:ignore[no-self-use]
        """Return the on-disk path of a local backup.

        Args:
            backup (Backup): The backup to restore.

        Returns:
            Path | None: The local archive path.
        """
        logger.info(f"Restoring backup from local: {backup.logging_name}")
        return backup.path

    def archive_size(self, backup: Backup) -> int | None:  # ruff:ignore[no-self-use]
        """Return the size of a local archive, or None if it cannot be read.

        Args:
            backup (Backup): The backup to measure.

        Returns:
            int | None: The archive size in bytes, or None if it is absent or unreadable.
        """
        if backup.path is None:
            return None
        try:
            # Open it: the size of an archive this user cannot read is still visible
            with open_regular_file(backup.path) as f:
                return os.fstat(f.fileno()).st_size
        except OSError as e:
            logger.warning(f"Could not read the size of '{backup.logging_name}': {e}")
            return None

    def _read_sidecar(self, backup: Backup) -> str | None:  # ruff:ignore[no-self-use]
        """Return the raw sidecar content next to a local archive, or None if unreadable.

        Args:
            backup (Backup): The backup to look up.

        Returns:
            str | None: The sidecar content, or None if it is absent or unreadable.
        """
        if backup.path is None:
            return None
        sidecar_path = backup.path.parent / sidecar_name(backup.path.name)
        logger.trace(f"Reading checksum sidecar '{sidecar_path}'")
        try:
            with open_regular_file(sidecar_path) as f:
                return decode_sidecar(f.read(MAX_SIDECAR_BYTES + 1))
        except FileNotFoundError:
            logger.trace(f"No checksum sidecar at '{sidecar_path}'")
            return None
        except (OSError, UnicodeDecodeError, SidecarTooLargeError) as e:
            # The decode errors are ValueErrors, not OSErrors, so they need their own
            # clause: a bit-rotted or oversized sidecar must warn and proceed, not crash
            # the restore.
            logger.warning(f"Could not read checksum sidecar '{sidecar_path}': {e}")
            return None


def _require_listable(*, directory: Path, storage_path: Path) -> None:
    """Raise if a set's backups cannot be listed, which `Path.glob` reports as no matches.

    Args:
        directory (Path): The directory that holds a set's backups.
        storage_path (Path): The storage directory that is or contains `directory`.
    """
    try:
        with os.scandir(directory) as entries:
            # A network filesystem can open a directory and then fail to read its entries
            for _ in entries:
                pass
    except FileNotFoundError:
        # A set name with a "/" can have no subdirectory yet, but the storage directory must exist
        storage_path.stat()


def _is_inside_storage(*, path: Path, storage_path: Path) -> bool:
    """Return True if `path` resolves to a file inside `storage_path`, warning otherwise.

    A set name with a "/" is indexed in a subdirectory of storage. `_is_regular_file` and
    the no-follow open only check the last path component, so a subdirectory replaced by a
    symlink would otherwise point a restore at a directory outside storage.

    Args:
        path (Path): A backup file found by the index glob.
        storage_path (Path): The storage directory that was searched.

    Returns:
        bool: True if `path` lies inside `storage_path` once symlinks are resolved.

    Raises:
        OSError: If the location cannot be read.
    """
    # Outside the try: a missing or stale storage directory is a failure, not a skipped file
    storage_resolved = storage_path.resolve(strict=True)
    try:
        resolved = path.resolve(strict=True)
    except OSError as e:
        if e.errno not in _NOT_A_BACKUP_ERRNOS:
            raise
        logger.warning(f"Skipping '{escape_control_chars(path)}': cannot resolve its location: {e}")
        return False
    if resolved.is_relative_to(storage_resolved):
        return True
    logger.warning(
        f"Skipping '{escape_control_chars(path)}': it resolves to '{escape_control_chars(resolved)}', outside '{storage_resolved}'"
    )
    return False


def _is_regular_file(path: Path) -> bool:
    """Return True if `path` is a regular file itself, warning about anything else.

    A link in a storage directory could point a restore at any file the container can read,
    so only a regular file at the name is a backup.

    Args:
        path (Path): A file found by the index glob.

    Returns:
        bool: True if `path` is a regular file and not a link to one.

    Raises:
        OSError: If the file type cannot be read.
    """
    try:
        mode = path.lstat().st_mode
    except OSError as e:
        if e.errno not in _NOT_A_BACKUP_ERRNOS:
            raise
        logger.warning(f"Skipping '{escape_control_chars(path)}': cannot read its file type: {e}")
        return False
    if stat.S_ISREG(mode):
        return True
    logger.warning(
        f"Skipping '{escape_control_chars(path)}': expected a regular file, not a symlink or special file"
    )
    return False
