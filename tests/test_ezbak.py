"""Test ezbak."""

import hashlib
import io
import os
import shutil
import socket
import sys
import tarfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import time_machine
from loguru import logger

from ezbak import ezbak
from ezbak import sources as ezbak_sources
from ezbak.backup import Backup, StorageLocation
from ezbak.constants import DEFAULT_DATE_FORMAT, UTC_SUFFIX, RestoreOutcome
from ezbak.core import (
    INCOMPLETE_RESTORE_MARKER,
    INCOMPLETE_RESTORE_WARNING,
    SKIPPED_RESERVED_MEMBER_WARNING,
    EZBak,
)
from ezbak.exceptions import (
    BackupFailedError,
    ConfigurationError,
    RestoreFailedError,
    StorageWriteError,
)
from ezbak.sources import (
    SKIPPED_SPECIAL_FILE_WARNING,
    SOURCE_PATH_SYMLINK_REFUSED,
    SPARSE_FILE_WARNING,
)
from ezbak.storage.local import LocalBackend
from tests.helpers import (
    LEGACY_BACKUP_NAMES,
    SEEDED_MARKER,
    backup_at,
    make_db,
    relative_tree,
    seed_backups,
    skip_as_root,
    write_sidecar,
    write_uncheckpointed,
)

UTC = ZoneInfo("UTC")
frozen_time = datetime(2025, 6, 9, tzinfo=UTC)
frozen_time_str = frozen_time.strftime(DEFAULT_DATE_FORMAT)


@pytest.fixture
def backed_up(filesystem: tuple[Path, Path, Path]) -> Callable[..., EZBak]:
    """Provide a factory for an app that has already backed up the `filesystem` source once.

    Returns:
        Callable[..., EZBak]: Build an app from config overrides and take one backup to `dest1`.
    """
    src_dir, dest1, _ = filesystem

    def _make(**overrides: Any) -> EZBak:  # ruff:ignore[any-type]
        app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], **overrides)
        app.create_backup()
        return app

    return _make


def _staging_dirs(directory: Path) -> list[Path]:
    """Return the restore staging directories left in `directory`."""
    return [p for p in directory.iterdir() if p.name.startswith(".ezbak-restore-") and p.is_dir()]


@time_machine.travel(frozen_time, tick=False)
def test_create_backup(filesystem, tmp_path):
    """Verify backups taken at the same instant get unique names in every storage path."""
    # Given: Source and destination directories from fixture
    src_dir, dest1, dest2 = filesystem

    simlink_file = tmp_path / "simlink_file.txt"
    simlink_file.touch()
    (src_dir / "symlink").symlink_to(simlink_file)
    test_file = tmp_path / "test_file.txt"
    test_file.touch()
    (src_dir / "empty_dir").mkdir()

    # Given: A backup manager configured with test parameters
    backup_manager = ezbak(
        name="test",
        source_paths=[src_dir, test_file],
        storage_paths=[dest1, dest2],
        log_level="trace",
        delete_source_after_backup=False,
        tz="Etc/UTC",
    )

    # When: Creating multiple backups at the same instant
    for _ in range(7):
        backup_manager.create_backup()

    # Then: the symlink is skipped and the empty directory is kept
    base_name = f"test-{frozen_time_str}{UTC_SUFFIX}.tgz"
    with tarfile.open(dest1 / base_name) as tar:
        members = set(tar.getnames())
    assert "src/symlink" not in members
    assert "src/empty_dir" in members

    for dest in [dest1, dest2]:
        # Then: exactly one unlabeled base file plus six uid-suffixed collisions
        assert (dest / base_name).exists()
        collisions = list(dest.glob(f"test-{frozen_time_str}{UTC_SUFFIX}-*.tgz"))
        assert len(collisions) == 6
        assert len(list(dest.glob("test-*.tgz"))) == 7

    # Then: List backups returns every file across both storage paths
    assert len(backup_manager.list_backups()) == 14


@time_machine.travel(frozen_time, tick=False)
def test_create_backup_keeps_same_instant_backups_of_a_nested_set(filesystem):
    """Verify a set name with "/" never overwrites a backup taken at the same instant."""
    # Given a set whose name puts its backups in a subdirectory of the storage path
    src_dir, dest, _ = filesystem
    (dest / "team").mkdir()
    app = ezbak(name="team/test", source_paths=[src_dir], storage_paths=[dest], tz="Etc/UTC")

    # When creating two backups at the same instant
    app.create_backup()
    app.create_backup()

    # Then both archives are kept
    assert len(list((dest / "team").glob(f"test-{frozen_time_str}*.tgz"))) == 2


@time_machine.travel(frozen_time, tick=False)
def test_include_regex(filesystem, backed_up, restore_dir):
    """Verify only files matching include_regex are backed up."""
    # Given: A backup of the source taken with an include regex
    src_dir, _, _ = filesystem
    backup_manager = backed_up(include_regex=r"foo\.txt$", tz="Etc/UTC")

    # When: Restoring the backup
    backup_manager.restore_backup(restore_dir)

    # Then: only the matching files and their directories are restored
    expected = {
        path
        for path in relative_tree(src_dir)
        if path.name == "foo.txt" or (src_dir / path).is_dir()
    }
    assert relative_tree(restore_dir / src_dir.name) == expected


def test_restore_backup(filesystem, tmp_path, restore_dir):
    """Verify the correct backup is selected and restored."""
    # Backwards-compat guard: seeds legacy period-labeled filenames on purpose; do not modernize.
    # Given: Source and destination directories from fixture
    src_dir, _, _ = filesystem
    tmp_dst = tmp_path / "dst"
    tmp_dst.mkdir()
    seed_backups(
        tmp_dst,
        [
            "test-20250623T182710-yearly.tgz",
            "test-20250623T184301-weekly.tgz",
            "test-20250623T190750-daily.tgz",
            "test-20250623T193930-hourly.tgz",
            "test-20250623T193951-minutely.tgz",
            "test-20250624T084658-daily.tgz",
            "test-20250624T084727-hourly-Tr5J7.tgz",
        ],
    )

    # Given: A backup manager configured with test parameters
    backup_manager = ezbak(name="test", source_paths=[src_dir], storage_paths=[tmp_dst])

    # When: Restoring the latest backup
    backup_manager.restore_backup(restore_dir)

    # Then: The newest backup is restored with every source file
    assert (restore_dir / SEEDED_MARKER).read_text() == "test-20250624T084727-hourly-Tr5J7.tgz"
    assert relative_tree(restore_dir / src_dir.name) == relative_tree(src_dir)


def test_create_backup_strip_path(filesystem, backed_up, restore_dir):
    """Verify that the path is stripped from the backup."""
    # Given: A backup taken with source paths stripped
    src_dir, _, _ = filesystem
    backup_manager = backed_up(strip_source_paths=True)

    # When: Restoring the latest backup
    backup_manager.restore_backup(restore_dir)

    # Then: All source files are restored directly under the restore path
    assert relative_tree(restore_dir) == relative_tree(src_dir)


@time_machine.travel(frozen_time, tick=False)
def test_create_backup_complete_when_rglob_under_reports(filesystem, monkeypatch):
    """Verify the archive holds every source file even when Path.rglob returns a partial listing."""
    # Given: a source tree with three sibling subdirectories ("repos")
    src_dir, dest1, _ = filesystem
    for repo in ("repo_a", "repo_b", "repo_c"):
        (src_dir / repo).mkdir()
        (src_dir / repo / f"{repo}.txt").write_text(repo)

    # Given: Path.rglob silently drops two of the repos, reproducing an NFS scandir
    # error that pathlib.glob swallows mid-walk (the production OOM-adjacent bug).
    original_rglob = Path.rglob

    def partial_rglob(self, pattern, *args: object, **kwargs: object):
        for entry in original_rglob(self, pattern, *args, **kwargs):
            if "repo_b" not in entry.parts and "repo_c" not in entry.parts:
                yield entry

    monkeypatch.setattr(Path, "rglob", partial_rglob)

    # Given: a backup manager writing to a local destination
    backup_manager = ezbak(
        name="test",
        source_paths=[src_dir],
        storage_paths=[dest1],
        use_checksums=False,
        tz="Etc/UTC",
    )

    # When: creating a backup
    backup_manager.create_backup()

    # Then: the archive still contains all three repos' files
    archive = next(dest1.glob("test-*.tgz"))
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
    assert "src/repo_a/repo_a.txt" in names
    assert "src/repo_b/repo_b.txt" in names
    assert "src/repo_c/repo_c.txt" in names


