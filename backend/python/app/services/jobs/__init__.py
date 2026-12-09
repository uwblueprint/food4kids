"""Scheduled jobs.

Cloud Scheduler triggers each job over HTTP (``app/routers/scheduled_job_routes.py``)
so every run is a real request: Cloud Run starts an instance for it and keeps CPU
allocated until it answers, neither of which an in-process scheduler can count on
when the service scales to zero between requests.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING

from sqlmodel import select

from app.models.system_settings import EmailReminder, SystemSettings
from app.utilities.datetime_utils import app_timezone

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_EMAIL_REMINDERS = [EmailReminder(days_before=1, time=time(9, 0))]

# How often Cloud Scheduler calls the reminder endpoint. The very first run has
# no watermark yet, so it looks back this far instead of sending every reminder
# time already passed today.
REMINDER_CHECK_INTERVAL = timedelta(minutes=30)


def due_reminder_days(
    reminders: Iterable[EmailReminder], since: datetime, now: datetime
) -> list[int]:
    """Lead days of the reminders whose time today falls in ``[since, now)``.

    Only today's times count: after an outage spanning midnight, yesterday's
    missed reminders are dropped rather than sent a day late.
    """
    zone = app_timezone()
    today = now.astimezone(zone).date()
    start = max(since, datetime.combine(today, time(0), tzinfo=zone))
    return sorted(
        {
            reminder.days_before
            for reminder in reminders
            if start <= datetime.combine(today, reminder.time, tzinfo=zone) < now
        }
    )


async def claim_due_route_reminders(session: AsyncSession, now: datetime) -> list[int]:
    """Move the reminder watermark up to ``now`` and return the lead days now due.

    The settings row stays locked until the commit, so overlapping calls can't
    claim the same window. The claim commits before any email goes out: a run
    that fails mid-send drops the rest of its window instead of re-emailing,
    on Cloud Scheduler's retry, the drivers it already reached.
    """
    result = await session.execute(select(SystemSettings).limit(1).with_for_update())
    system_settings = result.scalars().first()
    if system_settings is None:
        return []

    since = system_settings.reminders_sent_through or now - REMINDER_CHECK_INTERVAL
    due = due_reminder_days(
        system_settings.email_reminders or DEFAULT_EMAIL_REMINDERS, since, now
    )
    system_settings.reminders_sent_through = now
    await session.commit()
    return due
