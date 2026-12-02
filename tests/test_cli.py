"""Tests for CLI cleanup orchestration and exit codes."""

from __future__ import annotations

import argparse
import datetime
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from blink_sync_sentry.cleanup import CleanupResult, PurgeResult
from blink_sync_sentry.cli import (
    EXIT_DRY_RUN,
    EXIT_ERROR,
    EXIT_OK,
    _cmd_clean,
    _cmd_watch,
    _prune_archive_dir,
)


def _make_clip(clip_id: int) -> MagicMock:
    clip = MagicMock()
    clip.id = clip_id
    return clip


def _make_cfg() -> MagicMock:
    cfg = MagicMock()
    cfg.request_delay_seconds = 0
    cfg.effective_retention.return_value = MagicMock(
        retention_days=1, max_usage_gb=None
    )
    cfg.effective_archive_dir.return_value = None
    return cfg


def _make_args(*, force: bool) -> argparse.Namespace:
    return argparse.Namespace(
        force=force,
        use_json=False,
        sync_module_name="test",
        retention_days=1,
        max_usage_gb=None,
        archive_dir=None,
    )


def _make_sync() -> MagicMock:
    sync = MagicMock()
    sync.name = "test"
    sync.local_storage = True
    return sync


async def _run_clean(force: bool, *, deleted: list[int], still_present: list[int]) -> int:
    acct = MagicMock()
    acct.name = "home"
    sync = _make_sync()
    blink = MagicMock()
    blink.sync = {"test": sync}

    with (
        patch("blink_sync_sentry.cli.create_blink", new=AsyncMock(return_value=blink)),
        patch("blink_sync_sentry.cli.close_blink", new=AsyncMock()),
        patch(
            "blink_sync_sentry.cli.fetch_manifest",
            new=AsyncMock(return_value=[_make_clip(1)]),
        ),
        patch("blink_sync_sentry.cli.fetch_storage_status", new=AsyncMock(return_value=None)),
        patch(
            "blink_sync_sentry.cli.select_clips_for_deletion",
            return_value=[_make_clip(1)],
        ),
        patch(
            "blink_sync_sentry.cli.run_cleanup",
            new=AsyncMock(return_value=CleanupResult(deleted=deleted)),
        ) as cleanup,
        patch(
            "blink_sync_sentry.cli.verify_deletions",
            new=AsyncMock(return_value=still_present),
        ) as verify,
    ):
        code = await _cmd_clean(_make_cfg(), _make_args(force=force), [acct])

    if not force:
        cleanup.assert_not_called()
        verify.assert_not_called()
    return code


class TestCleanExitCodes:
    async def test_dry_run_exits_two_without_deleting(self) -> None:
        assert await _run_clean(False, deleted=[], still_present=[]) == EXIT_DRY_RUN

    async def test_verified_deletions_exit_zero(self) -> None:
        assert await _run_clean(True, deleted=[1], still_present=[]) == EXIT_OK

    async def test_clips_still_present_exit_one(self) -> None:
        assert await _run_clean(True, deleted=[1], still_present=[1]) == EXIT_ERROR


async def _run_purge(force: bool, *, verified: bool) -> tuple[int, AsyncMock]:
    acct = MagicMock()
    acct.name = "home"
    sync = _make_sync()
    blink = MagicMock()
    blink.sync = {"test": sync}
    cfg = _make_cfg()
    # A purge does not need a retention policy configured.
    cfg.effective_retention.return_value = MagicMock(
        retention_days=None, max_usage_gb=None
    )

    args = _make_args(force=force)
    args.purge_all = True
    purge = PurgeResult(
        skipped_dry_run=not force, verified=verified, command_accepted=force
    )
    with (
        patch("blink_sync_sentry.cli.create_blink", new=AsyncMock(return_value=blink)),
        patch("blink_sync_sentry.cli.close_blink", new=AsyncMock()),
        patch("blink_sync_sentry.cli.format_purge_result"),
        patch(
            "blink_sync_sentry.cli.fetch_manifest", new=AsyncMock(return_value=[])
        ) as manifest,
        patch(
            "blink_sync_sentry.cli.fetch_storage_status", new=AsyncMock(return_value=None)
        ),
        patch(
            "blink_sync_sentry.cli.purge_all_clips",
            new=AsyncMock(return_value=purge),
        ) as purger,
    ):
        code = await _cmd_clean(cfg, args, [acct])

    if not force:
        manifest.assert_not_awaited()
    return code, purger


class TestPurgeExitCodes:
    async def test_dry_run_exits_two_without_purging(self) -> None:
        code, purger = await _run_purge(False, verified=False)

        assert code == EXIT_DRY_RUN
        purger.assert_not_awaited()

    async def test_verified_purge_exits_zero(self) -> None:
        code, purger = await _run_purge(True, verified=True)

        assert code == EXIT_OK
        purger.assert_awaited_once()
        assert purger.await_args.kwargs["force"] is True

    async def test_unverified_purge_exits_one(self) -> None:
        code, _ = await _run_purge(True, verified=False)

        assert code == EXIT_ERROR


class TestWatchOnce:
    async def _run_once(self, *, ok: bool) -> tuple[int, MagicMock]:
        acct = MagicMock()
        acct.name = "home"
        sync = _make_sync()
        blink = MagicMock()
        blink.sync = {"test": sync}
        acct.sync_module_names = []
        cfg = _make_cfg()
        cfg.watch.purge_when_full = False

        daemon = MagicMock()
        daemon.run_once = AsyncMock(return_value=ok)
        daemon.run = AsyncMock()

        args = argparse.Namespace(
            force=True,
            once=True,
            sync_module_name="test",
        )
        with (
            patch("blink_sync_sentry.cli.create_blink", new=AsyncMock(return_value=blink)),
            patch("blink_sync_sentry.cli.close_blink", new=AsyncMock()),
            patch("blink_sync_sentry.cli._resolve_syncs", return_value=[sync]),
            patch("blink_sync_sentry.cli.WatchDaemon", return_value=daemon),
        ):
            code = await _cmd_watch(cfg, args, [acct])

        daemon.run.assert_not_awaited()
        return code, daemon

    async def test_once_success_exits_zero(self) -> None:
        code, daemon = await self._run_once(ok=True)

        assert code == EXIT_OK
        daemon.run_once.assert_awaited_once()

    async def test_once_failure_exits_one(self) -> None:
        code, _ = await self._run_once(ok=False)

        assert code == EXIT_ERROR


class TestArchiveRetentionInClean:
    def _cfg(self, tmp_path) -> MagicMock:
        cfg = _make_cfg()
        cfg.effective_archive_dir.return_value = str(tmp_path)
        cfg.effective_archive_retention_days.return_value = 30
        return cfg

    def _old_file(self, tmp_path) -> Path:
        path = tmp_path / "old.mp4"
        path.write_bytes(b"x")
        mtime = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=60)).timestamp()
        os.utime(path, (mtime, mtime))
        return path

    def test_dry_run_keeps_archived_files(self, tmp_path) -> None:
        old = self._old_file(tmp_path)

        _prune_archive_dir(self._cfg(tmp_path), MagicMock(), force=False)

        assert old.exists()

    def test_force_prunes_archived_files(self, tmp_path) -> None:
        old = self._old_file(tmp_path)

        _prune_archive_dir(self._cfg(tmp_path), MagicMock(), force=True)

        assert not old.exists()
