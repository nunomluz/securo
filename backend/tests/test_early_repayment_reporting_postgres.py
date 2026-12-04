"""The early-repayment P/L rule against real PostgreSQL: numeric arithmetic and
the correlated subquery only behave like production there."""
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.database import get_async_session
from app.main import app
from tests.test_early_repayment_reporting import (  # noqa: F401 -- rerun on PostgreSQL
    test_a_code_report_input_gives_only_the_fee_as_the_viewers_share,
    test_a_code_report_input_shares_only_the_fee_of_a_split_early_repayment,
    test_a_group_split_early_repayment_shares_only_the_fee,
    test_a_pending_early_repayment_forecasts_only_the_fee,
    test_a_plugin_query_report_counts_only_the_fee,
    test_a_regular_breakdown_still_counts_in_full,
    test_an_amount_synced_below_the_principal_counts_nothing_not_less_than_nothing,
    test_budget_actual_counts_only_the_fee,
    test_dashboard_counts_only_the_fee,
    test_deleting_the_payment_leaves_nothing,
    test_spending_by_category_counts_only_the_fee,
    test_the_income_and_expense_reports_count_only_the_fee,
    test_the_transaction_calendar_day_counts_only_the_fee,
    test_the_transaction_list_footer_keeps_the_principal_out_of_expenses,
)


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
