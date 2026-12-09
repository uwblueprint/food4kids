"""The Cloud Scheduler endpoints: who may call them, and what one call does."""

from datetime import datetime
from typing import Any

import pytest
from httpx import AsyncClient

from app.config import settings
from app.dependencies import auth
from app.routers import scheduled_job_routes
from app.services.jobs import email_jobs, route_freeze_jobs
from app.utilities.datetime_utils import from_local_wall_clock

AUDIENCE = "https://backend-service.example.run.app"
INVOKER = "cloud-scheduler@food4kids.iam.gserviceaccount.com"
SCHEDULER_TOKEN = {"Authorization": "Bearer scheduler-token"}


@pytest.fixture
def scheduler_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "scheduler_oidc_audience", AUDIENCE)
    monkeypatch.setattr(settings, "scheduler_invoker_email", INVOKER)


def _token_claims(monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]) -> None:
    def verify(_token: str, _request: Any, audience: str) -> dict[str, Any]:
        assert audience == AUDIENCE
        return claims

    monkeypatch.setattr(auth.google_id_token, "verify_oauth2_token", verify)


def _record_calls(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[Any]:
    calls: list[Any] = []

    async def fake(*args: Any) -> None:
        calls.append(args)

    monkeypatch.setattr(module, name, fake)
    return calls


@pytest.mark.asyncio
async def test_refused_until_configured(async_client: AsyncClient) -> None:
    response = await async_client.post(
        "/internal/jobs/driver-history", headers=SCHEDULER_TOKEN
    )
    assert response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.usefixtures("scheduler_configured")
async def test_rejects_a_token_google_did_not_sign(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def verify(*_args: Any) -> dict[str, Any]:
        raise ValueError("Could not verify token signature.")

    monkeypatch.setattr(auth.google_id_token, "verify_oauth2_token", verify)
    calls = _record_calls(
        monkeypatch, route_freeze_jobs, "process_daily_driver_history"
    )

    response = await async_client.post(
        "/internal/jobs/driver-history", headers=SCHEDULER_TOKEN
    )
    assert response.status_code == 401
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("scheduler_configured")
async def test_rejects_any_other_google_account(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _token_claims(monkeypatch, {"email": "someone@example.com", "email_verified": True})
    calls = _record_calls(
        monkeypatch, route_freeze_jobs, "process_daily_driver_history"
    )

    response = await async_client.post(
        "/internal/jobs/driver-history", headers=SCHEDULER_TOKEN
    )
    assert response.status_code == 403
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("scheduler_configured")
async def test_driver_history_runs_for_the_scheduler(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _token_claims(monkeypatch, {"email": INVOKER, "email_verified": True})
    calls = _record_calls(
        monkeypatch, route_freeze_jobs, "process_daily_driver_history"
    )

    response = await async_client.post(
        "/internal/jobs/driver-history", headers=SCHEDULER_TOKEN
    )
    assert response.status_code == 204
    assert calls == [()]


@pytest.mark.asyncio
@pytest.mark.usefixtures("scheduler_configured")
async def test_route_reminders_send_once_per_due_time(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default 9 AM day-before reminder goes out once, however often it's called."""
    _token_claims(monkeypatch, {"email": INVOKER, "email_verified": True})
    sends = _record_calls(monkeypatch, email_jobs, "send_route_reminders")

    async def call_at(hour: int, minute: int, second: int = 0) -> int:
        instant = from_local_wall_clock(datetime(2026, 12, 8, hour, minute, second))
        monkeypatch.setattr(scheduled_job_routes, "now_utc", lambda: instant)
        response = await async_client.post(
            "/internal/jobs/route-reminders", headers=SCHEDULER_TOKEN
        )
        return response.status_code

    assert await call_at(8, 30) == 204
    assert await call_at(9, 0, 3) == 204
    assert await call_at(9, 0, 9) == 204  # a retry of the 9:00 call
    assert await call_at(9, 30) == 204

    assert sends == [([1],)]
