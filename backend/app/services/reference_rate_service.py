import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.loan_contract_period import LoanContractPeriod
from app.models.reference_rate import ReferenceRate
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services.loan_schedule import INDEX_TENOR_MONTHS, add_months

logger = logging.getLogger(__name__)

_SOURCE = "ecb"
_SCALE = Decimal("0.000001")  # reference_rates.value is Numeric(9, 6)


async def needed_indices(session: AsyncSession) -> dict[str, date]:
    """Euribor code -> earliest month any loan's indexed period reads.

    Reads every workspace's periods but only their index codes and dates, so
    one shared fetch serves them all.
    """
    rows = await session.execute(
        select(
            LoanContractPeriod.index_code,
            LoanContractPeriod.start_date,
            LoanContractPeriod.reset_anchor_date,
            LoanContractPeriod.lookback_months,
        ).where(
            LoanContractPeriod.rate_type == "indexed",
            LoanContractPeriod.index_code.in_(list(INDEX_TENOR_MONTHS)),
        )
    )
    needed: dict[str, date] = {}
    for code, start, anchor, lookback in rows.all():
        first = min(start, anchor) if anchor else start
        month = add_months(first.replace(day=1), -(lookback or 0))
        if code not in needed or month < needed[code]:
            needed[code] = month
    return needed


async def sync_euribor(session: AsyncSession, provider: EcbEuriborProvider | None = None) -> int:
    """Upsert the published monthly values the loans need; returns rows written."""
    if not get_settings().euribor_sync_enabled:
        return 0
    needed = await needed_indices(session)
    if not needed:
        return 0
    provider = provider or EcbEuriborProvider()
    now = datetime.now(timezone.utc)
    written = 0
    for code, start in needed.items():
        rates = await provider.fetch_monthly(code, start)
        existing = {
            r.period: r
            for r in (
                await session.execute(select(ReferenceRate).where(ReferenceRate.index_code == code))
            ).scalars()
        }
        for period, value in rates.items():
            value = value.quantize(_SCALE)
            row = existing.get(period)
            if row is None:
                session.add(
                    ReferenceRate(
                        index_code=code, period=period, value=value, source=_SOURCE, fetched_at=now
                    )
                )
            elif row.value == value and row.source == _SOURCE:
                continue
            else:
                row.value, row.source, row.fetched_at = value, _SOURCE, now
            written += 1
    await session.commit()
    logger.info("Euribor sync wrote %d rates", written)
    return written