def test_prune_keep_last(legacy_backups):
    """Verify that backups are pruned correctly."""
    # Backwards-compat guard: seeds legacy period-labeled filenames on purpose; do not modernize.
    # Given: A backup manager keeping the last three backups
    backup_manager = ezbak(
        name="test", source_paths=[legacy_backups], storage_paths=[legacy_backups], keep_last=3
    )

    # When: Pruning
    backup_manager.prune_backups()

    # Then: Only the three newest backups remain
    assert {p.name for p in legacy_backups.iterdir()} == {
        "test-20250609T101857-hourly.tgz",
        "test-20250609T095804-minutely.tgz",
        "test-20250609T095804-minutely-p2we3r.tgz",
    }


def test_prune_returns_confirmed_deletions(tmp_path):
    """Verify prune returns the backups actually removed, not just those targeted."""
    # Given more backups on disk than the retention policy keeps
    filenames = [
        "test-20250609T101857-hourly.tgz",
        "test-20250609T095745-minutely.tgz",
        "test-20250609T095804-minutely.tgz",
        "test-20250609T095751-minutely.tgz",
        "test-20250609T090932-yearly.tgz",
    ]
    for filename in filenames:
        Path(tmp_path / filename).touch()
    backup_manager = ezbak(
        name="test", source_paths=[tmp_path], storage_paths=[tmp_path], keep_last=2
    )

    # When pruning
    deleted = backup_manager.prune_backups()

    # Then the returned backups are exactly the ones no longer on disk
    remaining = {p.name for p in tmp_path.iterdir()}
    assert len(deleted) == 3
    assert all(backup.name not in remaining for backup in deleted)


def test_prune_dry_run(legacy_backups):
    """Verify a dry run reports prune targets without deleting anything."""
    # Backwards-compat guard: seeds legacy period-labeled filenames on purpose; do not modernize.
    # Given: A backup manager with a count-based retention policy
    backup_manager = ezbak(
        name="test", source_paths=[legacy_backups], storage_paths=[legacy_backups], keep_last=3
    )

    # When: pruning runs in dry-run mode
    targets = backup_manager.prune_backups(dry_run=True)

    # Then: the targets are reported but every file remains on disk
    assert len(targets) == 10
    assert {p.name for p in legacy_backups.iterdir()} == set(LEGACY_BACKUP_NAMES)


def test_prune_all_zero_policy_refuses(tmp_path):
    """Verify an all-zero policy deletes nothing."""
    # Given two backups and a policy that would keep zero
    for stamp in ("20250102T090000", "20250101T090000"):
        (tmp_path / f"test-{stamp}-daily.tgz").touch()
    app = ezbak(name="test", source_paths=[tmp_path], storage_paths=[tmp_path], keep_last=0)

    # When pruning (must not raise)
    deleted = app.prune_backups()

    # Then nothing is deleted
    assert deleted == []
    assert len(list(tmp_path.iterdir())) == 2


def test_prune_mixed_zero_and_positive_policy(tmp_path):
    """Verify keep_last=0 paired with a positive calendar rule prunes normally."""
    # Given daily backups over four days and a policy with keep_last=0
    for stamp in ("20250104T090000", "20250103T090000", "20250102T090000", "20250101T090000"):
        (tmp_path / f"test-{stamp}-daily.tgz").touch()
    app = ezbak(
        name="test", source_paths=[tmp_path], storage_paths=[tmp_path], keep_last=0, keep_daily=2
    )

    # When pruning (must not trip the all-zero safety floor)
    deleted = app.prune_backups()

    # Then the two most-recent daily representatives survive and the rest are gone
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == ["test-20250103T090000-daily.tgz", "test-20250104T090000-daily.tgz"]
    assert len(deleted) == 2


def test_prune_no_policy(legacy_backups):
    """Verify pruning with no retention policy deletes nothing."""
    # Given: A backup manager with no retention policy
    backup_manager = ezbak(
        name="test", source_paths=[legacy_backups], storage_paths=[legacy_backups]
    )

    # When: Pruning
    deleted = backup_manager.prune_backups()

    # Then: Every backup remains
    assert deleted == []
    assert {p.name for p in legacy_backups.iterdir()} == set(LEGACY_BACKUP_NAMES)


def test_prune_no_policy_skips_reindex(backed_up, mocker):
    """Verify prune with no retention policy does not re-index storage locations."""
    # Given: a fresh backup, which invalidates the cached storage index
    backup_manager = backed_up()
    index_spy = mocker.spy(backup_manager.backends[0], "index")

    # When: pruning with no retention policy configured
    backup_manager.prune_backups()

    # Then: no backend re-index happened (nothing can be deleted, so a fresh
    # index would be paid, an S3 LIST per cron tick, purely for logging)
    assert index_spy.call_count == 0


def test_prune_missing_file(tmp_path, mocker):
    """Verify pruning tolerates a backup that vanished before deletion."""
    # Given: real backup files on disk
    real_files = [
        "test-20250609T101857-hourly.tgz",
        "test-20250609T095804-minutely.tgz",
    ]
    for filename in real_files:
        Path(tmp_path / filename).touch()

    # Given: the index also reports a file that vanishes right after indexing, simulating
    # a concurrent host having already pruned it from a shared storage location
    phantom = tmp_path / "test-20200101T000000-yearly.tgz"
    phantom.touch()
    original_index = LocalBackend.index

    def index_then_vanish(self: LocalBackend) -> list[StorageLocation]:
        locations = original_index(self)
        phantom.unlink()
        return locations

    mocker.patch.object(LocalBackend, "index", autospec=True, side_effect=index_then_vanish)

    # Given: A backup manager configured with test parameters
    backup_manager = ezbak(
        name="test", source_paths=[tmp_path], storage_paths=[tmp_path], keep_last=2
    )

    # When: pruning runs with the phantom (oldest) targeted for deletion
    deleted = backup_manager.prune_backups()

    # Then: the job completes, the phantom does not count as deleted, and real files remain
    assert deleted == []
    for filename in real_files:
        assert Path(tmp_path / filename).exists()


def test_restore_clean_is_atomic(filesystem, backed_up, restore_dir, tmp_path):
    """Verify a clean restore replaces contents and leaves no staging dir behind."""
    # Given a backup and a restore target holding a stale file, plus a file and a symlink
    # whose names start with the restore staging prefix
    src_dir, _, _ = filesystem
    mgr = backed_up()
    (restore_dir / "stale.txt").write_text("stale")
    (restore_dir / ".ezbak-restore-notes").write_text("stray")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (restore_dir / ".ezbak-restore-link").symlink_to(outside)

    # When restoring with clean_before_restore
    outcome = mgr.restore_backup(restore_dir, clean_before_restore=True)

    # Then only the backup's tree remains, and the symlink's target is untouched
    assert outcome is RestoreOutcome.RESTORED
    assert relative_tree(restore_dir) == {
        Path(src_dir.name),
        *(Path(src_dir.name) / p for p in relative_tree(src_dir)),
    }
    assert outside.read_text() == "outside"


