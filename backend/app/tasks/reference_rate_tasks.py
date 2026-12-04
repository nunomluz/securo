import asyncio
import logging
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.app_clock import use_timezone
from app.core.config import get_settings
from app.core.row_security import workspace_makers
from app.worker import celery_app

logger = logging.getLogger(__name__)


def _make_session_maker():
    """Create a fresh engine+session for the Celery worker event loop."""
    engine = create_async_engine(get_settings().database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _sync() -> int:
    from app.services.reference_rate_service import merge_needed, needed_indices, sync_euribor

    engine, session_maker = _make_session_maker()
    try:
        # Which indices loans use is workspace data: read it one workspace at a
        # time. The values themselves are shared, written once for all.
        needed: dict[str, date] = {}
        for maker in await workspace_makers(session_maker):
            async with maker() as session:
                merge_needed(needed, await needed_indices(session))
        async with session_maker() as session, use_timezone(session, fresh=True):
            return await sync_euribor(session, needed=needed)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.reference_rate_tasks.sync_euribor_rates")
def sync_euribor_rates() -> dict:
    """Celery task: fetch the Euribor values loans need. No-op with the switch off."""
    if not get_settings().euribor_sync_enabled:
        return {"skipped": True, "reason": "EURIBOR_SYNC_ENABLED is off"}
    count = asyncio.run(_sync())
    return {"synced": count}
