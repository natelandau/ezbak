"""Tests for the local-filesystem storage backend."""

import os
import stat
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

import pytest
import time_machine

from ezbak import ezbak
from ezbak.checksums import MAX_SIDECAR_BYTES, sidecar_name
from ezbak.config import BackupConfig
from ezbak.constants import DEFAULT_DATE_FORMAT, UTC_SUFFIX
from ezbak.exceptions import RestoreFailedError, StorageWriteError
from ezbak.naming import build_backup_name
from ezbak.storage import local as local_module
from ezbak.storage.local import LocalBackend, copy_with_periodic_fsync
from tests.helpers import SEEDED_MARKER, seed_backups

FROZEN_TIME = datetime(2025, 6, 9, tzinfo=UTC)


@pytest.mark.parametrize("content", [b"x" * 1_000, b""], ids=["1kb", "empty"])
def test_copy_with_periodic_fsync_copies_content(tmp_path, content):
    """Verify the chunked copy reproduces the source content."""
    # Given a source file with known content
    src = tmp_path / "src.tgz"
    src.write_bytes(content)
    dst = tmp_path / "dst.tgz"

    # When copying
    copy_with_periodic_fsync(src=src, dst=dst, mode=0o600)

    # Then the destination matches the source byte-for-byte
    assert dst.read_bytes() == src.read_bytes()


def test_copy_with_periodic_fsync_mode_ignores_umask(tmp_path, set_umask):
    """Verify the copy is owner read-write even under a umask that clears owner bits."""
    # Given a umask that would leave a freshly created file owner read-only
    src = tmp_path / "src.tgz"
    src.write_bytes(b"data")
    dst = tmp_path / "dst.tgz"
    set_umask(0o277)

    # When copying
    copy_with_periodic_fsync(src=src, dst=dst, mode=0o600)

    # Then the copy has exactly mode 0600
    assert dst.stat().st_mode & 0o777 == 0o600


def test_copy_with_periodic_fsync_fsyncs_each_interval(tmp_path, mocker):
    """Verify fsync fires once per interval so dirty pages stay bounded."""
    # Given a source file spanning multiple fsync intervals
    src = tmp_path / "src.tgz"
    src.write_bytes(bytes(10 * 1024))
    dst = tmp_path / "dst.tgz"
    fsync_spy = mocker.spy(os, "fsync")

    # When copying with a 4KB interval
    copy_with_periodic_fsync(src=src, dst=dst, mode=0o600, fsync_interval=4 * 1024, chunk_size=1024)

    # Then fsync ran at each interval boundary plus once at the end
    assert fsync_spy.call_count >= 3
    assert dst.read_bytes() == src.read_bytes()


def test_copy_with_periodic_fsync_failure_leaves_no_partial_archive(tmp_path, mocker):
    """Verify a copy that fails mid-write publishes nothing under the backup name."""
    # Given a source file and an fsync that fails partway through the copy
    src = tmp_path / "src.tgz"
    src.write_bytes(bytes(10 * 1024))
    dst = tmp_path / "dst.tgz"
    mocker.patch("ezbak.storage.local.os.fsync", autospec=True, side_effect=OSError("stale handle"))

    # When copying, then the error propagates
    with pytest.raises(OSError, match="stale handle"):
        copy_with_periodic_fsync(
            src=src, dst=dst, mode=0o600, fsync_interval=4 * 1024, chunk_size=1024
        )

    # Then no truncated archive or staging litter remains, only the source
    assert list(tmp_path.iterdir()) == [src]


def test_local_backend_write_fsyncs_archive(filesystem, mocker):
    """Verify writing a backup to a local destination fsyncs the copy."""
    # Given an ezbak app with a local destination and a staged archive
    src_dir, dest1, _ = filesystem
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])
    backend = app.backends[0]
    location = app.storage_locations[0]
    tmp_backup = app.tmp_dir / "staged.tgz"
    tmp_backup.write_bytes(b"data")
    fsync_spy = mocker.spy(os, "fsync")

    # When writing the backup
    backup = backend.write(tmp_backup=tmp_backup, storage_location=location, checksum=None)

    # Then the stored archive was fsynced and matches the staged bytes
    assert fsync_spy.call_count >= 1
    assert backup.path is not None
    assert backup.path.read_bytes() == b"data"