def test_restore_extract_failure_leaves_dest_intact(
    filesystem, backed_up, restore_dir, monkeypatch
):
    """Verify a mid-extract failure leaves the destination untouched."""
    src_dir, _, _ = filesystem
    mgr = backed_up()
    (restore_dir / "keep.txt").write_text("keep")

    def boom(self, *args: object, **kwargs: object):
        msg = "simulated disk full during extract"
        raise OSError(msg)

    monkeypatch.setattr("tarfile.TarFile.extractall", boom)

    with pytest.raises(RestoreFailedError):
        mgr.restore_backup(restore_dir, clean_before_restore=True)

    # Destination is untouched: pre-existing file survives, nothing extracted,
    # no staging directory left behind.
    assert (restore_dir / "keep.txt").read_text() == "keep"
    assert not (restore_dir / src_dir.name).exists()
    assert not _staging_dirs(restore_dir)


def test_restore_chowns_staging_tree(backed_up, restore_dir, monkeypatch):
    """Verify chown targets the staging tree (a child of the restore path)."""
    mgr = backed_up(chown_uid=0, chown_gid=0)

    called = {}

    def fake_chown(directory, uid, gid):
        called["directory"] = Path(directory)

    monkeypatch.setattr("ezbak.core.chown_files", fake_chown)

    mgr.restore_backup(restore_dir, clean_before_restore=True)

    assert called["directory"].name.startswith(".ezbak-restore-")
    assert called["directory"].parent.resolve() == restore_dir.resolve()


def test_restore_overlay_reaps_orphaned_staging(backed_up, restore_dir):
    """Verify an overlay restore removes staging dirs orphaned by a prior crash."""
    mgr = backed_up()
    (restore_dir / "keep.txt").write_text("keep")
    # Simulate a staging dir orphaned by a hard kill of a prior restore.
    orphan = restore_dir / ".ezbak-restore-deadbeef"
    orphan.mkdir()
    (orphan / "leftover.txt").write_text("leftover")

    # Overlay restore (no clean): must still reap the orphan.
    assert mgr.restore_backup(restore_dir) is RestoreOutcome.RESTORED

    assert (restore_dir / "keep.txt").read_text() == "keep"  # overlay preserved existing file
    assert not _staging_dirs(restore_dir)


def test_restore_reaps_throwaway_staging_before_extract(backed_up, restore_dir, monkeypatch):
    """Verify a staging dir with no incomplete-restore marker is removed before the extract."""
    # Given a staging dir left by a restore killed before its commit, and no marker
    mgr = backed_up()
    orphan = restore_dir / ".ezbak-restore-deadbeef"
    orphan.mkdir()

    def failing_extract(**kwargs: object) -> None:
        msg = "simulated extract failure"
        raise tarfile.TarError(msg)

    monkeypatch.setattr("ezbak.core._extract_archive", failing_extract)

    # When a restore fails during its extract
    with pytest.raises(RestoreFailedError):
        mgr.restore_backup(restore_dir)

    # Then the orphan was removed anyway, so two restores never share the volume
    assert not orphan.exists()


def test_restore_skips_populated_target(filesystem, backed_up, restore_dir):
    """Verify a restore is a no-op when the target holds data and the guard is set."""
    # Given a backup and a restore target that already contains a live file
    src_dir, _, _ = filesystem
    mgr = backed_up(skip_restore_if_populated=True)
    (restore_dir / "live.txt").write_text("live")

    # When restoring into the populated target
    outcome = mgr.restore_backup(restore_dir)

    # Then nothing is extracted and the existing data is untouched
    assert outcome is RestoreOutcome.SKIPPED_POPULATED
    assert (restore_dir / "live.txt").read_text() == "live"
    assert not (restore_dir / src_dir.name).exists()


def test_restore_populated_ignores_benign_entries(filesystem, backed_up, restore_dir):
    """Verify lost+found and staging dirs do not count as data for the guard."""
    # Given a target holding only ignored noise and an orphaned staging dir
    src_dir, _, _ = filesystem
    mgr = backed_up(skip_restore_if_populated=True)
    (restore_dir / "lost+found").mkdir()
    (restore_dir / ".ezbak-restore-abc123").mkdir()

    # When restoring, then the guard treats the target as empty and restores
    assert mgr.restore_backup(restore_dir) is RestoreOutcome.RESTORED
    assert relative_tree(restore_dir / src_dir.name) == relative_tree(src_dir)


def test_restore_populated_guard_bypassed_by_clean(backed_up, restore_dir):
    """Verify clean_before_restore overrides the populated guard and replaces data."""
    # Given a populated target with both the guard and clean set
    mgr = backed_up(skip_restore_if_populated=True)
    (restore_dir / "stale.txt").write_text("stale")

    # When restoring with clean_before_restore
    outcome = mgr.restore_backup(restore_dir, clean_before_restore=True)

    # Then the guard is bypassed: the target is wiped and restored
    assert outcome is RestoreOutcome.RESTORED
    assert not (restore_dir / "stale.txt").exists()


def test_restore_populated_guard_off_overlays(filesystem, backed_up, restore_dir):
    """Verify the default (guard off) still overlays into a populated target."""
    # Given a populated target and the guard left at its default (off)
    src_dir, _, _ = filesystem
    mgr = backed_up()
    (restore_dir / "live.txt").write_text("live")

    # When restoring, then it overlays and reports RESTORED
    assert mgr.restore_backup(restore_dir) is RestoreOutcome.RESTORED
    assert (restore_dir / "live.txt").read_text() == "live"
    assert relative_tree(restore_dir / src_dir.name) == relative_tree(src_dir)


def test_restore_overlay_merges_into_existing_entries(filesystem, backed_up, restore_dir, tmp_path):
    """Verify an overlay restore lets the backup win collisions, merges folders, and never follows symlinks."""
    # Given a backup with a nested folder, and a target already holding entries that collide
    src_dir, _, _ = filesystem
    (src_dir / "dir2").mkdir()
    (src_dir / "dir2" / "inner.txt").write_text("inner")
    (src_dir / "baz.txt").write_text("from-backup")
    mgr = backed_up()
    target = restore_dir / src_dir.name
    target.mkdir()
    (target / "baz.txt").write_text("stale")
    (target / "dir1").mkdir()
    (target / "dir1" / "existing.txt").write_text("existing")
    (target / "dir2").write_text("a file where the backup has a folder")
    (target / "bar.txt").mkdir()
    (target / "bar.txt" / "leftover.txt").write_text("a folder where the backup has a file")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (target / "foo.txt").symlink_to(outside)

    # When restoring without cleaning the target
    assert mgr.restore_backup(restore_dir) is RestoreOutcome.RESTORED

    # Then the backup's entries replace colliding ones of any type
    assert (target / "baz.txt").read_text() == "from-backup"
    assert (target / "dir2" / "inner.txt").read_text() == "inner"
    assert (target / "bar.txt").is_file()
    assert (target / "foo.txt").is_file()
    assert not (target / "foo.txt").is_symlink()
    # And existing nested entries survive, and the symlink target outside is untouched
    assert (target / "dir1" / "existing.txt").read_text() == "existing"
    assert outside.read_text() == "outside"


def test_restore_populated_guard_fails_on_unreadable_target(backed_up, restore_dir, monkeypatch):
    """Verify an unreadable restore target fails loudly instead of restoring silently."""
    # Given a populated-guard restore where the target cannot be listed
    mgr = backed_up(skip_restore_if_populated=True)

    # Only restore_dir's own iterdir() raises; staging's iterdir() (used later
    # by the merge-move commit) must keep working, or the failure would come
    # from the commit step instead of the guard.
    real_iterdir = Path.iterdir

    def boom(self, *args: object, **kwargs: object):
        if self == restore_dir:
            msg = "simulated permission denied listing restore target"
            raise OSError(msg)
        return real_iterdir(self, *args, **kwargs)

    monkeypatch.setattr("pathlib.Path.iterdir", boom)

    # When restoring, then the guard aborts loudly rather than treating the
    # unreadable target as empty and restoring into it
    with pytest.raises(RestoreFailedError):
        mgr.restore_backup(restore_dir)


