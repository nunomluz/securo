import uuid
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, Field


class AllocationInput(BaseModel):
    loan_account_id: uuid.UUID
    principal_amount: Decimal = Field(ge=0, decimal_places=2)
    interest_amount: Decimal = Field(ge=0, decimal_places=2)
    kind: Literal["regular", "early_repayment"] = "regular"
    fee_amount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    early_effect: Optional[Literal["reduce_payment", "reduce_term"]] = None
