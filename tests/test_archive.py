"""Tests for archive-directory retention pruning."""

from __future__ import annotations

import datetime
import os
from pathlib import Path

from blink_sync_sentry.cleanup import prune_archive

NOW = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.UTC)


def _write(path: Path, age_days: int) -> Path:
    path.write_bytes(b"x")
    mtime = (NOW - datetime.timedelta(days=age_days)).timestamp()
    os.utime(path, (mtime, mtime))
    return path


class TestPruneArchive:
    def test_dry_run_deletes_nothing(self, tmp_path: Path) -> None:
        old = _write(tmp_path / "old.mp4", 60)
        new = _write(tmp_path / "new.mp4", 1)

        result = prune_archive(tmp_path, 30, force=False, now=NOW)

        assert result.dry_run is True
        assert result.removed == []
        assert result.would_remove == [str(old)]
        assert old.exists()
        assert new.exists()

    def test_force_removes_only_old_mp4_files(self, tmp_path: Path) -> None:
        old = _write(tmp_path / "old.mp4", 60)
        new = _write(tmp_path / "new.mp4", 1)
        other = _write(tmp_path / "notes.txt", 60)
        subdir = tmp_path / "nested"
        subdir.mkdir()
        nested = _write(subdir / "old.mp4", 60)

        result = prune_archive(tmp_path, 30, force=True, now=NOW)

        assert result.dry_run is False
        assert result.removed == [str(old)]
        assert not old.exists()
        assert new.exists()
        assert other.exists()
        assert nested.exists()

    def test_non_positive_retention_is_a_noop(self, tmp_path: Path) -> None:
        old = _write(tmp_path / "old.mp4", 60)

        assert prune_archive(tmp_path, 0, force=True, now=NOW).removed == []
        assert old.exists()

    def test_missing_directory_is_a_noop(self, tmp_path: Path) -> None:
        result = prune_archive(tmp_path / "nope", 30, force=True, now=NOW)

        assert result.removed == []
        assert result.would_remove == []