def test_restore_preserves_staging_on_commit_failure(backed_up, restore_dir, monkeypatch):
    """Verify a commit failure keeps the extracted staging tree for manual recovery."""
    mgr = backed_up()

    def boom(*args: object, **kwargs: object):
        msg = "simulated commit failure"
        raise OSError(msg)

    # Fail during the swap, after the archive has been extracted into staging.
    monkeypatch.setattr("ezbak.core._commit_restore", boom)

    with pytest.raises(RestoreFailedError):
        mgr.restore_backup(restore_dir, clean_before_restore=True)

    # Extract-failure staging is thrown away, but a commit failure preserves it:
    # the destination may be partial, so staging holds the sole clean copy.
    staging_dirs = _staging_dirs(restore_dir)
    assert len(staging_dirs) == 1
    assert any(staging_dirs[0].iterdir())  # holds the extracted files


@pytest.mark.parametrize("clean", [True, False], ids=["clean", "overlay"])
def test_restore_after_failed_commit_ignores_populated_guard(
    filesystem, backed_up, restore_dir, monkeypatch, clean
):
    """Verify a restore whose commit failed is redone in the same mode, even into a populated target."""
    # Given a restore whose commit moved one file into the restore path and then failed
    src_dir, _, _ = filesystem
    mgr = backed_up(skip_restore_if_populated=True)

    def partial_commit(*args: object, **kwargs: object):
        (restore_dir / "half-restored.txt").write_text("partial")
        msg = "simulated failure mid-commit"
        raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr("ezbak.core._commit_restore", partial_commit)
        with pytest.raises(RestoreFailedError):
            mgr.restore_backup(restore_dir, clean_before_restore=clean)
    assert _staging_dirs(restore_dir)

    # When restoring again with the populated guard on
    warnings: list[str] = []
    logger.add(warnings.append, level="WARNING", format="{message}")
    outcome = mgr.restore_backup(restore_dir)

    # Then the restore runs and completes, warns, and leaves no staging or marker behind
    assert outcome is RestoreOutcome.RESTORED
    assert relative_tree(restore_dir / src_dir.name) == relative_tree(src_dir)
    # And a clean restore is redone as a clean restore, so files it had not deleted are gone
    assert (restore_dir / "half-restored.txt").exists() is not clean
    assert any(INCOMPLETE_RESTORE_WARNING in message for message in warnings)
    assert not _staging_dirs(restore_dir)
    assert not (restore_dir / INCOMPLETE_RESTORE_MARKER).exists()


def test_restore_replaces_a_symlink_planted_at_the_marker_name(backed_up, tmp_path, restore_dir):
    """Verify the incomplete-restore marker is never written through a symlink at its name."""
    # Given a symlink at the marker's name that points to a file outside the restore path
    mgr = backed_up()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (restore_dir / INCOMPLETE_RESTORE_MARKER).symlink_to(outside)

    # When restoring
    outcome = mgr.restore_backup(restore_dir)

    # Then the restore completes, the outside file is untouched, and the symlink is gone
    assert outcome is RestoreOutcome.RESTORED
    assert outside.read_text() == "outside"
    assert not (restore_dir / INCOMPLETE_RESTORE_MARKER).is_symlink()


@pytest.mark.parametrize(
    "member_name",
    [
        ".ezbak-restore-x",
        "./.ezbak-restore-x/data.txt",
        "src/../.ezbak-restore-x",
        INCOMPLETE_RESTORE_MARKER,
    ],
)
def test_restore_skips_archive_member_with_reserved_name(tmp_path, restore_dir, member_name):
    """Verify a top-level archive member named with the restore staging prefix is not restored."""
    # Given a stored archive holding a regular file and a top-level member with a reserved name
    storage = tmp_path / "storage"
    storage.mkdir()
    payload = b"payload"
    with tarfile.open(storage / "test-20250624T084727.tgz", "w:gz") as tar:
        for name in ("src/data.txt", member_name):
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
    app = ezbak(name="test", storage_paths=[storage])
    warnings: list[str] = []
    logger.add(warnings.append, level="WARNING", format="{message}")

    # When restoring
    outcome = app.restore_backup(restore_path=restore_dir)

    # Then the regular file is restored, the reserved member is left out, and a warning names it
    assert outcome is RestoreOutcome.RESTORED
    assert {p.name for p in restore_dir.iterdir()} == {"src"}
    assert (restore_dir / "src" / "data.txt").read_bytes() == payload
    assert any(SKIPPED_RESERVED_MEMBER_WARNING in message for message in warnings)


def test_restore_through_a_configured_symlink_writes_to_its_target(
    backed_up, tmp_path, restore_dir
):
    """Verify a restore path configured as a symlink restores into the directory it points to."""
    # Given a restore path that is a symlink to a real directory
    mgr = backed_up()
    link = tmp_path / "restore-link"
    link.symlink_to(restore_dir)

    # When restoring through the symlink
    outcome = mgr.restore_backup(link, clean_before_restore=True)

    # Then the files land in the real directory and the symlink is left in place
    assert outcome is RestoreOutcome.RESTORED
    assert link.is_symlink()
    assert (restore_dir / "src" / "foo.txt").is_file()


def test_restore_refuses_a_restore_path_swapped_for_a_symlink(backed_up, tmp_path, restore_dir):
    """Verify a restore path replaced by a symlink after the restore starts is not written through."""
    # Given a restore path that is swapped for a symlink once the archive is fetched
    mgr = backed_up()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("keep")
    real_prepare = LocalBackend.prepare_for_restore

    def prepare_then_swap(self, backup):
        archive = real_prepare(self, backup)
        restore_dir.rmdir()
        restore_dir.symlink_to(elsewhere)
        return archive

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LocalBackend, "prepare_for_restore", prepare_then_swap)

        # When restoring with clean_before_restore, then the restore fails
        with pytest.raises(RestoreFailedError, match="symlink"):
            mgr.restore_backup(restore_dir, clean_before_restore=True)

    # And the directory the symlink points to is untouched
    assert {p.name for p in elsewhere.iterdir()} == {"keep.txt"}


@pytest.mark.parametrize("clean", [True, False], ids=["clean", "overlay"])
def test_restore_into_storage_path_is_rejected(filesystem, backed_up, tmp_path, monkeypatch, clean):
    """Verify restoring into or above a storage location is refused, and below it allowed."""
    _, storage, _ = filesystem
    mgr = backed_up()
    archives_before = {p.name for p in storage.iterdir() if p.is_file()}
    assert archives_before  # the backup archive lives in the storage dir

    # Restoring into the storage dir itself is rejected...
    with pytest.raises(ConfigurationError):
        mgr.restore_backup(storage, clean_before_restore=clean)

    # ...and into a parent that contains the storage dir, where a clean restore empties
    # the storage subtree and an overlay can replace it or add archives to it.
    with pytest.raises(ConfigurationError):
        mgr.restore_backup(tmp_path, clean_before_restore=clean)

    # ...and into a second path to the storage dir. With resolve() unable to collapse the
    # symlink, it stands in for a bind mount, which only the device+inode check can catch.
    alias = tmp_path / "alias"
    alias.symlink_to(storage)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", Path.absolute)
        with pytest.raises(ConfigurationError):
            mgr.restore_backup(alias, clean_before_restore=clean)

    # A subdirectory of the storage dir is outside the index, so restoring there is allowed.
    inside_storage = storage / "restored"
    inside_storage.mkdir()
    assert mgr.restore_backup(inside_storage, clean_before_restore=clean) is RestoreOutcome.RESTORED

    # A restore into a mount of a directory whose subdirectory is also mounted as the storage
    # dir is rejected. Only the mount table shows the overlap. The space checks its escape.
    app_data = tmp_path / "app data"
    app_data.mkdir()
    mount_table = tmp_path / "mountinfo"
    escaped_app_data = str(app_data.resolve()).replace(" ", "\\040")
    mount_table.write_text(
        f"36 25 8:1 /srv/app {escaped_app_data} rw - ext4 /dev/sda1 rw\n"
        f"37 25 8:1 /srv/app/backups {storage.resolve()} rw - ext4 /dev/sda1 rw\n"
    )
    monkeypatch.setattr("ezbak.core._MOUNTINFO_PATH", mount_table)
    with pytest.raises(ConfigurationError):
        mgr.restore_backup(app_data, clean_before_restore=clean)

    # No archive was deleted by any rejected restore.
    assert {p.name for p in storage.iterdir() if p.is_file()} == archives_before


