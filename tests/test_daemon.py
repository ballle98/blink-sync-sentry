"""Tests for watch-mode deletion verification and full-drive guarding."""

from __future__ import annotations

import datetime
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

from blink_sync_sentry.cleanup import CleanupResult, PurgeResult
from blink_sync_sentry.daemon import WatchDaemon


def _make_clip(clip_id: int) -> MagicMock:
    clip = MagicMock()
    clip.id = clip_id
    clip.created_at = datetime.datetime(2025, 6, 1, tzinfo=datetime.UTC)
    clip.size = str(1_000_000 / 1024)
    return clip


def _make_cfg(*, purge_when_full: bool = False) -> MagicMock:
    cfg = MagicMock()
    cfg.watch.interval_minutes = 60
    cfg.watch.purge_when_full = purge_when_full
    cfg.request_delay_seconds = 0
    cfg.effective_retention.return_value = MagicMock(
        retention_days=1, max_usage_gb=None
    )
    cfg.effective_archive_dir.return_value = None
    cfg.effective_archive_retention_days.return_value = None
    return cfg


def _make_daemon(*, purge_when_full: bool = False) -> tuple[WatchDaemon, MagicMock]:
    sync = MagicMock()
    sync.name = "test"
    acct = MagicMock()
    acct.name = "home"
    daemon = WatchDaemon(
        [(MagicMock(), sync, acct)], _make_cfg(purge_when_full=purge_when_full)
    )
    return daemon, sync


def _status(used: int | None, *, full: bool = False) -> MagicMock:
    status = MagicMock()
    status.used_percent = used
    status.full = full
    status.is_nearly_full = full or (used is not None and used >= 90)
    return status


class TestVerifyPreviousDeletions:
    def test_reports_clips_still_listed(self) -> None:
        daemon = WatchDaemon([], _make_cfg())
        daemon._pending["home/test"] = [1, 2]

        still = daemon._verify_previous_deletions("home/test", [_make_clip(2)])

        assert still == [2]
        assert "home/test" not in daemon._pending

    def test_all_gone(self) -> None:
        daemon = WatchDaemon([], _make_cfg())
        daemon._pending["home/test"] = [1, 2]

        assert daemon._verify_previous_deletions("home/test", []) == []

    def test_nothing_pending(self) -> None:
        daemon = WatchDaemon([], _make_cfg())
        assert daemon._verify_previous_deletions("home/test", [_make_clip(1)]) == []


class TestRunCycle:
    async def test_records_deleted_ids_for_next_cycle(self) -> None:
        daemon, _ = _make_daemon()

        result = CleanupResult(deleted=[7, 8])
        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[_make_clip(7), _make_clip(8)]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion",
                return_value=[_make_clip(7), _make_clip(8)],
            ),
            patch(
                "blink_sync_sentry.daemon.run_cleanup",
                new=AsyncMock(return_value=result),
            ),
        ):
            await daemon._run_cycle()

        assert daemon._pending == {"home/test": [7, 8]}

    async def test_verifies_previous_cycle_before_cleaning(self) -> None:
        daemon, _ = _make_daemon()
        daemon._pending["home/test"] = [7]

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[_make_clip(7)]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion",
                return_value=[],
            ),
            patch(
                "blink_sync_sentry.daemon.run_cleanup",
                new=AsyncMock(return_value=CleanupResult()),
            ) as cleanup,
        ):
            await daemon._run_cycle()

        cleanup.assert_not_called()
        # Verification raised the alarm and cleared the pending set.
        assert daemon._pending == {}


