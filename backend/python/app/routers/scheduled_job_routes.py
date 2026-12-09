"""Scheduled jobs, triggered by Cloud Scheduler.

Each handler finishes its job before answering: Cloud Run throttles CPU once
the response is out, so work handed to a background task would stall. Call the
Cloud Run URL directly, not through Firebase Hosting, whose 60-second proxy
timeout would cut a long run short and retry it.
"""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies.auth import require_cloud_scheduler
from app.models import get_session
from app.services.jobs import claim_due_route_reminders
from app.utilities.datetime_utils import now_utc

router = APIRouter(
    prefix="/internal/jobs",
    tags=["scheduled-jobs"],
    include_in_schema=False,
    dependencies=[Depends(require_cloud_scheduler)],
)


@router.post("/route-reminders", status_code=status.HTTP_204_NO_CONTENT)
async def run_route_reminders(session: AsyncSession = Depends(get_session)) -> None:
    """Send the route reminders that came due since the last run.

    Meant to be called every 30 minutes; reminder times are admin-configurable,
    so the schedule can't simply be one Cloud Scheduler job per time.
    """
    # Imported here: the job modules bind the session maker at import time,
    # which only exists once the app has started.
    from app.services.jobs.email_jobs import send_route_reminders

    due_days = await claim_due_route_reminders(session, now_utc())
    if due_days:
        await send_route_reminders(due_days)


@router.post("/driver-history", status_code=status.HTTP_204_NO_CONTENT)
async def run_driver_history() -> None:
    """Freeze every due route. Idempotent, so a retry is harmless."""
    from app.services.jobs.route_freeze_jobs import process_daily_driver_history

    await process_daily_driver_history()
