"""Constants for ezbak."""

import re
from enum import Enum

__version__ = "2.1.0"

DEFAULT_DATE_FORMAT = "%Y%m%dT%H%M%S"
# whenever's parse pattern equivalent of DEFAULT_DATE_FORMAT, Y/M/D for date, h/m/s for time, 'T' is a quoted literal
DEFAULT_DATE_PATTERN = "YYYYMMDD'T'HHmmss"
# [0-9], not \d: \d also matches non-ASCII digits, which the timestamp parser rejects
TIMESTAMP_REGEX = re.compile(r"[0-9]{8}T[0-9]{6}")
# Marks a name timestamp, or a restore date, as UTC. Without it the time is wall-clock time in
# the configured tz, the form older releases wrote.
UTC_SUFFIX = "Z"
# Accepts the no-dash filename timestamp shape at any granularity:
# YYYY, YYYYMM, YYYYMMDD, YYYYMMDDTHH, YYYYMMDDTHHMM, YYYYMMDDTHHMMSS, each with an optional
# UTC_SUFFIX.
# `\Z` (not `$`) so a trailing newline does not slip through: `$` also matches
# just before a final `\n`, which would pass a value like "20250101\n".
RESTORE_DATE_REGEX = re.compile(
    rf"^\d{{4}}(\d{{2}}(\d{{2}}(T\d{{2}}(\d{{2}}(\d{{2}})?)?)?)?)?{UTC_SUFFIX}?\Z"
)
DEFAULT_COMPRESSION_LEVEL = 6
# Archives hold copies of files the source may have kept private, such as secrets and
# databases, so by default only the user that wrote them may read them.
DEFAULT_BACKUP_FILE_MODE: int = 0o600
# The owner always reads and writes; the group and others can only be given read
BACKUP_FILE_MODES: tuple[int, ...] = (DEFAULT_BACKUP_FILE_MODE, 0o640, 0o604, 0o644)
BACKUP_FILE_MODES_TEXT: str = ", ".join(f"{mode:04o}" for mode in BACKUP_FILE_MODES)
# Chunk and flush sizes for file writes that must bound dirty page cache: NFS has no
# per-cgroup writeback accounting, so a memory-limited container writing a large file
# to NFS accumulates unreclaimable dirty pages until the kernel OOM-kills it unless
# the writer fsyncs as it goes.
COPY_CHUNK_SIZE = 4 * 2**20
COPY_FSYNC_INTERVAL = 64 * 2**20
ENVAR_PREFIX = "EZBAK_"
BACKUP_EXTENSION = "tgz"
CHECKSUM_EXTENSION = "sha256"
ALWAYS_EXCLUDE_FILENAMES = (
    ".DS_Store",
    "@eaDir",
    ".Trashes",
    "__pycache__",
    "Thumbs.db",
    "IconCache.db",
)
# Entries that do not count as "data" when skip_restore_if_populated guards a restore.
# Reuses the OS cruft we already refuse to back up, plus lost+found (shipped on every
# fresh ext mount). Extend this tuple to teach the guard about more benign noise.
RESTORE_POPULATED_IGNORE_FILENAMES = (*ALWAYS_EXCLUDE_FILENAMES, "lost+found")
# APScheduler discards a run that starts later than this. Its 1s default silently drops
# a backup whenever the container is briefly busy; a late backup beats a missed one, and
# the job's coalesce default collapses a backlog of missed runs into a single execution.
MISFIRE_GRACE_PERIOD_SECONDS: int = 300


class CLILogLevel(Enum):
    """Define verbosity levels for cli output.

    Use these levels to control the amount of information displayed to users. Higher levels include all information from lower levels plus additional details.
    """

    INFO = 0
    DEBUG = 1
    TRACE = 2


class BackupType(Enum):
    """Backup type."""

    YEARLY = "yearly"
    MONTHLY = "monthly"
    WEEKLY = "weekly"
    DAILY = "daily"
    HOURLY = "hourly"
    MINUTELY = "minutely"


class StorageType(Enum):
    """Storage location."""

    LOCAL = "local"
    AWS = "aws"


class LogLevel(Enum):
    """Log level."""

    TRACE = "TRACE"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Action(Enum):
    """Action."""

    BACKUP = "backup"
    RESTORE = "restore"


class RestoreOutcome(Enum):
    """Result of a restore attempt.

    Distinguishes an actual restore from a no-op so callers can react correctly: the
    container suppresses its post-restore hook on a skip and treats a missing backup as a
    failure unless skip_if_no_backup is set.
    """

    RESTORED = "restored"  # a backup was extracted into the target
    NO_BACKUP = "no_backup"  # nothing matched the restore criteria
    SKIPPED_POPULATED = "skipped"  # guard tripped; target already held data
