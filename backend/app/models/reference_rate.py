import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ReferenceRate(Base):
    """A published index value (for example Euribor) for one month, shared by every workspace."""

    __tablename__ = "reference_rates"
    __table_args__ = (UniqueConstraint("index_code", "period", name="uq_reference_rate_period"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    index_code: Mapped[str] = mapped_column(String(20))
    period: Mapped[date] = mapped_column(Date)  # first day of the month
    value: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    source: Mapped[str] = mapped_column(String(20))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