def test_delete_source_after_backup(tmp_path, filesystem):
    """Verify that source paths are deleted after backup."""
    src_dir, dest1, _ = filesystem
    test_file = tmp_path / "test_file.txt"
    test_file.touch()

    backup_manager = ezbak(
        name="test",
        source_paths=[src_dir, test_file],
        storage_paths=[dest1],
        delete_source_after_backup=True,
    )
    assert len(list(src_dir.iterdir())) != 0
    backup_manager.create_backup()

    assert src_dir.is_dir()
    assert not any(src_dir.iterdir())
    assert not test_file.exists()


def _swap_for_symlink(path: Path, target: Path) -> None:
    """Replace the directory at `path` with a symlink to `target`, as a hostile app would."""
    shutil.rmtree(path)
    path.symlink_to(target)


@pytest.mark.parametrize("swapped", ["source", "parent"])
def test_create_backup_refuses_a_source_path_swapped_for_a_symlink(tmp_path, swapped):
    """Verify a symlink planted at a source path or its parent is refused, not followed.

    The application owns the directory around its source, so it can replace either one with a
    link to a directory only ezbak can reach. Following it would archive that directory and,
    with delete_source_after_backup, empty it.
    """
    # Given an app built while the source was a real directory
    source = tmp_path / "volume" / "app" / "uploads"
    source.mkdir(parents=True)
    (source / "legit.txt").write_text("legit")
    outside = tmp_path / "outside"
    (outside / "uploads").mkdir(parents=True)
    markers = [outside / "marker.txt", outside / "uploads" / "marker.txt"]
    for marker in markers:
        marker.write_text("secret")
    storage = tmp_path / "storage"
    storage.mkdir()
    app = ezbak(
        name="test",
        source_paths=[source],
        storage_paths=[storage],
        delete_source_after_backup=True,
    )

    # When the source, or its parent, is then swapped for a symlink to the outside directory
    _swap_for_symlink(source if swapped == "source" else source.parent, outside)

    # Then the backup is refused, nothing is archived, and nothing outside is deleted
    with pytest.raises(ConfigurationError, match=SOURCE_PATH_SYMLINK_REFUSED):
        app.create_backup()
    assert not list(storage.iterdir())
    assert all(marker.read_text() == "secret" for marker in markers)


def test_create_backup_skips_a_file_swapped_for_a_symlink_mid_walk(
    filesystem, tmp_path, monkeypatch
):
    """Verify a file replaced by a symlink after it is listed is skipped, not read through.

    A path-based walk checks an entry's type and then reopens it by name, so an application
    that swaps the file in between gets the link target's bytes archived under its own name.
    """
    # Given a source file that is swapped for a symlink to a secret just before it is opened
    src_dir, dest1, _ = filesystem
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET")
    victim = src_dir / "foo.txt"
    victim.write_text("plain")
    real_open = os.open

    def swap_then_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path == victim.name and dir_fd is not None and not victim.is_symlink():
            victim.unlink()
            victim.symlink_to(secret)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap_then_open)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])

    # When backing up
    backups = app.create_backup()
    monkeypatch.undo()

    # Then the swapped file is left out and the secret never reaches the archive
    assert victim.is_symlink()
    assert backups[0].path is not None
    with tarfile.open(backups[0].path) as tar:
        assert "src/foo.txt" not in tar.getnames()
        contents = [
            extracted.read()
            for member in tar.getmembers()
            if (extracted := tar.extractfile(member)) is not None
        ]
    assert all(b"TOP-SECRET" not in content for content in contents)


@skip_as_root
def test_create_backup_never_opens_a_file_the_filters_exclude(filesystem):
    """Verify an unreadable file that exclude_regex leaves out does not fail the backup."""
    # Given a source holding an unreadable file that the exclude regex matches
    src_dir, dest1, _ = filesystem
    unreadable = src_dir / "secret.key"
    unreadable.write_text("key")
    unreadable.chmod(0)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], exclude_regex=r"\.key$")

    # When backing up
    try:
        backups = app.create_backup()
    finally:
        unreadable.chmod(0o600)

    # Then the backup succeeds without the excluded file
    assert backups[0].path is not None
    with tarfile.open(backups[0].path) as tar:
        assert "src/foo.txt" in tar.getnames()
        assert "src/secret.key" not in tar.getnames()


@skip_as_root
def test_create_backup_reaches_a_source_through_a_search_only_parent(tmp_path):
    """Verify a parent directory needs only execute permission, as a path lookup does."""
    # Given a source whose parent directory grants search but not read permission
    parent = tmp_path / "parent"
    source = parent / "data"
    source.mkdir(parents=True)
    (source / "file.txt").write_text("data")
    storage = tmp_path / "storage"
    storage.mkdir()
    app = ezbak(name="test", source_paths=[source], storage_paths=[storage])
    parent.chmod(0o311)

    # When backing up
    try:
        backups = app.create_backup()
    finally:
        parent.chmod(0o755)

    # Then the source is archived
    assert backups[0].path is not None
    with tarfile.open(backups[0].path) as tar:
        assert "data/file.txt" in tar.getnames()


def test_create_backup_stores_second_hardlink_as_link(filesystem):
    """Verify the walk stores a second hard link as a link member."""
    # Given a source holding two hard links to one file
    src_dir, dest1, _ = filesystem
    (src_dir / "dir1" / "foo.txt").write_text("shared")
    (src_dir / "zlink.txt").hardlink_to(src_dir / "dir1" / "foo.txt")
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])

    # When backing up
    backups = app.create_backup()

    # Then the second link is a link member pointing at the first
    assert backups[0].path is not None
    with tarfile.open(backups[0].path) as tar:
        link = tar.getmember("src/zlink.txt")
        assert link.islnk()
        assert link.linkname == "src/dir1/foo.txt"


def _make_fifo(name: str) -> None:
    os.mkfifo(name)


def _make_socket(name: str) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(name)


@pytest.mark.parametrize(
    argnames=("apparent_size", "warned"),
    argvalues=[
        pytest.param(64 * 1024 * 1024, True, id="sparse"),
        pytest.param(0, False, id="dense"),
    ],
)
def test_backup_warns_about_sparse_files(tmp_path, monkeypatch, apparent_size, warned):
    """Verify a file that is mostly holes is named, since the backup reads it at full size."""
    # Given a source file of a few written bytes, extended with a hole to `apparent_size`
    monkeypatch.setattr(target=ezbak_sources, name="_SPARSE_MIN_UNALLOCATED_BYTES", value=1)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    data = src_dir / "data.bin"
    data.write_bytes(b"payload")
    if apparent_size:
        os.truncate(path=data, length=apparent_size)
    dest = tmp_path / "dest"
    dest.mkdir()
    log_file = tmp_path / "ezbak.log"
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest], log_file=log_file)

    # When backing it up
    backups = app.create_backup()

    # Then only the sparse file is reported
    assert len(backups) == 1
    assert (f"{SPARSE_FILE_WARNING}: {data}" in log_file.read_text()) is warned


