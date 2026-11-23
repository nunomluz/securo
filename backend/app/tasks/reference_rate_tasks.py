import asyncio
import logging

from app.core.app_clock import use_timezone
from app.core.config import get_settings
from app.tasks.fx_rate_tasks import _make_session_maker
from app.worker import celery_app

logger = logging.getLogger(__name__)


async def _sync() -> int:
    from app.services.reference_rate_service import sync_euribor

    engine, session_maker = _make_session_maker()
    try:
        async with session_maker() as session, use_timezone(session, fresh=True):
            return await sync_euribor(session)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.reference_rate_tasks.sync_euribor_rates")
def sync_euribor_rates() -> dict:
    """Celery task: fetch the Euribor values loans need. No-op with the switch off."""
    if not get_settings().euribor_sync_enabled:
        return {"skipped": True, "reason": "EURIBOR_SYNC_ENABLED is off"}
    count = asyncio.run(_sync())
    return {"synced": count}
