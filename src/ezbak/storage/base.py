"""Abstract storage backend interface shared by all backup storage kinds."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar

from loguru import logger

from ezbak.backup import Backup, StorageLocation
from ezbak.checksums import format_sidecar, is_sidecar, parse_sidecar
from ezbak.config import BackupConfig
from ezbak.constants import StorageType
from ezbak.exceptions import ConfigurationError
from ezbak.logging import escape_control_chars
from ezbak.naming import build_backup_name, parse_backup_filename


class StorageBackend(ABC):
    """Common interface for a single backup storage kind.

    Concrete backends implement the archive operations (index, write, delete,
    prepare_for_restore) plus three small sidecar primitives (`_write_sidecar`,
    `_read_sidecar`, `_remove_sidecar`) that do only raw byte I/O. The checksum
    sidecar policy, when to write one, how to name, format, and parse it, and how
    to keep sidecars out of the backup index, lives here so every backend shares
    one implementation and a new backend cannot silently diverge.
    """

    storage_type: ClassVar[StorageType]

    def __init__(self, settings: BackupConfig) -> None:
        """Store the settings shared by every storage operation.

        Args:
            settings (BackupConfig): The validated backup configuration.

        Raises:
            ConfigurationError: If no backup name is configured.
        """
        if not settings.name:
            msg = "A storage backend needs a backup name, got none"
            raise ConfigurationError(msg)
        self.settings = settings
        # Every storage operation is scoped to this one set
        self._set_name: str = settings.name

    def _build_storage_location(
        self, *, storage_path: str | Path | None, backups: list[Backup]
    ) -> StorageLocation:
        """Assemble a StorageLocation with its backups sorted oldest to newest.

        Args:
            storage_path (str | Path | None): The path or bucket prefix the backups live under.
            backups (list[Backup]): The discovered backups to organize.

        Returns:
            StorageLocation: The populated, sorted storage location.
        """
        return StorageLocation(
            name=self._set_name,
            storage_path=storage_path,
            storage_type=self.storage_type,
            backups=sorted(backups, key=lambda x: x.zoned_datetime),
        )

    def _backup_names(self, names: list[str]) -> list[str]:
        """Keep only the discovered names that are backups of this set.

        Drop checksum sidecars, so a `.sha256` is never counted against retention. Skip another
        set's backups, so a set never lists, restores, or prunes a set whose name it prefixes.
        Skip names with no valid backup timestamp, so a foreign file in a storage location
        cannot stop every list, prune, and restore.

        Args:
            names (list[str]): The discovered names, relative to the storage location.

        Returns:
            list[str]: The names that are backups of this set.
        """
        backups: list[str] = []
        for name in names:
            if is_sidecar(name):
                continue
            parsed = parse_backup_filename(name)
            if parsed is None:
                expected = build_backup_name(name="{name}", timestamp="YYYYMMDDTHHMMSSZ")
                logger.warning(
                    f"Skipping '{escape_control_chars(name)}': not a backup filename, expected '{expected}' "
                    "with a real date and time"
                )
            elif parsed.set_name == self._set_name:
                backups.append(name)
            else:
                logger.trace(
                    f"Skipping '{escape_control_chars(name)}': it belongs to backup set '{escape_control_chars(parsed.set_name)}'"
                )
        return backups

    def get_checksum(self, backup: Backup) -> str | None:
        """Return the expected hex SHA-256 for a backup, or None when no usable sidecar exists.

        Fetch the raw sidecar via the backend primitive and parse it here, so
        every backend agrees on the sidecar format. A missing, unreadable, or
        malformed sidecar yields None, so restore verification degrades to
        warn-and-proceed rather than failing.

        Args:
            backup (Backup): The backup to look up.

        Returns:
            str | None: The stored digest, or None when unavailable.
        """
        content = self._read_sidecar(backup)
        return parse_sidecar(content) if content is not None else None

    def _store_sidecar(self, *, backup: Backup, checksum: str | None) -> None:
        """Write the checksum sidecar for a freshly stored archive, when enabled.

        A None checksum means checksums are disabled, so do nothing. The backend
        primitive swallows write failures, since the archive is intact and only
        its later verifiability is lost.

        Args:
            backup (Backup): The just-created backup the sidecar belongs to.
            checksum (str | None): The archive's hex SHA-256, or None to skip.
        """
        if checksum is None:
            return
        logger.trace(f"Writing checksum sidecar for '{backup.logging_name}': {checksum}")
        self._write_sidecar(
            backup=backup,
            content=format_sidecar(digest=checksum, archive_name=backup.name),
        )

    @abstractmethod
    def index(self) -> list[StorageLocation]:
        """Discover existing backups and organize them into storage locations."""

    @abstractmethod
    def write_locations(self) -> list[StorageLocation]:
        """Return the destinations to write to, derived from configuration alone.

        Implementations must not enumerate stored backups, so a destination whose
        listing failed can still be written to; listing and writing are separate
        requests. The returned locations carry no backups, so a generated name is
        disambiguated against nothing.
        """

    @abstractmethod
    def write(
        self, *, tmp_backup: Path, storage_location: StorageLocation, checksum: str | None
    ) -> Backup:
        """Store the staged archive under a freshly generated name and return its Backup.

        Implementations store the archive, build its Backup, then call
        `self._store_sidecar(backup=..., checksum=checksum)` so the sidecar
        policy stays shared.

        Args:
            tmp_backup (Path): The staged archive to store.
            storage_location (StorageLocation): The destination and naming context.
            checksum (str | None): Precomputed hex SHA-256 to store as a sidecar, or
                None to skip sidecar creation.
        """

    @abstractmethod
    def delete(self, backup: Backup) -> bool:
        """Delete a single backup and report whether it was confirmed removed."""

    @abstractmethod
    def delete_many(self, backups: list[Backup]) -> list[Backup]:
        """Delete several backups and return the ones confirmed removed from storage."""

    @abstractmethod
    def archive_size(self, backup: Backup) -> int | None:
        """Return the stored archive's size in bytes, or None if it cannot be read.

        Never raise: an unreadable size must make the caller treat the archive as
        unknown, never as a match.
        """

    @abstractmethod
    def prepare_for_restore(self, backup: Backup) -> Path | None:
        """Return a local path to the backup archive, or None if it cannot be retrieved."""

    def cleanup_restore_artifact(self, path: Path) -> None:  # ruff:ignore[empty-method-without-abstract-decorator]
        """Reclaim any staging copy `prepare_for_restore` created for `path`.

        Default no-op: a backend whose `prepare_for_restore` returns the stored
        archive itself must not delete it. A backend that stages a downloaded
        copy overrides this so repeated restores (a cron restore container) do
        not accumulate one archive-sized file per run.
        """

    @abstractmethod
    def _write_sidecar(self, *, backup: Backup, content: str) -> None:
        """Persist sidecar `content` alongside `backup`'s archive.

        Best-effort: warn and swallow any storage error, never raise. The
        archive is already written, so only later verifiability is at stake.
        """

    @abstractmethod
    def _read_sidecar(self, backup: Backup) -> str | None:
        """Return the raw sidecar content for `backup`, or None if absent or unreadable.

        Never raise: a missing or unreadable sidecar must degrade to None so
        restore verification warns and proceeds.
        """

    @abstractmethod
    def _remove_sidecar(self, backup: Backup) -> None:
        """Delete `backup`'s sidecar, best-effort and idempotent for an absent one.

        Never raise: warn and swallow any storage error.
        """
