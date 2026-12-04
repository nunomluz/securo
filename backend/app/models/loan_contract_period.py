import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Numeric, SmallInteger, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class LoanContractPeriod(Base):
    """One stretch of a loan's contract: a fixed rate or an index plus spread."""

    __tablename__ = "loan_contract_periods"
    __table_args__ = (
        UniqueConstraint("loan_account_id", "start_date", name="uq_loan_contract_period_start"),
        CheckConstraint(
            "index_method IS NULL OR index_method IN ('monthly_average','fixing')",
            name="ck_loan_contract_period_index_method",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    loan_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    start_date: Mapped[date] = mapped_column(Date)
    rate_type: Mapped[str] = mapped_column(String(10))
    fixed_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(9, 6), nullable=True)
    rate_period: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    index_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    spread: Mapped[Optional[Decimal]] = mapped_column(Numeric(9, 6), nullable=True)
    reset_months: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    lookback_months: Mapped[int] = mapped_column(SmallInteger, default=1, server_default="1")
    floor_at_zero: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    reset_anchor_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    term_end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    amortization: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # How a Euribor period takes its value: "monthly_average" or "fixing".
    index_method: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