@pytest.mark.parametrize("operation", ["create", "restore"], ids=["create", "restore"])
def test_missing_storage_directory_is_created_on_first_use(filesystem, restore_dir, operation):
    """Verify the first run creates a missing storage path that backup readers can enter."""
    # Given a storage path that does not exist yet
    src_dir, dest1, _ = filesystem
    new_dest = dest1 / "new_dir"
    app = ezbak(
        name="test", source_paths=[src_dir], storage_paths=[new_dest], backup_file_mode="0644"
    )

    # When the first backup or restore runs
    if operation == "create":
        app.create_backup()
    else:
        app.restore_backup(restore_path=restore_dir)

    # Then the directory exists with the mode that matches the backup file mode
    assert new_dest.is_dir()
    assert new_dest.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("set_name", ["test", "sub/test"], ids=["flat", "subdirectory"])
def test_index_fails_when_storage_directory_disappears(tmp_path, set_name):
    """Verify a storage directory removed after its creation is a failure, not an empty location."""
    # Given a storage directory that is removed after ezbak created it
    storage_path = tmp_path / "backups"
    backend = LocalBackend(BackupConfig(name=set_name, storage_paths=[storage_path]))
    backend.create_storage_directories()
    storage_path.rmdir()

    # When indexing, then the missing directory is an error
    with pytest.raises(FileNotFoundError):
        backend.index()


@pytest.fixture
def set_umask() -> Iterator[Callable[[int], int]]:
    """Let a test set the umask, and restore the previous one afterward.

    Yields:
        Callable[[int], int]: Sets the umask and returns the one it replaced.
    """
    previous = os.umask(0o022)
    yield os.umask
    os.umask(previous)


@pytest.mark.parametrize("umask", [0o022, 0o077], ids=["umask-022", "umask-077"])
@pytest.mark.parametrize(
    ("overrides", "file_mode", "directory_mode"),
    [
        pytest.param({}, 0o600, 0o700, id="default"),
        pytest.param({"backup_file_mode": "0640"}, 0o640, 0o750, id="group"),
    ],
)
def test_local_backup_modes(filesystem, set_umask, umask, overrides, file_mode, directory_mode):
    """Verify archives, checksum files, and created directories get the configured modes."""
    # Given a storage path that does not exist yet and a world-readable source file
    src_dir, dest1, _ = filesystem
    (src_dir / "foo.txt").chmod(0o644)
    new_dest = dest1 / "new_dir"
    set_umask(umask)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[new_dest], **overrides)

    # When the first backup runs
    (backup,) = app.create_backup()

    # Then the modes match the setting, whatever the umask
    assert backup.path is not None
    assert backup.path.stat().st_mode & 0o777 == file_mode
    assert (new_dest / sidecar_name(backup.path.name)).stat().st_mode & 0o777 == file_mode
    assert new_dest.stat().st_mode & 0o777 == directory_mode


def test_existing_storage_directory_keeps_its_mode(filesystem):
    """Verify ezbak never changes the mode of a directory the operator made."""
    # Given a private storage directory
    src_dir, dest1, _ = filesystem
    dest1.chmod(0o700)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], backup_file_mode="0644")

    # When a backup runs with a mode that everyone can read
    app.create_backup()

    # Then the directory is still private
    assert dest1.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux inherits the setgid bit")
@pytest.mark.parametrize(
    ("umask", "in_directory_group", "setgid_kept"),
    [
        pytest.param(0o022, True, True, id="group-member"),
        pytest.param(0o077, True, True, id="group-member-umask-077"),
        pytest.param(0o022, False, True, id="not-a-member"),
        pytest.param(0o077, False, False, id="not-a-member-umask-077"),
    ],
)
def test_created_storage_directory_inherits_setgid(
    tmp_path, mocker, log_messages, set_umask, umask, in_directory_group, setgid_kept
):
    """Verify a created directory keeps its parent's setgid bit, or warns that backups lose the group."""
    # Given a setgid parent directory
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o2750)
    new_dest = parent / "new_dir"
    set_umask(umask)
    if not in_directory_group:
        # Linux drops the setgid bit from a mode change by a user outside the directory's group
        real_fchmod = os.fchmod
        mocker.patch(
            "ezbak.storage.local.os.fchmod",
            side_effect=lambda fd, mode: real_fchmod(fd, mode & ~stat.S_ISGID),
        )

    # When ezbak creates a storage directory in it
    config = BackupConfig(name="test", storage_paths=[new_dest], backup_file_mode="0640")
    LocalBackend(config).create_storage_directories()

    # Then the mode is exact, and a lost setgid bit is never silent
    assert new_dest.stat().st_mode & 0o7777 == (0o2750 if setgid_kept else 0o750)
    assert any("setgid" in str(message) for message in log_messages) is not setgid_kept


