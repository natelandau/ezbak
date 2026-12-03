"""Typed backup configuration schema for ezbak.

Single source of truth for every ezbak option. Library callers construct this directly and never trigger environment loading. The CLI and container adapters build ``EnvConfig`` (a subclass in ``ezbak.env``), which populates these same fields from ``EZBAK_``-prefixed environment variables and ``.env`` files.
"""

from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self, TypeVar, cast

from pydantic import BaseModel, BeforeValidator, Field, PrivateAttr, model_validator

from ezbak.constants import (
    BACKUP_FILE_MODES,
    BACKUP_FILE_MODES_TEXT,
    DEFAULT_BACKUP_FILE_MODE,
    DEFAULT_COMPRESSION_LEVEL,
    BackupType,
    LogLevel,
)
from ezbak.retention import RetentionPolicyManager
from ezbak.sqlite import (
    containing_source_paths,
    is_sqlite_path_pattern,
    static_pattern_prefix,
    unusable_pattern_component,
)

if TYPE_CHECKING:
    from collections.abc import Callable

E = TypeVar("E", bound=Enum)


def make_enum_coercer(
    enum_cls: type[E],
    *,
    error_label: str,
    transform: Callable[[str], str] = str.lower,
) -> Callable[[str | E | None], E | None]:
    """Build a pydantic BeforeValidator that coerces a string into an enum member.

    Centralize the shared coercion shape (pass through None and existing members, normalize case, raise a uniform error) so each enum-typed setting declares only what differs: the enum and the case transform.

    Args:
        enum_cls (type[E]): The enum the value must resolve to.
        error_label (str): Human-readable name used in the error message.
        transform (Callable[[str], str]): Case normalizer applied before lookup. Defaults to str.lower.

    Returns:
        Callable[[str | E | None], E | None]: A validator for use with pydantic BeforeValidator.
    """

    def coerce(value: str | E | None) -> E | None:
        if value is None:
            return None
        if isinstance(value, enum_cls):
            return value
        # value is a str here; cast tells the type checker so, since it cannot narrow the
        # TypeVar isinstance above on its own. No runtime effect.
        try:
            return enum_cls(transform(cast("str", value)))
        except ValueError as e:
            msg = f"Invalid {error_label}: must be one of {[x.value for x in enum_cls]}"
            raise ValueError(msg) from e

    return coerce


coerce_log_level = make_enum_coercer(LogLevel, error_label="log level", transform=str.upper)

S3ServerSideEncryption = Literal["AES256", "aws:kms"]


def blank_to_none(value: object) -> object:
    """Treat a blank setting as unset, so an empty entry in a .env template is not a value.

    Pass any other value through unchanged, so pydantic reports a wrong type as a
    validation error.

    Args:
        value (object): The raw setting.

    Returns:
        object: None for a blank or whitespace-only string, otherwise the value unchanged.
    """
    if isinstance(value, str) and not value.strip():
        return None
    return value


def coerce_backup_file_mode(value: object) -> int:
    """Parse a backup file mode, reading a string as octal the way chmod does.

    Reject any mode that grants more than read to the group or others, so a mistyped mode
    stops the run at startup instead of exposing backups.

    Args:
        value (object): The raw setting. None or a blank string means the default.

    Returns:
        int: One of BACKUP_FILE_MODES.

    Raises:
        ValueError: If the value is not one of BACKUP_FILE_MODES.
    """
    value = blank_to_none(value)
    if value is None:
        return DEFAULT_BACKUP_FILE_MODE

    mode = value
    # int() alone also accepts signs and underscores
    if isinstance(value, str) and re.fullmatch(pattern=r"(0o?)?[0-7]{3}", string=value.strip()):
        mode = int(value, base=8)
    if not isinstance(mode, int) or mode not in BACKUP_FILE_MODES:
        msg = (
            f"Invalid backup_file_mode {value!r}: expected an octal mode, "
            f"one of {BACKUP_FILE_MODES_TEXT}"
        )
        # pydantic reports only a ValueError as a validation error
        raise ValueError(msg)
    return mode


def coerce_path_list(value: list[str] | str | None) -> list[Path]:
    """Coerce the path list to a list of Path objects.

    Blank or whitespace-only entries are skipped rather than resolved to the current working directory.

    Args:
        value (list[str] | str | None): The path list to validate.

    Returns:
        list[Path]: The validated path list.
    """
    if value is None:
        return []

    if isinstance(value, str):
        return [Path(x.strip()).expanduser().absolute() for x in value.split(",") if x.strip()]

    return [Path(str(path).strip()).expanduser().absolute() for path in value if str(path).strip()]


