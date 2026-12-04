"""A loan's contract periods and rate overrides (see services/loan_terms_service.py)."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.account import LoanAmortization, LoanKind, LoanRatePeriod

RateType = Literal["fixed", "indexed"]
# Kept equal to loan_schedule.INDEX_CODES (checked by a test).
IndexCode = Literal["EURIBOR_1M", "EURIBOR_3M", "EURIBOR_6M", "EURIBOR_12M", "CUSTOM"]
# Kept equal to loan_schedule.INDEX_METHODS (checked by a test).
IndexMethod = Literal["monthly_average", "fixing"]


class LoanContractPeriodInput(BaseModel):
    """Terms for the interest periods that start on or after ``start_date``.

    An instalment pays interest for the month before its due date, so a period
    starting on a due date applies from the next instalment. A period starting
    on the first payment date covers the loan from its start, a month earlier.

    A fixed period sets ``fixed_rate`` and ``rate_period``; an indexed one sets
    ``index_code`` and ``spread`` and quotes a nominal yearly rate. How the
    fields go together is checked with the whole set, in the service.
    """

    start_date: date
    rate_type: RateType
    fixed_rate: Optional[Decimal] = Field(default=None, ge=0, le=100)
    rate_period: Optional[LoanRatePeriod] = None
    index_code: Optional[IndexCode] = None
    spread: Optional[Decimal] = Field(default=None, ge=-100, le=100)
    # Defaults to the index's tenor; CUSTOM requires it.
    reset_months: Optional[int] = Field(default=None, ge=1, le=120)
    # Which month's average a reset uses, counted back from the reset month.
    lookback_months: int = Field(default=1, ge=0, le=12)
    floor_at_zero: bool = True
    # Resets count from here (defaults to start_date), to keep a bank's calendar.
    reset_anchor_date: Optional[date] = None
    # A new maturity or amortization method from this period on.
    term_end_date: Optional[date] = None
    amortization: Optional[LoanAmortization] = None
    # Euribor periods only: the ECB average of the month lookback_months before
    # the reset (the default), or the rate fixed on the reset day, estimated from
    # the reset month's average until the bank's is entered.
    index_method: Optional[IndexMethod] = None


class LoanContractPeriodRead(BaseModel):
    start_date: date
    rate_type: str
    fixed_rate: Optional[float] = None
    rate_period: Optional[str] = None
    index_code: Optional[str] = None
    spread: Optional[float] = None
    reset_months: Optional[int] = None
    lookback_months: int = 1
    floor_at_zero: bool = True
    reset_anchor_date: Optional[date] = None
    term_end_date: Optional[date] = None
    amortization: Optional[str] = None
    index_method: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class LoanContractPeriodsReplace(BaseModel):
    periods: list[LoanContractPeriodInput] = Field(default_factory=list, max_length=120)


class LoanRateOverrideInput(BaseModel):
    """The total rate (percent, nominal yearly) the lender charged from a date.

    It applies to the interest periods that start on or after that date.
    """

    effective_date: date
    rate: Decimal = Field(ge=-100, le=100)


class LoanRateOverrideRead(BaseModel):
    effective_date: date
    rate: float

    model_config = ConfigDict(from_attributes=True)


class LoanRateOverridesReplace(BaseModel):
    overrides: list[LoanRateOverrideInput] = Field(default_factory=list, max_length=600)


class LoanRefinance(BaseModel):
    """Move a loan to another lender: a new loan whose disbursement settles the old one.

    The new loan takes the old one's currency, kind, secured asset and
    amortization (Price when the old loan has none) unless the request sets
    them. The payoff is the old loan's whole debt on ``date``
    (the default); a refinance that leaves part of it owed is not accepted,
    because the old loan is closed.
    """

    # Account.name is 255 characters; a name of spaces alone is no name.
    name: str = Field(min_length=1, max_length=255, pattern=r"\S")
    # The lender's name has no home on a manual account; it goes in the notes
    # of the settling transfer.
    institution_name: Optional[str] = Field(default=None, max_length=255)
    date: date
    payoff_amount: Optional[Decimal] = Field(default=None, gt=0)
    loan_original_amount: Optional[Decimal] = Field(default=None, gt=0)
    loan_interest_rate: Optional[Decimal] = Field(default=None, ge=0, le=100)
    loan_rate_period: Optional[LoanRatePeriod] = None
    loan_term_months: Optional[int] = Field(default=None, ge=1, le=600)
    loan_first_payment_date: Optional[date] = None
    loan_amortization: Optional[LoanAmortization] = None
    loan_kind: Optional[LoanKind] = None
    secured_asset_id: Optional[uuid.UUID] = None
    periods: list[LoanContractPeriodInput] = Field(default_factory=list, max_length=120)