class TestFullDriveGuard:
    async def test_warns_when_full_with_nothing_to_delete(self, caplog) -> None:
        daemon, _ = _make_daemon()

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(97)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
            patch(
                "blink_sync_sentry.daemon.purge_all_clips", new=AsyncMock()
            ) as purger,
        ):
            await daemon._run_cycle()

        purger.assert_not_awaited()
        assert "retention has nothing left to delete" in caplog.text
        assert "home/test" in daemon._full_alerted

    async def test_alert_is_logged_once_until_usage_recovers(self, caplog) -> None:
        daemon, _ = _make_daemon()

        def _patches(status):
            return (
                patch(
                    "blink_sync_sentry.daemon.fetch_manifest",
                    new=AsyncMock(return_value=[]),
                ),
                patch(
                    "blink_sync_sentry.daemon.fetch_storage_status",
                    new=AsyncMock(return_value=status),
                ),
                patch(
                    "blink_sync_sentry.daemon.select_clips_for_deletion",
                    return_value=[],
                ),
            )

        for _ in range(3):
            with ExitStack() as stack:
                for ctx in _patches(_status(97)):
                    stack.enter_context(ctx)
                await daemon._run_cycle()

        assert caplog.text.count("retention has nothing left to delete") == 1

        # Recovery clears the throttle so a future incident is reported again.
        with ExitStack() as stack:
            for ctx in _patches(_status(5)):
                stack.enter_context(ctx)
            await daemon._run_cycle()

        assert "home/test" not in daemon._full_alerted

    async def test_does_not_warn_while_retention_can_still_free_space(
        self, caplog
    ) -> None:
        daemon, _ = _make_daemon()

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[_make_clip(1)]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(95)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion",
                return_value=[_make_clip(1)],
            ),
        ):
            await daemon._run_cycle()

        assert "retention has nothing left to delete" not in caplog.text

    async def test_purges_only_when_opt_in(self) -> None:
        daemon, _ = _make_daemon(purge_when_full=True)
        purge = PurgeResult(verified=True, command_accepted=True, usage_before=97)

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(97)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
            patch(
                "blink_sync_sentry.daemon.purge_all_clips",
                new=AsyncMock(return_value=purge),
            ) as purger,
        ):
            await daemon._run_cycle()

        purger.assert_awaited_once()
        assert purger.await_args.kwargs["force"] is True
        assert daemon._cycle_errors == 0

    async def test_failed_opt_in_purge_counts_as_a_cycle_error(self) -> None:
        daemon, _ = _make_daemon(purge_when_full=True)
        purge = PurgeResult(verified=False, command_accepted=True, note="no drop")

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(97)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
            patch(
                "blink_sync_sentry.daemon.purge_all_clips",
                new=AsyncMock(return_value=purge),
            ),
        ):
            await daemon._run_cycle()

        assert daemon._cycle_errors == 1

    async def test_drive_below_threshold_does_nothing(self) -> None:
        daemon, _ = _make_daemon(purge_when_full=True)

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[_make_clip(1)]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(40)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
            patch(
                "blink_sync_sentry.daemon.purge_all_clips", new=AsyncMock()
            ) as purger,
        ):
            await daemon._run_cycle()

        purger.assert_not_awaited()


class TestRunOnce:
    async def test_returns_true_on_a_clean_cycle(self) -> None:
        daemon, _ = _make_daemon()

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(5)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
        ):
            assert await daemon.run_once() is True

    async def test_returns_false_when_a_target_raises(self) -> None:
        daemon, _ = _make_daemon()

        with patch(
            "blink_sync_sentry.daemon.fetch_manifest",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            assert await daemon.run_once() is False


class TestArchivePruning:
    async def test_prunes_with_force_when_configured(self) -> None:
        daemon, _ = _make_daemon()
        daemon.cfg.effective_archive_dir.return_value = "/tmp/archive"
        daemon.cfg.effective_archive_retention_days.return_value = 30

        with (
            patch(
                "blink_sync_sentry.daemon.fetch_manifest",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "blink_sync_sentry.daemon.fetch_storage_status",
                new=AsyncMock(return_value=_status(5)),
            ),
            patch(
                "blink_sync_sentry.daemon.select_clips_for_deletion", return_value=[]
            ),
            patch(
                "blink_sync_sentry.daemon.prune_archive",
                return_value=MagicMock(removed=["/tmp/archive/a.mp4"]),
            ) as pruner,
        ):
            await daemon._run_cycle()

        pruner.assert_called_once()
        assert pruner.call_args.kwargs["force"] is True