@pytest.mark.parametrize("make_special", [_make_fifo, _make_socket], ids=["fifo", "socket"])
def test_backup_skips_special_files_so_restore_succeeds(
    tmp_path, restore_dir, monkeypatch, make_special
):
    """Verify a FIFO or socket in a source is skipped with a warning and the backup restores."""
    # Given a source holding a regular file and a special file
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "data.txt").write_text("payload")
    # Create by relative name: an absolute tmp path can exceed the AF_UNIX path limit
    monkeypatch.chdir(src_dir)
    make_special("special")
    dest = tmp_path / "dest"
    dest.mkdir()
    log_file = tmp_path / "ezbak.log"
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest], log_file=log_file)

    # When backing up and restoring
    backups = app.create_backup()
    outcome = app.restore_backup(restore_dir)

    # Then the backup warns about the skipped file, and the restore brings back only the data
    assert len(backups) == 1
    assert f"{SKIPPED_SPECIAL_FILE_WARNING}: {src_dir / 'special'}" in log_file.read_text()
    assert outcome == RestoreOutcome.RESTORED
    assert (restore_dir / "src" / "data.txt").read_text() == "payload"
    assert not (restore_dir / "src" / "special").exists()


@pytest.mark.parametrize("make_special", [_make_fifo, _make_socket], ids=["fifo", "socket"])
def test_create_backup_skips_a_file_swapped_for_a_special_file_mid_walk(
    tmp_path, monkeypatch, make_special
):
    """Verify a file replaced by a FIFO or socket after it is listed is left out of the archive."""
    # Given a source file that is swapped for a special file just before it is opened
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "data.txt").write_text("payload")
    victim = src_dir / "victim.txt"
    victim.write_text("plain")
    dest = tmp_path / "dest"
    dest.mkdir()
    # Create by relative name: an absolute tmp path can exceed the AF_UNIX path limit
    monkeypatch.chdir(src_dir)
    real_open = os.open

    def swap_then_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path == victim.name and dir_fd is not None and victim.is_file():
            victim.unlink()
            make_special(victim.name)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swap_then_open)
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest])

    # When backing up
    backups = app.create_backup()
    monkeypatch.undo()

    # Then the swapped entry is left out and the rest of the source is archived
    assert not victim.is_file()
    assert backups[0].path is not None
    with tarfile.open(backups[0].path) as tar:
        assert tar.getnames() == ["src/data.txt"]


def test_restore_skips_a_fifo_member_in_a_stored_archive(tmp_path, restore_dir):
    """Verify an archive that holds a FIFO member restores its files and leaves the FIFO out."""
    # Given a stored archive holding a regular file and a FIFO member
    storage = tmp_path / "storage"
    storage.mkdir()
    archive = storage / "test-20250624T084727.tgz"
    payload = b"payload"
    with tarfile.open(archive, "w:gz") as tar:
        data = tarfile.TarInfo("src/data.txt")
        data.size = len(payload)
        tar.addfile(data, io.BytesIO(payload))
        pipe = tarfile.TarInfo("src/pipe")
        pipe.type = tarfile.FIFOTYPE
        tar.addfile(pipe)
    app = ezbak(name="test", storage_paths=[storage])

    # When restoring
    outcome = app.restore_backup(restore_path=restore_dir)

    # Then the file is restored and the FIFO is not
    assert outcome == RestoreOutcome.RESTORED
    assert (restore_dir / "src" / "data.txt").read_bytes() == payload
    assert not (restore_dir / "src" / "pipe").exists()


@pytest.mark.parametrize(
    ("dropped_name", "overrides"),
    [(".DS_Store", {}), ("a.txt", {"exclude_regex": r"/a\.txt$"})],
    ids=["always-excluded", "exclude-regex"],
)
def test_restore_keeps_content_when_first_hardlink_name_is_filtered(
    filesystem, restore_dir, dropped_name, overrides
):
    """Verify a file restores with its content when the filters drop its first-walked link."""
    # Given a file whose other hard link sorts first in the walk and is filtered out
    src_dir, dest1, _ = filesystem
    (src_dir / "kept.txt").write_text("shared content")
    (src_dir / dropped_name).hardlink_to(src_dir / "kept.txt")
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], **overrides)

    # When backing up and restoring
    app.create_backup()
    app.restore_backup(restore_path=restore_dir)

    # Then the kept name restores with the file's content and the dropped name does not
    restored = restore_dir / src_dir.name
    assert (restored / "kept.txt").read_text() == "shared content"
    assert not (restored / dropped_name).exists()


@pytest.mark.parametrize("with_sidecar", [True, False], ids=["checksum-verified", "no-sidecar"])
def test_restore_fails_cleanly_on_a_hardlink_to_a_missing_member(
    tmp_path, restore_dir, with_sidecar
):
    """Verify an archive whose hard link names an absent member fails as RestoreFailedError."""
    # Given a stored archive holding a hard link whose target member is not in the archive
    storage = tmp_path / "storage"
    storage.mkdir()
    archive = storage / "test-20250624T084727.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        link = tarfile.TarInfo("src/data.txt")
        link.type = tarfile.LNKTYPE
        link.linkname = "src/.DS_Store"
        tar.addfile(link)
    if with_sidecar:
        write_sidecar(archive)
    app = ezbak(name="test", storage_paths=[storage])

    # When/Then the restore fails as a restore failure and leaves the destination untouched
    with pytest.raises(RestoreFailedError, match="hard link"):
        app.restore_backup(restore_path=restore_dir)
    assert not any(restore_dir.iterdir())


def _store_archive(
    *, storage: Path, add_members: Callable[[tarfile.TarFile], None], trailing: bytes = b""
) -> None:
    """Write an archive built by `add_members`, plus `trailing` bytes, with a matching sidecar."""
    archive = storage / "test-20250624T084727.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        add_members(tar)
    with archive.open("ab") as handle:
        handle.write(trailing)
    write_sidecar(archive)


def _add_regular_files(*, tar: tarfile.TarFile, count: int, size: int) -> None:
    for index in range(count):
        member = tarfile.TarInfo(f"data/file-{index}.bin")
        member.size = size
        tar.addfile(member, io.BytesIO(b"\0" * size))


@pytest.mark.parametrize(
    argnames=("free_bytes", "free_inodes"),
    argvalues=[
        pytest.param(1000, 10**6, id="bytes"),
        pytest.param(10**9, 3, id="inodes"),
    ],
)
@pytest.mark.parametrize("use_checksums", [True, False], ids=["checksum", "no-checksum"])
def test_restore_refuses_an_archive_larger_than_the_free_capacity(
    tmp_path, restore_dir, monkeypatch, free_bytes, free_inodes, use_checksums
):
    """Verify a backup whose files exceed the restore path's free space or inodes fails cleanly."""
    # Given a stored archive of 4 files of 400 bytes each
    storage = tmp_path / "storage"
    storage.mkdir()
    _store_archive(
        storage=storage, add_members=lambda tar: _add_regular_files(tar=tar, count=4, size=400)
    )
    (restore_dir / "existing.txt").write_text("keep")
    # Given a restore path with less free space or fewer free inodes than the archive needs
    stats = SimpleNamespace(
        f_bavail=free_bytes,
        f_bfree=free_bytes,
        f_frsize=1,
        f_favail=free_inodes,
        f_ffree=free_inodes,
        f_files=10**9,
    )
    monkeypatch.setattr(target=os, name="statvfs", value=lambda _: stats)
    app = ezbak(name="test", storage_paths=[storage], use_checksums=use_checksums)

    # When/Then the restore fails, leaves the restore path untouched, and removes staging
    with pytest.raises(RestoreFailedError, match="does not fit"):
        app.restore_backup(restore_path=restore_dir)
    assert [p.name for p in restore_dir.iterdir()] == ["existing.txt"]


def test_restore_counts_each_directory_once_against_free_inodes(tmp_path, restore_dir, monkeypatch):
    """Verify an archive whose entries exactly fill the free inodes restores."""

    # Given an archive of 2 directories and 2 files, 4 entries in all
    def add_directories_and_files(tar: tarfile.TarFile) -> None:
        for name in ("data", "data/nested"):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            tar.addfile(directory)
        _add_regular_files(tar=tar, count=2, size=10)

    storage = tmp_path / "storage"
    storage.mkdir()
    _store_archive(storage=storage, add_members=add_directories_and_files)
    # Given a restore path with exactly 4 free inodes
    stats = SimpleNamespace(
        f_bavail=10**9, f_bfree=10**9, f_frsize=1, f_favail=4, f_ffree=4, f_files=10**9
    )
    monkeypatch.setattr(target=os, name="statvfs", value=lambda _: stats)
    app = ezbak(name="test", storage_paths=[storage])

    # When/Then the restore succeeds
    assert app.restore_backup(restore_path=restore_dir) is RestoreOutcome.RESTORED
    assert (restore_dir / "data" / "file-1.bin").is_file()


