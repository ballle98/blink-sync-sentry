"""Watch-mode daemon: periodic clean cycle with graceful shutdown.

Supports watching multiple sync modules across multiple Blink accounts.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from blink_sync_sentry.cleanup import prune_archive, purge_all_clips, run_cleanup
from blink_sync_sentry.storage import (
    fetch_manifest,
    fetch_storage_status,
    select_clips_for_deletion,
)

if TYPE_CHECKING:
    from blinkpy.blinkpy import Blink
    from blinkpy.sync_module import BlinkSyncModule, LocalStorageMediaItem

    from blink_sync_sentry.config import AccountConfig, AppConfig

_LOGGER = logging.getLogger(__name__)


class WatchDaemon:
    """Runs cleanup on a fixed interval until stopped.

    *targets* is a list of ``(Blink, BlinkSyncModule, AccountConfig)`` tuples
    representing every sync module that should be monitored.
    """

    def __init__(
        self,
        targets: Sequence[tuple[Blink, BlinkSyncModule, AccountConfig]],
        cfg: AppConfig,
    ) -> None:
        self.targets = targets
        self.cfg = cfg
        self._stop_event = asyncio.Event()
        # Clip IDs deleted in the previous cycle, keyed by "account/sync",
        # verified against the next cycle's manifest (which costs nothing extra).
        self._pending: dict[str, list[int]] = {}
        # Labels already warned about a full drive, so a stuck module does not
        # log the same ERROR every interval. Cleared once usage recovers.
        self._full_alerted: set[str] = set()
        # Non-zero when any target failed during the last cycle (used by --once).
        self._cycle_errors = 0

    async def run(self) -> None:
        """Start the watch loop. Blocks until a stop signal is received."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._request_stop)

        interval_sec = self.cfg.watch.interval_minutes * 60
        _LOGGER.info(
            "Watch daemon started — monitoring %d sync module(s) across %d account(s). "
            "Interval: %d min. Ctrl-C or SIGTERM to stop.",
            len(self.targets),
            len({a.name for _, _, a in self.targets}),
            self.cfg.watch.interval_minutes,
        )

        while not self._stop_event.is_set():
            await self._run_cycle()
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=interval_sec
                )
            except TimeoutError:
                pass  # Normal: timeout means it's time for the next cycle.

        _LOGGER.info("Watch daemon shutting down gracefully.")

    async def run_once(self) -> bool:
        """Run exactly one cycle and return True when every target succeeded.

        Intended for cron or systemd timers: the caller maps ``False`` to a
        non-zero exit code so a scheduler can alert on failures.
        """
        _LOGGER.info("Running a single watch cycle (--once).")
        await self._run_cycle()
        return self._cycle_errors == 0

    async def _run_cycle(self) -> None:
        """Execute one clean cycle across all targets."""
        _LOGGER.info("=== Watch cycle starting ===")
        self._cycle_errors = 0
        for blink, sync, acct in self.targets:
            label = f"{acct.name}/{sync.name}"
            try:
                retention = self.cfg.effective_retention(acct)
                archive_dir = self.cfg.effective_archive_dir(acct)

                clips = await fetch_manifest(sync)
                self._verify_previous_deletions(label, clips)
                to_delete = select_clips_for_deletion(
                    clips,
                    retention_days=retention.retention_days,
                    max_usage_gb=retention.max_usage_gb,
                )
                if not to_delete:
                    _LOGGER.info("[%s] Nothing to clean.", label)
                    await self._guard_full_drive(
                        label, blink, sync, acct, clips, archive_dir
                    )
                    self._prune_archive(label, acct)
                    continue

                result = await run_cleanup(
                    blink,
                    to_delete,
                    force=True,
                    archive_dir=archive_dir,
                    request_delay=self.cfg.request_delay_seconds,
                )
                if result.deleted:
                    self._pending[label] = list(result.deleted)
                if result.failed:
                    self._cycle_errors += 1
                _LOGGER.info(
                    "[%s] Cycle result: %d deleted, %d failed.",
                    label,
                    len(result.deleted),
                    len(result.failed),
                )

                deleted_ids = set(result.deleted)
                remaining = [c for c in clips if c.id not in deleted_ids]
                await self._guard_full_drive(
                    label, blink, sync, acct, remaining, archive_dir
                )
                self._prune_archive(label, acct)
            except Exception:
                self._cycle_errors += 1
                _LOGGER.exception(
                    "[%s] Error during watch cycle — will retry next interval.",
                    label,
                )
        _LOGGER.info("=== Watch cycle complete ===")

    async def _guard_full_drive(
        self,
        label: str,
        blink: Blink,
        sync: BlinkSyncModule,
        acct: AccountConfig,
        clips: Sequence[LocalStorageMediaItem],
        archive_dir: str | None,
    ) -> None:
        """Warn (or optionally purge) when the drive is full but retention can't help.

        This is the failure mode where the module reports 97% used while the
        manifest lists no addressable clips, so per-clip deletes can never
        free the space. A purge is only sent when ``watch.purge_when_full``
        is explicitly enabled, because it ignores the retention policy and
        removes every clip, including recent ones.
        """
        status = await fetch_storage_status(sync)
        if status is None or not status.is_nearly_full:
            self._full_alerted.discard(label)
            return

        retention = self.cfg.effective_retention(acct)
        remaining_policy_work = select_clips_for_deletion(
            clips,
            retention_days=retention.retention_days,
            max_usage_gb=retention.max_usage_gb,
        )
        if remaining_policy_work:
            # Retention still has clips to remove; give it a chance first.
            return

        detail = (
            f"{status.used_percent}% used"
            if status.used_percent is not None
            else "flagged full"
        )

        if self.cfg.watch.purge_when_full:
            _LOGGER.warning(
                "[%s] Drive %s with no clips left to delete — purging all "
                "local storage (watch.purge_when_full is enabled).",
                label,
                detail,
            )
            purge = await purge_all_clips(
                blink, sync, force=True, archive_dir=archive_dir
            )
            if purge.verified:
                self._full_alerted.discard(label)
                _LOGGER.info("[%s] Full-drive purge verified.", label)
            else:
                self._cycle_errors += 1
                _LOGGER.error(
                    "[%s] Full-drive purge could not be verified: %s",
                    label,
                    purge.note,
                )
            return

        if label in self._full_alerted:
            _LOGGER.debug("[%s] Drive is still %s; alert already logged.", label, detail)
            return
        self._full_alerted.add(label)
        _LOGGER.error(
            "[%s] Drive %s but retention has nothing left to delete — clips are "
            "probably missing from the manifest. Run "
            "`blink-sync-sentry clean --purge-all --force`, or set "
            "`watch.purge_when_full: true` to purge automatically.",
            label,
            detail,
        )

    def _prune_archive(self, label: str, acct: AccountConfig) -> None:
        """Apply archive retention, if configured, to this account's archive dir."""
        days = self.cfg.effective_archive_retention_days(acct)
        archive_dir = self.cfg.effective_archive_dir(acct)
        if not days or not archive_dir:
            return
        result = prune_archive(Path(archive_dir), days, force=True)
        if result.removed:
            _LOGGER.info(
                "[%s] Pruned %d archived file(s) older than %d days.",
                label,
                len(result.removed),
                days,
            )

    def _verify_previous_deletions(
        self, label: str, clips: Sequence[LocalStorageMediaItem]
    ) -> list[int]:
        """Check last cycle's deletions against this cycle's manifest.

        The delete endpoint answers 200 even when nothing was removed
        (blinkpy #970), so the next manifest read is the first real proof.
        Stuck IDs are reported and left eligible for another attempt,
        because a USB-busy failure can succeed on a later cycle.
        """
        deleted_ids = self._pending.pop(label, [])
        if not deleted_ids:
            return []

        present = sorted(set(deleted_ids) & {clip.id for clip in clips})
        if present:
            _LOGGER.error(
                "[%s] %d clip(s) reported deleted in the previous cycle are still "
                "in the manifest: %s. The deletions did not take effect.",
                label,
                len(present),
                ", ".join(str(i) for i in present),
            )
        else:
            _LOGGER.info(
                "[%s] Verified %d clip(s) from the previous cycle were deleted.",
                label,
                len(deleted_ids),
            )
        return present

    def _request_stop(self) -> None:
        _LOGGER.info("Stop signal received.")
        self._stop_event.set()
