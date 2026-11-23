from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import current_active_user
from app.core.database import get_async_session
from app.models.reference_rate import ReferenceRate
from app.models.user import User
from app.schemas.loan_terms import IndexCode

router = APIRouter(prefix="/api/reference-rates", tags=["reference-rates"])


class ReferenceRateRead(BaseModel):
    period: str
    value: float


@router.get("", response_model=list[ReferenceRateRead])
async def list_reference_rates(
    index_code: IndexCode = Query(...),
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_async_session),
):
    rows = await session.execute(
        select(ReferenceRate.period, ReferenceRate.value)
        .where(ReferenceRate.index_code == index_code)
        .order_by(ReferenceRate.period)
    )
    return [{"period": period.isoformat(), "value": float(value)} for period, value in rows.all()]
