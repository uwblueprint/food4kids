from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config import settings
from app.utilities.billing_client import BillingError
from app.utilities.datetime_utils import now_local

if TYPE_CHECKING:
    from datetime import datetime

    from app.utilities.billing_client import BillingClient, BudgetInfo, CostInfo

# Both calls are synchronous SDK calls run off the event loop, so they need an
# explicit ceiling. A BigQuery job on the export table is normally 1-3s.
BILLING_TIMEOUT_SECONDS = 30


@dataclass
class BillingSummary:
    """Monthly and yearly spend for the target project, plus its budget."""

    project_id: str
    invoice_month: str
    currency: str
    month_to_date_cost: float
    gross_cost: float
    credits: float
    budget_amount: float | None
    budget_currency: str | None
    budget_display_name: str | None
    budget_scope: str | None
    usd_conversion_rate: float | None
    data_as_of: datetime | None
    year_to_date_cost: float = 0.0
    all_time_cost: float | None = None

    @property
    def monthly_credit_allowance(self) -> float | None:
        credit_usd = settings.google_maps_monthly_credit_usd
        if credit_usd <= 0:
            return None

        currency = self.currency or self.budget_currency
        rate = 1.0 if currency == "USD" else self.usd_conversion_rate
        if rate is None or rate <= 0:
            logging.getLogger(__name__).warning(
                "Monthly billing credit allowance unavailable without a USD conversion rate for %s",
                currency,
            )
            return None

        return credit_usd * rate


class BillingService:
    """Assembles the billing summary from the Cloud Billing budget and cost export."""

    def __init__(self, logger: logging.Logger, billing_client: BillingClient) -> None:
        self.logger = logger
        self.billing_client = billing_client

    async def get_month_to_date_summary(
        self, *, include_history: bool = False
    ) -> BillingSummary:
        """Fetch the project budget and current spend, optionally including all-time spend.

        Both may be served from ``BillingClient``'s short-lived cache; on a miss
        they run concurrently, since neither lookup feeds the other and each
        carries its own timeout.
        """
        now = now_local()

        cost, budget = await asyncio.gather(
            self._fetch_cost(now, include_history=include_history),
            self._fetch_budget_or_none(),
        )

        return BillingSummary(
            project_id=settings.billing_target_project_id,
            invoice_month=now.strftime("%Y-%m"),
            currency=cost.currency,
            month_to_date_cost=cost.net_cost,
            gross_cost=cost.gross_cost,
            credits=cost.credits,
            budget_amount=budget.amount if budget else None,
            budget_currency=budget.currency if budget else None,
            budget_display_name=budget.display_name if budget else None,
            budget_scope=budget.scope if budget else None,
            usd_conversion_rate=cost.usd_conversion_rate,
            data_as_of=cost.last_export_time,
            year_to_date_cost=cost.year_to_date_cost,
            all_time_cost=cost.all_time_cost,
        )

    async def _fetch_cost(self, now: datetime, *, include_history: bool) -> CostInfo:
        if include_history:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        self.billing_client.fetch_month_to_date_cost,
                        now,
                        include_history=True,
                    ),
                    timeout=BILLING_TIMEOUT_SECONDS,
                )
            except (BillingError, TimeoutError):
                self.logger.warning(
                    "Historical billing lookup failed; retrying without history"
                )

        return await asyncio.wait_for(
            asyncio.to_thread(self.billing_client.fetch_month_to_date_cost, now),
            timeout=BILLING_TIMEOUT_SECONDS,
        )

    async def _fetch_budget_or_none(self) -> BudgetInfo | None:
        """Look up the budget, degrading to None rather than failing the request.

        The budget is supplementary — costs are still worth returning when only
        the budget lookup fails (e.g. the service account lacks billing.viewer
        but can read the export).
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self.billing_client.fetch_budget),
                timeout=BILLING_TIMEOUT_SECONDS,
            )
        except (BillingError, TimeoutError):
            self.logger.warning("Budget lookup failed; returning costs without it")
            return None