def test_storage_directory_swapped_during_creation_keeps_its_mode(tmp_path, mocker, set_umask):
    """Verify another job's directory moved onto the storage path is not opened to other users."""
    # Given a private directory that replaces the created one before ezbak opens it
    other_job = tmp_path / "other_job"
    other_job.mkdir()
    other_job.chmod(0o700)
    (other_job / "backup.tgz").write_bytes(b"data")
    new_dest = tmp_path / "new_dir"
    set_umask(0o077)
    real_open = os.open

    def swap_then_open(path: Path | str, flags: int, *args: int, **kwargs: int | None) -> int:
        # The patch is process-wide, so garbage collection of a temp directory can call it too
        if path == new_dest:
            new_dest.rename(tmp_path / "moved_away")
            other_job.rename(new_dest)
        return real_open(path, flags, *args, **kwargs)

    mocker.patch("ezbak.storage.local.os.open", side_effect=swap_then_open)

    # When ezbak creates the storage directory
    config = BackupConfig(name="test", storage_paths=[new_dest], backup_file_mode="0644")
    LocalBackend(config).create_storage_directories()

    # Then the other directory is still private
    assert (new_dest / "backup.tgz").exists()
    assert new_dest.stat().st_mode & 0o777 == 0o700


def test_local_backend_write_raises_storage_write_error(filesystem, mocker):
    """Verify LocalBackend.write raises StorageWriteError when the copy fails."""
    # Given an ezbak app with a local destination
    src_dir, dest1, _ = filesystem
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])
    backend = app.backends[0]
    location = app.storage_locations[0]
    tmp_backup = app.tmp_dir / "staged.tgz"
    tmp_backup.write_bytes(b"data")

    # Given the underlying copy fails
    mocker.patch("ezbak.storage.local.copy_with_periodic_fsync", side_effect=OSError("disk full"))

    # When writing, then a StorageWriteError is raised
    with pytest.raises(StorageWriteError, match="Local write failed"):
        backend.write(tmp_backup=tmp_backup, storage_location=location, checksum=None)


def _victim(tmp_path: Path) -> Path:
    """Create a 0600 file outside storage for a planted link to point at.

    Returns:
        Path: The victim file.
    """
    victim = tmp_path / "victim"
    victim.write_text("SECRET")
    victim.chmod(0o600)
    return victim


@time_machine.travel(FROZEN_TIME, tick=False)
def test_sidecar_write_replaces_planted_symlink(filesystem, tmp_path):
    """Verify a symlink planted at the sidecar name is replaced, not written through."""
    # Given a symlink planted at the name the next backup's sidecar will take
    src_dir, dest1, _ = filesystem
    victim = _victim(tmp_path)
    archive_name = build_backup_name(
        name="test", timestamp=FROZEN_TIME.strftime(DEFAULT_DATE_FORMAT) + UTC_SUFFIX
    )
    sidecar = dest1 / sidecar_name(archive_name)
    sidecar.symlink_to(victim)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], tz="Etc/UTC")

    # When creating a backup
    app.create_backup()

    # Then the victim is untouched and the sidecar is a fresh regular file for the archive
    assert victim.read_text() == "SECRET"
    assert not sidecar.is_symlink()
    assert archive_name in sidecar.read_text()


def test_copy_refuses_staging_file_swapped_for_symlink(tmp_path, mocker):
    """Verify a staging file swapped for a link fails the copy without touching the link target."""
    # Given a chunk writer after which the staging file is replaced by a link to a victim
    victim = _victim(tmp_path)
    storage = tmp_path / "storage"
    storage.mkdir()
    src = tmp_path / "src.tgz"
    src.write_bytes(b"data")
    src.chmod(0o644)
    dst = storage / "test-20250609T000000.tgz"
    staging_glob = f".{dst.name}.*.partial"
    real_writer = local_module._write_chunks_with_fsync

    def write_then_swap(
        *, src: BinaryIO, dst: BinaryIO, fsync_interval: int, chunk_size: int
    ) -> None:
        real_writer(src=src, dst=dst, fsync_interval=fsync_interval, chunk_size=chunk_size)
        (staging,) = storage.glob(staging_glob)
        staging.unlink()
        staging.symlink_to(victim)

    mocker.patch.object(local_module, "_write_chunks_with_fsync", side_effect=write_then_swap)

    # When copying, then the copy fails
    with pytest.raises(OSError, match="not the file ezbak wrote"):
        copy_with_periodic_fsync(src=src, dst=dst, mode=0o600)

    # Then the victim keeps its mode and content, and nothing is published in storage
    assert victim.stat().st_mode & 0o777 == 0o600
    assert victim.read_text() == "SECRET"
    assert list(storage.iterdir()) == []


