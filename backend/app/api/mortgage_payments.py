import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.account import Account
from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.transaction import Transaction
from app.schemas.mortgage_payment import AllocationInput
from app.services import mortgage_service
from app.services.fx_rate_service import _resolve_rate

router = APIRouter(prefix="/api/mortgage-payments", tags=["mortgage payments"])


class AllocationReplace(BaseModel):
    allocations: list[AllocationInput] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_loan_parts(self):
        ids = [row.loan_account_id for row in self.allocations]
        if len(ids) != len(set(ids)):
            raise ValueError("Each loan part can only appear once")
        return self


def _percentage(part: Decimal, total: Decimal) -> float:
    return float(part / total * 100) if total else 0.0


def _allocation_read(row: MortgagePaymentAllocation, loan: Account) -> dict:
    total = row.principal_amount + row.interest_amount + row.fee_amount
    bank_managed = loan.connection_id is not None
    return {
        "loan_account_id": row.loan_account_id,
        "loan_name": loan.display_name or loan.name,
        "principal_amount": float(row.principal_amount),
        "interest_amount": float(row.interest_amount),
        "kind": row.kind,
        "fee_amount": float(row.fee_amount),
        "early_effect": row.early_effect,
        "payment_amount": float(total),
        "principal_percentage": _percentage(row.principal_amount, total),
        "interest_percentage": _percentage(row.interest_amount, total),
        # The bank reports a connected loan's balance itself, so its principal
        # is never posted here; that is not the same as a pre-snapshot payment.
        "bank_managed": bank_managed,
        "historical": (
            not bank_managed and row.principal_amount > 0 and row.loan_transaction_id is None
        ),
    }


def _payment_read(
    payment: Transaction,
    payment_account: Account,
    rows: list[tuple[MortgagePaymentAllocation, Account]],
) -> dict:
    principal_total = sum((row.principal_amount for row, _ in rows), Decimal("0.00"))
    interest_total = sum((row.interest_amount for row, _ in rows), Decimal("0.00"))
    fee_total = sum((row.fee_amount for row, _ in rows), Decimal("0.00"))
    return {
        "payment_transaction_id": payment.id,
        "payment_amount": float(payment.amount),
        "currency": payment.currency,
        "payment_account_name": payment_account.display_name or payment_account.name,
        "allocations": [_allocation_read(row, loan) for row, loan in rows],
        "principal_total": float(principal_total),
        "interest_total": float(interest_total),
        "fee_total": float(fee_total),
        "principal_percentage": _percentage(principal_total, payment.amount),
        "interest_percentage": _percentage(interest_total, payment.amount),
        "fee_percentage": _percentage(fee_total, payment.amount),
    }


async def _get_payment(
    session: AsyncSession,
    payment_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    lock: bool = False,
):
    query = (
        select(Transaction, Account)
        .join(Account, Transaction.account_id == Account.id)
        .where(Transaction.id == payment_id, Transaction.workspace_id == workspace_id)
    )
    if lock:
        # Replacing a breakdown deletes and re-inserts its rows; two saves of
        # the same payment must take turns, or both insert the same loan part.
        # populate_existing ensures any ORM instance already in the identity map
        # reflects the committed state observed once the lock is acquired.
        query = query.with_for_update(of=Transaction).execution_options(
            populate_existing=True
        )
    result = await session.execute(query)
    return result.one_or_none()


@router.get("/{payment_id}")
async def get_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    payment_row = await _get_payment(session, payment_id, ctx.workspace.id)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    result = await session.execute(
        select(MortgagePaymentAllocation, Account)
        .join(Account, MortgagePaymentAllocation.loan_account_id == Account.id)
        .where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == ctx.workspace.id,
        )
        .order_by(Account.name)
    )
    rows = [(allocation, loan) for allocation, loan in result.all()]
    return _payment_read(payment, payment_account, rows)


@router.put("/{payment_id}")
async def replace_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    data: AllocationReplace,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # Read scalar identifiers before any rollback, which expires session-bound ORM objects.
    workspace_id = ctx.workspace.id
    user_id = ctx.user_id
    primary_currency = ctx.user.primary_currency

    payment_row = await _get_payment(session, payment_id, workspace_id, lock=False)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    # Reject invalid requests before pre-warming FX rates so malformed 400s
    # never initiate an on-demand FX sync.
    try:
        await mortgage_service.validate_allocations(
            session,
            workspace_id=workspace_id,
            payment=payment,
            payment_account=payment_account,
            allocations=data.allocations,
        )
    except mortgage_service.MortgageSplitError as e:
        raise HTTPException(400, str(e))
    initial_currency, initial_date = payment.currency, payment.date
    if initial_currency != primary_currency:
        # Pre-warm FX rates outside the FOR UPDATE transaction because
        # sync_rates commits its session even when zero rates are synced.
        await _resolve_rate(session, initial_currency, primary_currency, initial_date)
    # End any open pre-warm read transaction cleanly before acquiring FOR UPDATE.
    if session.in_transaction():
        await session.rollback()

    payment_row = await _get_payment(session, payment_id, workspace_id, lock=True)
    if payment_row is None:
        raise HTTPException(404, "Payment transaction not found")
    payment, payment_account = payment_row
    try:
        allocation_rows = await mortgage_service.replace_allocations(
            session,
            workspace_id=workspace_id,
            user_id=user_id,
            payment=payment,
            payment_account=payment_account,
            allocations=data.allocations,
        )
    except mortgage_service.MortgageSplitError as e:
        raise HTTPException(400, str(e))
    return _payment_read(payment, payment_account, allocation_rows)


@router.delete("/{payment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mortgage_payment_allocations(
    payment_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if await _get_payment(session, payment_id, ctx.workspace.id, lock=True) is None:
        raise HTTPException(404, "Payment transaction not found")
    await mortgage_service.delete_allocations(session, payment_id, ctx.workspace.id)
    await session.commit()
