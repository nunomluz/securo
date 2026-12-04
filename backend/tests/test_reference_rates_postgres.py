"""Two Euribor syncs that overlap both finish: the values are upserted."""

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select

from app.models.reference_rate import ReferenceRate
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services import reference_rate_service

_RATES = {date(2025, 1, 1): Decimal("2.6"), date(2025, 2, 1): Decimal("2.5")}


class _Provider(EcbEuriborProvider):
    async def fetch_monthly(self, index_code: str, start: date) -> dict[date, Decimal]:
        return dict(_RATES)


async def test_a_sync_overlapping_another_still_writes(postgres_sessions, monkeypatch):
    monkeypatch.setattr(
        reference_rate_service,
        "get_settings",
        lambda: type("S", (), {"euribor_sync_enabled": True})(),
    )
    async with postgres_sessions() as first, postgres_sessions() as second:
        # The first run has written the values but not committed them yet.
        now = datetime.now(timezone.utc)
        assert await reference_rate_service._store(first, "EURIBOR_6M", _RATES, now) == 2

        # The second reads none stored and writes the same rows, waiting on the first.
        run = asyncio.create_task(
            reference_rate_service.sync_euribor(
                second, _Provider(), needed={"EURIBOR_6M": date(2025, 1, 1)}
            )
        )
        await asyncio.sleep(0.5)
        assert not run.done()
        await first.commit()

        assert await run == 2
    async with postgres_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ReferenceRate)) == 2