def coerce_sqlite_path_list(value: list[str] | str | None) -> list[Path]:
    """Coerce sqlite path entries, leaving relative glob patterns relative.

    Literal entries are resolved exactly as every other path option is. A relative pattern
    is left alone because it is anchored to each configured source path at expansion time;
    resolving it against the process working directory here would point it somewhere the
    operator never named, and in a container that is whatever the image happened to set.

    Args:
        value (list[str] | str | None): The raw entries, or a comma-separated string.

    Returns:
        list[Path]: The coerced entries.
    """
    if value is None:
        return []

    raw = value.split(",") if isinstance(value, str) else [str(item) for item in value]

    coerced: list[Path] = []
    for item in raw:
        text = item.strip()
        if not text:
            continue
        path = Path(text).expanduser()
        coerced.append(path if is_sqlite_path_pattern(path) else path.absolute())

    return coerced


def validate_sqlite_path(entry: Path, *, source_paths: list[Path]) -> None:
    """Reject a sqlite path entry that cannot produce a placeable snapshot.

    Fail here, when the config is built, rather than mid-backup: an orchestrator can act on a
    container that refuses to start, but a scheduled run that dies halfway leaves a service
    with no archive and nothing obvious to look at.

    Args:
        entry (Path): The configured sqlite path, literal or pattern.
        source_paths (list[Path]): The configured backup source paths.

    Raises:
        ValueError: If the entry cannot be expanded or placed in the archive.
    """
    # Containment is decided with is_relative_to, which is purely lexical, so a '..' would
    # look like it sits inside a source path and then be archived under an arcname holding
    # '..' that the restore's data filter refuses to extract.
    if ".." in entry.parts:
        msg = f"sqlite path '{entry}' contains a '..' component; give the path it points at instead"
        raise ValueError(msg)

    if not is_sqlite_path_pattern(entry):
        matches = containing_source_paths(entry, source_paths=source_paths)
        if not matches:
            msg = f"sqlite path '{entry}' is not inside any configured source path"
            raise ValueError(msg)
        if len(matches) > 1:
            listed = ", ".join(f"'{m}'" for m in matches)
            msg = f"sqlite path '{entry}' is inside more than one source path ({listed})"
            raise ValueError(msg)
        return

    offending = unusable_pattern_component(entry)
    if offending is not None:
        msg = (
            f"sqlite path pattern '{entry}' has an unusable component '{offending}': "
            f"'**' must be a whole path component"
        )
        raise ValueError(msg)

    # Only an absolute pattern has a directory worth checking. A relative one is anchored to
    # the source paths, and its matches are checked as they are found.
    prefix = static_pattern_prefix(entry) if entry.is_absolute() else None
    if prefix is not None and not prefix.is_dir():
        msg = (
            f"sqlite path pattern '{entry}' is rooted at '{prefix}', "
            f"which is not an existing directory"
        )
        raise ValueError(msg)


