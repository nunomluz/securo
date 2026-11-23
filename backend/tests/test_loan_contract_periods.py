"""Contract periods, rate overrides and the shared reference-rate table."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.loan_contract_period import LoanContractPeriod
from app.models.loan_rate_override import LoanRateOverride
from app.models.reference_rate import ReferenceRate
from app.models.user import User
from app.models.workspace import Workspace
from app.services.loan_schedule import INDEX_CODES, INDEX_TENOR_MONTHS, RATE_TYPES

pytestmark = pytest.mark.asyncio


async def test_constants():
    assert RATE_TYPES == ("fixed", "indexed")
    assert INDEX_CODES == ("EURIBOR_1M", "EURIBOR_3M", "EURIBOR_6M", "EURIBOR_12M", "CUSTOM")
    assert INDEX_TENOR_MONTHS == {
        "EURIBOR_1M": 1,
        "EURIBOR_3M": 3,
        "EURIBOR_6M": 6,
        "EURIBOR_12M": 12,
    }


async def test_a_period_and_an_override_belong_to_their_loan(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Mortgage",
        type="loan",
        balance=Decimal("100000.00"),
        currency="EUR",
    )
    session.add(loan)
    await session.flush()
    session.add_all(
        [
            LoanContractPeriod(
                workspace_id=test_workspace.id,
                loan_account_id=loan.id,
                start_date=date(2025, 1, 1),
                rate_type="indexed",
                index_code="EURIBOR_6M",
                spread=Decimal("1.250000"),
                reset_months=6,
            ),
            LoanRateOverride(
                workspace_id=test_workspace.id,
                loan_account_id=loan.id,
                effective_date=date(2025, 7, 1),
                rate=Decimal("3.100000"),
            ),
        ]
    )
    await session.commit()

    period = (await session.execute(select(LoanContractPeriod))).scalar_one()
    assert period.lookback_months == 1
    assert period.floor_at_zero is True
    assert period.fixed_rate is None

    # SQLite does not enforce foreign keys; the cascade is declared on the columns.
    for model in (LoanContractPeriod, LoanRateOverride):
        fk = next(iter(model.__table__.c.loan_account_id.foreign_keys))
        assert fk.ondelete == "CASCADE"
        assert fk.column.table.name == "accounts"

    await session.execute(delete(LoanContractPeriod))
    await session.commit()
    assert (await session.execute(select(LoanContractPeriod))).first() is None


async def test_one_period_per_start_date(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Mortgage",
        type="loan",
        balance=Decimal("1.00"),
        currency="EUR",
    )
    session.add(loan)
    await session.flush()
    for _ in range(2):
        session.add(
            LoanContractPeriod(
                workspace_id=test_workspace.id,
                loan_account_id=loan.id,
                start_date=date(2025, 1, 1),
                rate_type="fixed",
                fixed_rate=Decimal("3.000000"),
            )
        )
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()


async def test_reference_rates_are_unique_per_index_and_month(session: AsyncSession):
    now = datetime.now(timezone.utc)
    for _ in range(2):
        session.add(
            ReferenceRate(
                index_code="EURIBOR_3M",
                period=date(2025, 1, 1),
                value=Decimal("2.500000"),
                source="ecb",
                fetched_at=now,
            )
        )
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()
