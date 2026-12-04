"""Two Euribor syncs that overlap both finish: the values are upserted."""

import asyncio
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from app.models.reference_rate import ReferenceRate
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services import reference_rate_service


class _Provider(EcbEuriborProvider):
    def __init__(self, gate: asyncio.Event | None = None):
        self.gate = gate

    async def fetch_monthly(self, index_code: str, start: date) -> dict[date, Decimal]:
        if self.gate is not None:
            await self.gate.wait()
        return {date(2025, 1, 1): Decimal("2.6"), date(2025, 2, 1): Decimal("2.5")}


async def test_overlapping_syncs_both_write_without_a_conflict(postgres_sessions, monkeypatch):
    monkeypatch.setattr(
        reference_rate_service,
        "get_settings",
        lambda: type("S", (), {"euribor_sync_enabled": True})(),
    )
    needed = {"EURIBOR_6M": date(2025, 1, 1)}
    gate = asyncio.Event()

    async def sync() -> int:
        async with postgres_sessions() as session:
            return await reference_rate_service.sync_euribor(session, _Provider(gate), needed=needed)

    # Both read an empty table before either writes.
    runs = asyncio.gather(sync(), sync())
    await asyncio.sleep(0.2)
    gate.set()
    written = await runs

    assert written == [2, 2]
    async with postgres_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ReferenceRate)) == 2