class BackupConfig(BaseModel):
    """Validated configuration for a set of ezbak backups.

    Build this to describe what to back up, where to store it, and how to name, retain, and restore it. Pass the instance to ``EZBak``.
    """

    name: str | None = None
    source_paths: Annotated[list[Path] | None, BeforeValidator(coerce_path_list)] = Field(
        default_factory=list
    )
    storage_paths: Annotated[list[Path] | None, BeforeValidator(coerce_path_list)] = Field(
        default_factory=list
    )
    # Databases to snapshot through SQLite's online-backup API rather than copy as files. A
    # literal entry must sit inside exactly one source path: the snapshot replaces the live
    # file at the same position in the archive, and its journal siblings are excluded from the
    # walk. A glob pattern is exempt from that containment check at this point; only its static
    # directory prefix, if any, must exist, since containment is enforced per match once the
    # pattern is expanded.
    sqlite_paths: Annotated[list[Path] | None, BeforeValidator(coerce_sqlite_path_list)] = Field(
        default_factory=list
    )

    strip_source_paths: bool = False
    delete_source_after_backup: bool = False
    exclude_regex: str | None = None
    include_regex: str | None = None
    compression_level: int = DEFAULT_COMPRESSION_LEVEL
    # Master switch for the .sha256 sidecar feature. When True, ezbak writes a sidecar
    # next to each new backup and verifies an archive against its sidecar on restore.
    # When False, ezbak neither writes nor verifies checksums.
    use_checksums: bool = True
    # Write no archive to a storage location whose newest backup has the same checksum.
    # Archives are deterministic, so equal checksums mean equal content.
    skip_unchanged: bool = False
    # Mode of new archives and checksum files in local storage, whatever the umask
    backup_file_mode: Annotated[int, BeforeValidator(coerce_backup_file_mode)] = (
        DEFAULT_BACKUP_FILE_MODE
    )

    # A keep rule is a non-negative count; 0 keeps nothing, None disables the rule.
    # ge=0 rejects a negative value (e.g. a mistyped EZBAK_KEEP_* env var) at
    # construction rather than letting it silently prune the wrong backups via
    # slice semantics.
    keep_last: int | None = Field(default=None, ge=0)
    keep_minutely: int | None = Field(default=None, ge=0)
    keep_hourly: int | None = Field(default=None, ge=0)
    keep_daily: int | None = Field(default=None, ge=0)
    keep_weekly: int | None = Field(default=None, ge=0)
    keep_monthly: int | None = Field(default=None, ge=0)
    keep_yearly: int | None = Field(default=None, ge=0)

    cron: str | None = None
    tz: str | None = None
    log_level: Annotated[LogLevel, BeforeValidator(coerce_log_level)] = LogLevel.INFO
    log_file: str | Path | None = None
    log_prefix: str | None = None

    restore_path: str | Path | None = None
    restore_date: str | None = None
    clean_before_restore: bool = False
    # A pre-start restore on a fresh deployment has no backup yet. When set, the CLI and
    # container treat "no backup matched" as a successful no-op instead of a failure, so an
    # orchestrator can still start the job. A real download or extract failure still fails.
    # Library callers get the same signal from a RestoreOutcome.NO_BACKUP return.
    skip_if_no_backup: bool = False
    # Skip the restore when the target already holds data, so a pre-start restore never
    # overlays live state with an older snapshot. clean_before_restore bypasses this (an
    # explicit replace). "Populated" ignores RESTORE_POPULATED_IGNORE_FILENAMES and ezbak's
    # own staging dirs; restore_backup() then returns RestoreOutcome.SKIPPED_POPULATED.
    skip_restore_if_populated: bool = False
    chown_uid: int | None = None
    chown_gid: int | None = None

    # Default None so boto3's credential chain stays intact: an omitted pair defers to an
    # EC2 instance profile, EKS IRSA, an ECS task role, AWS_* variables, or
    # ~/.aws/credentials. Set both or neither; a half-set pair is rejected at init.
    aws_access_key: str | None = None
    aws_s3_bucket_name: str | None = None
    aws_s3_bucket_prefix: str | None = None
    aws_secret_key: str | None = None
    # Default None so boto3's standard resolution stays intact: region falls back to
    # AWS_REGION/AWS_DEFAULT_REGION/~/.aws/config, endpoint to the AWS default.
    aws_region: str | None = None
    aws_s3_endpoint_url: str | None = None
    # None sends no encryption headers, so objects get the bucket's default encryption
    aws_s3_sse: Annotated[S3ServerSideEncryption | None, BeforeValidator(blank_to_none)] = None
    # None with aws:kms uses the AWS managed key (aws/s3)
    aws_s3_sse_kms_key_id: Annotated[str | None, BeforeValidator(blank_to_none)] = None

    _cached_retention_policy: RetentionPolicyManager | None = PrivateAttr(default=None)

    @property
    def storage_directory_mode(self) -> int:
        """Mode for a storage directory ezbak creates, so whoever can read the backups can reach them."""
        readable = self.backup_file_mode & 0o044
        # Shift each read bit onto the execute bit, which a directory needs for access
        return 0o700 | readable | (readable >> 2)

    @property
    def retention_policy(self) -> RetentionPolicyManager:
        """Retention policy manager for this backup configuration."""
        if self._cached_retention_policy:
            return self._cached_retention_policy

        self._cached_retention_policy = RetentionPolicyManager(
            keep_last=self.keep_last,
            calendar={
                BackupType.MINUTELY: self.keep_minutely,
                BackupType.HOURLY: self.keep_hourly,
                BackupType.DAILY: self.keep_daily,
                BackupType.WEEKLY: self.keep_weekly,
                BackupType.MONTHLY: self.keep_monthly,
                BackupType.YEARLY: self.keep_yearly,
            },
        )
        return self._cached_retention_policy

    @model_validator(mode="after")
    def validate_settings(self) -> Self:
        """Validate that required settings are provided for backup operations.

        Returns:
            Self: The validated settings.

        Raises:
            ValueError: If the settings are invalid.
        """
        if not self.name:
            msg = "No backup name provided"
            raise ValueError(msg)

        # Every backup and object name starts with the set name, so a printable set name
        # keeps control characters out of the names ezbak writes and logs
        if not self.name.isprintable():
            msg = (
                f"Backup name {self.name!r} contains a control character; "
                "use printable characters only"
            )
            raise ValueError(msg)

        if not self.storage_paths and not self.aws_s3_bucket_name:
            msg = "No storage configured: set storage_paths and/or aws_s3_bucket_name"
            raise ValueError(msg)

        if self.aws_s3_sse_kms_key_id and self.aws_s3_sse != "aws:kms":
            msg = (
                f"aws_s3_sse_kms_key_id is set but aws_s3_sse is {self.aws_s3_sse!r}; "
                "a KMS key ID requires aws_s3_sse='aws:kms'"
            )
            raise ValueError(msg)

        if self.skip_unchanged and not self.use_checksums:
            msg = (
                "skip_unchanged requires use_checksums: unchanged content is detected by "
                "comparing checksums, and use_checksums is False"
            )
            raise ValueError(msg)

        if self.sqlite_paths:
            # A repeated database would be snapshotted twice and added to the archive twice.
            self.sqlite_paths = list(dict.fromkeys(self.sqlite_paths))

        for sqlite_path in self.sqlite_paths or []:
            validate_sqlite_path(sqlite_path, source_paths=self.source_paths or [])

        return self