def test_copy_keeps_concurrent_writers_archive(tmp_path, mocker):
    """Verify a copy that loses a same-name race fails without deleting the winner's archive."""
    # Given another writer that publishes the same name between this copy's rename and check
    src = tmp_path / "src.tgz"
    src.write_bytes(b"mine")
    dst = tmp_path / "test-20250609T000000.tgz"
    peer = tmp_path / ".peer.partial"
    real_check = local_module._require_published_file

    def peer_publishes_first(*, dst: Path, written: os.stat_result) -> None:
        peer.write_bytes(b"theirs")
        peer.replace(dst)
        real_check(dst=dst, written=written)

    mocker.patch.object(local_module, "_require_published_file", side_effect=peer_publishes_first)

    # When copying, then the copy fails
    with pytest.raises(OSError, match="not the file ezbak wrote"):
        copy_with_periodic_fsync(src=src, dst=dst, mode=0o600)

    # Then the other writer's archive stays published
    assert dst.read_bytes() == b"theirs"


def test_index_skips_symlinked_archives(filesystem, tmp_path):
    """Verify an archive name that is a symlink is neither listed nor restored."""
    # Given a real backup and a newer-named symlink to an archive outside storage
    src_dir, dest1, _ = filesystem
    outside = tmp_path / "outside"
    outside.mkdir()
    seed_backups(dest1, ["test-20250101T000000.tgz"])
    seed_backups(outside, ["test-20991231T000000.tgz"])
    (dest1 / "test-20991231T000000.tgz").symlink_to(outside / "test-20991231T000000.tgz")
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])

    # When listing backups
    names = [b.name for b in app.list_backups()]

    # Then only the regular file is a backup
    assert names == ["test-20250101T000000.tgz"]


def test_index_skips_set_subdirectory_linked_outside_storage(filesystem, tmp_path):
    """Verify a set subdirectory replaced by a symlink to outside storage yields no backups."""
    # Given a set name with a subdirectory that is a symlink to a directory outside storage
    src_dir, dest1, _ = filesystem
    outside = tmp_path / "outside"
    outside.mkdir()
    seed_backups(outside, ["app-20991231T000000.tgz"])
    (dest1 / "sub").symlink_to(outside)
    app = ezbak(name="sub/app", source_paths=[src_dir], storage_paths=[dest1])

    # When listing backups, then the archive behind the link is not a backup
    assert app.list_backups() == []


def test_restore_refuses_archive_swapped_for_symlink(filesystem, tmp_path, restore_dir):
    """Verify a restore fails when the indexed archive becomes a symlink before it is read."""
    # Given an indexed backup whose file is then replaced by a link to an outside archive
    src_dir, dest1, _ = filesystem
    outside = tmp_path / "outside"
    outside.mkdir()
    seed_backups(dest1, ["test-20250101T000000.tgz"])
    seed_backups(outside, ["test-20250101T000000.tgz"])
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], use_checksums=False)
    (backup,) = app.list_backups()
    (dest1 / backup.name).unlink()
    (dest1 / backup.name).symlink_to(outside / backup.name)

    # When restoring that backup, then the restore fails and nothing is extracted
    with pytest.raises(RestoreFailedError):
        app.restore_backup(restore_path=restore_dir, backup=backup)
    assert not (restore_dir / SEEDED_MARKER).exists()


@pytest.mark.parametrize("planted", ["symlink", "fifo", "oversized"])
def test_sidecar_read_ignores_unusable_sidecar(filesystem, tmp_path, planted):
    """Verify a symlinked, FIFO, or oversized sidecar is treated as unreadable, never followed, awaited, or buffered."""
    # Given a backup whose sidecar name is a symlink to a valid sidecar, a FIFO, or a regular
    # file that starts with a valid digest but is larger than any real sidecar
    src_dir, dest1, _ = filesystem
    seed_backups(dest1, ["test-20250101T000000.tgz"])
    sidecar = dest1 / sidecar_name("test-20250101T000000.tgz")
    if planted == "symlink":
        elsewhere = tmp_path / "elsewhere.sha256"
        elsewhere.write_text(f"{'0' * 64}  test-20250101T000000.tgz\n")
        sidecar.symlink_to(elsewhere)
    elif planted == "fifo":
        os.mkfifo(sidecar)
    else:
        sidecar.write_text(f"{'0' * 64}  {'x' * MAX_SIDECAR_BYTES}\n")
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])
    (backup,) = app.list_backups()

    # When reading its checksum, then there is none
    assert app.backends[0].get_checksum(backup) is None