def test_restore_rejects_data_past_the_archive_end(tmp_path, restore_dir):
    """Verify an archive padded far past its end fails without reading the padding."""
    # Given an archive with 2 MiB appended and a sidecar that matches the padded file
    storage = tmp_path / "storage"
    storage.mkdir()
    _store_archive(
        storage=storage,
        add_members=lambda tar: _add_regular_files(tar=tar, count=1, size=10),
        trailing=b"\0" * (2 * 1024 * 1024),
    )
    app = ezbak(name="test", storage_paths=[storage])

    # When/Then the restore fails and leaves the restore path untouched
    with pytest.raises(RestoreFailedError, match="past its end"):
        app.restore_backup(restore_path=restore_dir)
    assert not any(restore_dir.iterdir())


def test_restore_rejects_a_sparse_member(tmp_path, restore_dir):
    """Verify a sparse archive member, which ezbak never writes, fails the restore."""

    # Given an archive holding a member that declares a GNU sparse map
    def add_sparse(tar: tarfile.TarFile) -> None:
        member = tarfile.TarInfo("data/sparse.bin")
        member.size = 5
        member.pax_headers = {"GNU.sparse.map": "0,5", "GNU.sparse.size": str(10**12)}
        tar.addfile(member, io.BytesIO(b"x" * 5))

    storage = tmp_path / "storage"
    storage.mkdir()
    _store_archive(storage=storage, add_members=add_sparse)
    app = ezbak(name="test", storage_paths=[storage])

    # When/Then the restore fails and leaves the restore path untouched
    with pytest.raises(RestoreFailedError, match="sparse"):
        app.restore_backup(restore_path=restore_dir)
    assert not any(restore_dir.iterdir())


@pytest.mark.parametrize(
    argnames=("version", "refused"),
    argvalues=[
        pytest.param((3, 11, 12), True, id="3.11.12"),
        pytest.param((3, 12, 10), True, id="3.12.10"),
        pytest.param((3, 13, 3), True, id="3.13.3"),
        pytest.param((3, 12, 11), False, id="3.12.11"),
        pytest.param((3, 14, 0), False, id="3.14.0"),
    ],
)
def test_restore_refuses_a_python_with_a_bypassable_tarfile_filter(
    filesystem, backed_up, restore_dir, monkeypatch, version, refused
):
    """Verify restore runs only on a Python whose tarfile "data" filter has its bypass fixes."""
    # Given a backup and a running Python of `version`
    app = backed_up()
    monkeypatch.setattr(target=sys, name="version_info", value=(*version, "final", 0))

    # When/Then the restore is refused before it touches the restore path, or it succeeds
    if refused:
        with pytest.raises(ConfigurationError, match=r"requires Python"):
            app.restore_backup(restore_path=restore_dir)
        assert not any(restore_dir.iterdir())
    else:
        assert app.restore_backup(restore_path=restore_dir) is RestoreOutcome.RESTORED


def test_delete_source_after_backup_keeps_a_file_replaced_after_archiving(
    tmp_path, filesystem, mocker
):
    """Verify a file source swapped for another file during the run is not deleted.

    Deletion must remove only what was archived, so a replacement is left for the next run.
    """
    # Given a file source that is replaced while the archive is being written to storage
    _, dest1, _ = filesystem
    source = tmp_path / "data.txt"
    source.write_text("archived")
    app = ezbak(
        name="test", source_paths=[source], storage_paths=[dest1], delete_source_after_backup=True
    )
    write_to_backends = app._write_to_backends

    def replace_then_write(
        tmp_backup: Path, checksum: str | None
    ) -> tuple[list[Backup], list[str]]:
        source.unlink()
        source.write_text("replacement")
        return write_to_backends(tmp_backup, checksum)

    mocker.patch.object(app, "_write_to_backends", side_effect=replace_then_write)

    # When backing up
    app.create_backup()

    # Then the replacement survives
    assert source.read_text() == "replacement"


def test_create_writes_local_sidecar(filesystem) -> None:
    """Verify create_backup writes a .sha256 sidecar next to the local archive."""
    # Given: A backup manager configured with a single local destination
    src_dir, dest1, _ = filesystem
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1])

    # When: Creating a backup
    backups = app.create_backup()

    # Then: A sidecar file exists next to the archive and matches its digest
    archive = backups[0].path
    assert archive is not None
    sidecar = archive.parent / (archive.name + ".sha256")
    assert sidecar.exists()
    assert hashlib.sha256(archive.read_bytes()).hexdigest() in sidecar.read_text()


def test_create_no_checksum_when_disabled(filesystem) -> None:
    """Verify no sidecar is written when use_checksums is disabled."""
    # Given: A backup manager with checksums disabled
    src_dir, dest1, _ = filesystem
    app = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], use_checksums=False)

    # When: Creating a backup
    app.create_backup()

    # Then: No sidecar file is created
    assert not list(dest1.glob("*.sha256"))


def _corrupt_archive_bytes(archive: Path) -> None:
    """Overwrite the start of `archive` so its bytes no longer match the sidecar digest."""
    with archive.open("r+b") as handle:
        handle.write(b"\x00\x01\x02\x03")


def _write_wrong_sidecar_digest(archive: Path) -> None:
    """Rewrite the sidecar to a well-formed digest that cannot match `archive`."""
    sidecar = archive.parent / (archive.name + ".sha256")
    sidecar.write_text(f"{'0' * 64}  {archive.name}\n")


@pytest.mark.parametrize(
    "tamper",
    [_corrupt_archive_bytes, _write_wrong_sidecar_digest],
    ids=["corrupt-archive-bytes", "wrong-sidecar-digest"],
)
def test_restore_rejects_digest_mismatch(filesystem, backed_up, restore_dir, tamper) -> None:
    """Verify an archive that does not match its sidecar digest fails before the live dir is touched."""
    # Given: a backup whose archive and sidecar disagree
    _, dest1, _ = filesystem
    app = backed_up()
    tamper(next(dest1.glob("*.tgz")))

    # When/Then: the restore fails and leaves the destination untouched
    with pytest.raises(RestoreFailedError, match="Checksum mismatch"):
        app.restore_backup(restore_path=restore_dir)
    assert not any(restore_dir.iterdir())


@pytest.mark.parametrize("use_checksums", [True, False], ids=["checksum", "no-checksum"])
def test_restore_rejects_truncated_archive(filesystem, restore_dir, use_checksums) -> None:
    """Verify a truncated archive fails the restore with RestoreFailedError, not a crash."""
    # Given: a backup whose archive lost its second half
    src_dir, dest1, _ = filesystem
    (src_dir / "foo.txt").write_bytes(os.urandom(64 * 1024))
    app = ezbak(
        name="test", source_paths=[src_dir], storage_paths=[dest1], use_checksums=use_checksums
    )
    app.create_backup()
    archive = next(dest1.glob("*.tgz"))
    archive.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])

    # When/Then: the restore fails cleanly and leaves the restore path untouched
    with pytest.raises(RestoreFailedError):
        app.restore_backup(restore_path=restore_dir)
    assert not any(restore_dir.iterdir())


