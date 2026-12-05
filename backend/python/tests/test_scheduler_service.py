"""SchedulerService runs async jobs on the app's event loop.

Pooled asyncpg connections belong to the loop that opened them. Jobs used to
run in a fresh loop on APScheduler's thread, so their first query on the shared
pool failed with "attached to a different loop".
"""

import asyncio
import logging
from datetime import datetime

import pytest

from app.services.implementations.scheduler_service import SchedulerService


async def _fire_now(scheduler: SchedulerService, job_id: str) -> None:
    assert scheduler.scheduler is not None
    scheduler.scheduler.modify_job(
        job_id, next_run_time=datetime.now(scheduler.timezone)
    )


@pytest.mark.asyncio
async def test_async_job_runs_on_the_app_loop() -> None:
    app_loop = asyncio.get_running_loop()
    ran_on: asyncio.Future[asyncio.AbstractEventLoop] = app_loop.create_future()

    async def job() -> None:
        ran_on.set_result(asyncio.get_running_loop())

    scheduler = SchedulerService(logging.getLogger("test"))
    scheduler.start()
    try:
        scheduler.add_cron_job(job, job_id="loop_check")
        await _fire_now(scheduler, "loop_check")
        # Await rather than block, so the app loop is free to run the job.
        assert await asyncio.wait_for(ran_on, timeout=5) is app_loop
    finally:
        scheduler.stop()


@pytest.mark.asyncio
async def test_async_job_can_use_a_connection_the_app_loop_opened(
    test_db_engine: object,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncEngine

    assert isinstance(test_db_engine, AsyncEngine)

    # Open a connection on the app loop and return it to the pool, like a request.
    async with test_db_engine.connect() as conn:
        await conn.execute(text("select 1"))

    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def job() -> None:
        try:
            async with test_db_engine.connect() as conn:
                await conn.execute(text("select 1"))
            done.set_result(None)
        except Exception as e:
            done.set_exception(e)

    scheduler = SchedulerService(logging.getLogger("test"))
    scheduler.start()
    try:
        scheduler.add_cron_job(job, job_id="pool_check")
        await _fire_now(scheduler, "pool_check")
        await asyncio.wait_for(done, timeout=5)
    finally:
        scheduler.stop()
