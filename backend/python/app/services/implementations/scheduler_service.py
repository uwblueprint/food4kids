import asyncio
import logging
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import (  # type: ignore[import-untyped]
    BackgroundScheduler,
)
from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]

from app.config import settings


class SchedulerService:
    """Centralized service for managing scheduled tasks (cron jobs)"""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.scheduler: BackgroundScheduler | None = None
        self._is_running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        # Get timezone from settings
        self.timezone = ZoneInfo(settings.scheduler_timezone)

    def start(self) -> None:
        """Start the scheduler"""
        if self._is_running:
            self.logger.warning("Scheduler is already running")
            return

        # jobs run on main loop to use pooled db connections
        self._loop = asyncio.get_running_loop()

        # Pass timezone to scheduler (applies to all jobs)
        self.scheduler = BackgroundScheduler(timezone=self.timezone)
        self.scheduler.start()
        self._is_running = True
        self.logger.info(f"Scheduler started with timezone: {self.timezone}")

    def stop(self) -> None:
        """Stop the scheduler"""
        if not self._is_running or self.scheduler is None:
            return

        self.scheduler.shutdown(wait=False)
        self._is_running = False
        self.logger.info("Scheduler stopped")

    def add_cron_job(
        self,
        func: Callable,
        job_id: str,
        hour: int | str = "*",
        minute: int | str = "*",
        day_of_week: int | str = "*",
        day: int | str = "*",
        month: int | str = "*",
    ) -> None:
        """Add a cron job to the scheduler

        Args:
            func: The function to execute (can be sync or async)
            job_id: Unique identifier for the job
            hour: Hour (0-23) or '*' for every hour (in configured timezone)
            minute: Minute (0-59) or '*' for every minute
            day_of_week: Day of week (0-6, 0=Monday) or '*' for every day
            day: Day of month (1-31) or '*' for every day
            month: Month (1-12) or '*' for every month
        """
        if not self._is_running or self.scheduler is None:
            raise RuntimeError("Scheduler must be started before adding jobs")

        # Wrap async functions to run in event loop
        if asyncio.iscoroutinefunction(func):

            def async_wrapper() -> None:
                # Use main loop for cron jobs
                assert self._loop is not None
                future = asyncio.run_coroutine_threadsafe(func(), self._loop)
                future.result()

            wrapped_func = async_wrapper
        else:
            wrapped_func = func

        # Explicitly pass timezone to CronTrigger to ensure the trigger uses the intended timezone,
        # even though the scheduler also has a timezone setting.
        trigger = CronTrigger(
            hour=hour,
            minute=minute,
            day_of_week=day_of_week,
            day=day,
            month=month,
            timezone=self.timezone,
        )

        self.scheduler.add_job(
            wrapped_func,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )
        self.logger.info(
            f"Registered job '{job_id}' - schedule: {month}/{day} {hour}:{minute} (day_of_week={day_of_week}) in {self.timezone}"
        )

    def remove_job(self, job_id: str) -> None:
        """Remove a job from the scheduler"""
        if self.scheduler is None:
            return
        try:
            self.scheduler.remove_job(job_id)
            self.logger.info(f"Removed cron job '{job_id}'")
        except Exception as e:
            self.logger.warning(f"Failed to remove job '{job_id}': {e}")

    def list_jobs(self) -> list[dict[str, Any]]:
        """List all scheduled jobs"""
        if self.scheduler is None:
            return []
        return [
            {
                "id": job.id,
                "next_run": str(job.next_run_time),
                "trigger": str(job.trigger),
            }
            for job in self.scheduler.get_jobs()
        ]