def test_restore_skips_verification_when_checksums_disabled(
    filesystem, backed_up, restore_dir
) -> None:
    """Verify restore ignores the sidecar entirely when use_checksums is disabled."""
    # Given: a backup with an intact archive but a sidecar whose digest cannot match
    src_dir, dest1, _ = filesystem
    backed_up()
    _write_wrong_sidecar_digest(next(dest1.glob("*.tgz")))

    # Given: a manager with checksums disabled
    app_off = ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1], use_checksums=False)

    # When/Then: the mismatching sidecar is ignored and the restore succeeds
    assert app_off.restore_backup(restore_path=restore_dir) is RestoreOutcome.RESTORED


def _delete_sidecar(sidecar: Path) -> None:
    """Remove the checksum sidecar."""
    sidecar.unlink()


def _write_non_utf8_sidecar(sidecar: Path) -> None:
    """Replace the checksum sidecar with bytes that do not decode as UTF-8."""
    sidecar.write_bytes(b"\xff\xfe\x00\x01garbage")


@pytest.mark.parametrize(
    "spoil",
    [_delete_sidecar, _write_non_utf8_sidecar],
    ids=["missing-sidecar", "non-utf8-sidecar"],
)
def test_restore_proceeds_without_a_usable_sidecar(
    filesystem, backed_up, restore_dir, spoil
) -> None:
    """Verify a restore proceeds unverified when the checksum sidecar is missing or unreadable."""
    # Given: a backup whose sidecar cannot be used
    src_dir, dest1, _ = filesystem
    app = backed_up()
    spoil(next(dest1.glob("*.sha256")))

    # When: restoring
    outcome = app.restore_backup(restore_path=restore_dir)

    # Then: the restore succeeds with every file
    assert outcome is RestoreOutcome.RESTORED
    assert relative_tree(restore_dir / src_dir.name) == relative_tree(src_dir)


def test_local_prune_deletes_sidecar(filesystem, backed_up) -> None:
    """Verify prune removes a pruned archive's sidecar, leaving none orphaned."""
    _, dest1, _ = filesystem
    app = backed_up(keep_last=1)
    app.create_backup()
    app.prune_backups()

    assert len(list(dest1.glob("*.tgz"))) == 1
    assert len(list(dest1.glob("*.sha256"))) == 1


def _change_file_keeping_mtime(path: Path) -> None:
    """Rewrite a file's bytes and restore its size and mtime, so only the content differs."""
    before = path.stat()
    original = path.read_bytes()
    assert original, "the file must hold content to change in place"
    path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


@pytest.mark.parametrize("with_sqlite", [False, True], ids=["files", "sqlite"])
def test_skip_unchanged_writes_nothing_when_content_matches(filesystem, with_sqlite) -> None:
    """Verify skip_unchanged writes no archive when the newest backup holds the same content."""
    # Given: An app with skip_unchanged that has backed up once, optionally of a database
    src_dir, dest1, _ = filesystem
    db = src_dir / "app.db"
    if with_sqlite:
        make_db(db)
    app = ezbak(
        name="test",
        source_paths=[src_dir],
        storage_paths=[dest1],
        sqlite_paths=[db] if with_sqlite else [],
        skip_unchanged=True,
    )
    backup_at(app, hour=1)

    # When: Backing up again with nothing changed
    created = backup_at(app, hour=2)

    # Then: Nothing is written and no staged archive is left behind
    assert created == []
    assert len(app.list_backups()) == 1
    assert list(app.tmp_dir.iterdir()) == []


@pytest.mark.parametrize("change", ["file-content", "sqlite-wal"])
def test_skip_unchanged_writes_when_content_changes(filesystem, change) -> None:
    """Verify skip_unchanged writes a backup after a content change that keeps size and mtime."""
    # Given: An app with skip_unchanged that has backed up a file and a database once
    src_dir, dest1, _ = filesystem
    foo = src_dir / "foo.txt"
    foo.write_text("original", encoding="utf-8")
    db = src_dir / "app.db"
    make_db(db)
    app = ezbak(
        name="test",
        source_paths=[src_dir],
        storage_paths=[dest1],
        sqlite_paths=[db],
        skip_unchanged=True,
    )
    backup_at(app, hour=1)

    # When: The file or the database changes and the app backs up again
    if change == "file-content":
        _change_file_keeping_mtime(foo)
    else:
        write_uncheckpointed(db, "new value")
    created = backup_at(app, hour=2)

    # Then: A new backup is written
    assert len(created) == 1
    assert len(app.list_backups()) == 2


@pytest.mark.parametrize(
    "damage",
    [
        "missing-archive",
        "missing-sidecar",
        "truncated-archive",
        pytest.param("unreadable-archive", marks=skip_as_root),
    ],
)
def test_skip_unchanged_decides_per_storage_location(filesystem, damage) -> None:
    """Verify a location without a matching newest backup is written while the other skips."""
    # Given: Two storage locations that both hold the first backup
    src_dir, dest1, dest2 = filesystem
    app = ezbak(
        name="test", source_paths=[src_dir], storage_paths=[dest1, dest2], skip_unchanged=True
    )
    backup_at(app, hour=1)

    # And: The second location lost its archive or its checksum file, or holds a truncated
    # or unreadable archive beside a checksum file that still matches the new archive
    archive = next(dest2.glob("*.tgz"))
    if damage == "missing-archive":
        for path in dest2.iterdir():
            path.unlink()
    elif damage == "missing-sidecar":
        next(dest2.glob("*.sha256")).unlink()
    elif damage == "unreadable-archive":
        archive.chmod(0o000)
    else:
        archive.write_bytes(archive.read_bytes()[:20])

    # When: Backing up again with nothing changed
    created = backup_at(app, hour=2)

    # Then: Only the second location receives a new backup
    assert [backup.path.parent for backup in created if backup.path] == [dest2]
    assert len(list(dest1.glob("*.tgz"))) == 1


def test_skip_unchanged_writes_before_deleting_source(filesystem) -> None:
    """Verify delete_source_after_backup always writes a fresh archive before deleting the source."""
    # Given: A first backup of the source
    src_dir, dest1, _ = filesystem
    backup_at(ezbak(name="test", source_paths=[src_dir], storage_paths=[dest1]), hour=1)
    app = ezbak(
        name="test",
        source_paths=[src_dir],
        storage_paths=[dest1],
        skip_unchanged=True,
        delete_source_after_backup=True,
    )

    # When: Backing up unchanged sources with delete_source_after_backup
    created = backup_at(app, hour=2)

    # Then: A fresh archive is written, and the source is emptied
    assert len(created) == 1
    assert list(src_dir.iterdir()) == []


def test_skip_unchanged_writes_skipped_locations_when_another_write_fails(
    filesystem, mocker
) -> None:
    """Verify a failed write sends the archive to skipped locations, so the newest backup stays current."""
    # Given: content A in both locations, then content B in the first location only
    src_dir, dest1, dest2 = filesystem
    foo = src_dir / "foo.txt"
    foo.write_text("original", encoding="utf-8")
    app = ezbak(
        name="test", source_paths=[src_dir], storage_paths=[dest1, dest2], skip_unchanged=True
    )
    backup_at(app, hour=1)
    first_mtime = foo.stat().st_mtime_ns
    _change_file_keeping_mtime(foo)
    backup_at(app, hour=2)
    for path in dest2.iterdir():
        if "T02" in path.name:
            path.unlink()

    # And: the content reverts to A, and writing to the first location fails
    foo.write_text("original", encoding="utf-8")
    os.utime(foo, ns=(first_mtime, first_mtime))
    real_write = LocalBackend.write

    def _fail_dest1(self, *, tmp_backup, storage_location, checksum):
        if storage_location.storage_path == dest1:
            raise StorageWriteError(dest1)
        return real_write(
            self, tmp_backup=tmp_backup, storage_location=storage_location, checksum=checksum
        )

    mocker.patch.object(LocalBackend, "write", autospec=True, side_effect=_fail_dest1)

    # When: backing up again
    with pytest.raises(BackupFailedError):
        backup_at(app, hour=3)

    # Then: the second location receives A, so the newest backup overall holds the live content
    assert [path.name for path in dest2.glob("*T03*.tgz")]
