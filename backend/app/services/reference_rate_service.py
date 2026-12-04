import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.row_security import in_session_workspace
from app.models.account import Account
from app.models.loan_contract_period import LoanContractPeriod
from app.models.reference_rate import ReferenceRate
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services import loan_terms_service
from app.services.loan_schedule import INDEX_TENOR_MONTHS, add_months

logger = logging.getLogger(__name__)

_SOURCE = "ecb"
_SCALE = Decimal("0.000001")  # reference_rates.value is Numeric(9, 6)


def merge_needed(into: dict[str, date], more: dict[str, date]) -> dict[str, date]:
    """Keep the earliest month per index across two ``needed_indices`` results."""
    for code, month in more.items():
        into[code] = min(month, into.get(code, month))
    return into


async def needed_indices(session: AsyncSession) -> dict[str, date]:
    """Euribor code -> earliest month a loan's indexed period reads.

    The loans of the workspace the session works for, or of every workspace
    for a session bound to none. A period from the first payment covers the
    loan from its start, a month earlier, and reads the month before that.
    """
    rows = await session.execute(
        select(LoanContractPeriod, Account.loan_first_payment_date)
        .join(Account, Account.id == LoanContractPeriod.loan_account_id)
        .where(
            LoanContractPeriod.rate_type == "indexed",
            LoanContractPeriod.index_code.in_(list(INDEX_TENOR_MONTHS)),
            in_session_workspace(session, LoanContractPeriod.workspace_id),
        )
    )
    needed: dict[str, date] = {}
    for period, first_payment in rows.all():
        if first_payment is None:
            continue  # no schedule reads it until the loan has a first payment
        merge_needed(needed, loan_terms_service.index_months_read(period, first_payment))
    return needed


async def sync_euribor(
    session: AsyncSession,
    provider: EcbEuriborProvider | None = None,
    needed: dict[str, date] | None = None,
) -> int:
    """Upsert the published monthly values the loans need; returns rows written.

    ``needed`` is what ``needed_indices`` found, for a caller that collected it
    workspace by workspace; by default it is read through ``session``.
    """
    if not get_settings().euribor_sync_enabled:
        return 0
    if needed is None:
        needed = await needed_indices(session)
    if not needed:
        return 0
    provider = provider or EcbEuriborProvider()
    # A month's average is published after the month ends. Ask from a month the
    # ECB has, so a loan whose resets are all ahead still gets a value to carry.
    published = add_months(app_today().replace(day=1), -2)
    now = datetime.now(timezone.utc)
    written = 0
    for code, start in sorted(needed.items()):
        try:
            rates = await provider.fetch_monthly(code, min(start, published))
        except ValueError:
            # One tenor failing leaves the others to sync; the next run retries it.
            logger.warning("Euribor sync could not fetch %s", code)
            continue
        written += await _store(session, code, rates, now)
    await session.commit()
    logger.info("Euribor sync wrote %d rates", written)
    return written


async def _store(session: AsyncSession, code: str, rates: dict[date, Decimal], now: datetime) -> int:
    """Write the values that are new or revised. An upsert, as two syncs may overlap."""
    stored = {
        period: (value, source)
        for period, value, source in await session.execute(
            select(ReferenceRate.period, ReferenceRate.value, ReferenceRate.source).where(
                ReferenceRate.index_code == code
            )
        )
    }
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    written = 0
    for period, value in sorted(rates.items()):
        value = value.quantize(_SCALE)
        if stored.get(period) == (value, _SOURCE):
            continue
        stmt = insert(ReferenceRate).values(
            index_code=code, period=period, value=value, source=_SOURCE, fetched_at=now
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["index_code", "period"],
                set_={"value": value, "source": _SOURCE, "fetched_at": now},
            )
        )
        written += 1
    return written
