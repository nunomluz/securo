"""tables for loan contract periods, rate overrides and reference rates

Revision ID: 149
Revises: 148

A variable-rate loan needs three things the account row cannot hold:

- `loan_contract_periods`: the stretches of the contract, each either a fixed
  rate or an index plus spread that resets every few months.
- `loan_rate_overrides`: a rate the bank actually charged from a date, which
  replaces the computed one.
- `reference_rates`: published index values (Euribor) per month. Like
  `fx_rates` it is public data shared by every workspace, so it has no
  `workspace_id`.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "149"
down_revision = "148"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "loan_contract_periods",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("loan_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("rate_type", sa.String(length=10), nullable=False),
        sa.Column("fixed_rate", sa.Numeric(9, 6), nullable=True),
        sa.Column("rate_period", sa.String(length=20), nullable=True),
        sa.Column("index_code", sa.String(length=20), nullable=True),
        sa.Column("spread", sa.Numeric(9, 6), nullable=True),
        sa.Column("reset_months", sa.SmallInteger(), nullable=True),
        sa.Column("lookback_months", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("floor_at_zero", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("reset_anchor_date", sa.Date(), nullable=True),
        sa.Column("term_end_date", sa.Date(), nullable=True),
        sa.Column("amortization", sa.String(length=10), nullable=True),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["loan_account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("loan_account_id", "start_date", name="uq_loan_contract_period_start"),
    )
    op.create_index(
        "ix_loan_contract_periods_workspace_id", "loan_contract_periods", ["workspace_id"]
    )
    op.create_index(
        "ix_loan_contract_periods_loan_account_id", "loan_contract_periods", ["loan_account_id"]
    )

    op.create_table(
        "loan_rate_overrides",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("loan_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("rate", sa.Numeric(9, 6), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["loan_account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("loan_account_id", "effective_date", name="uq_loan_rate_override_date"),
    )
    op.create_index("ix_loan_rate_overrides_workspace_id", "loan_rate_overrides", ["workspace_id"])
    op.create_index(
        "ix_loan_rate_overrides_loan_account_id", "loan_rate_overrides", ["loan_account_id"]
    )

    op.create_table(
        "reference_rates",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("index_code", sa.String(length=20), nullable=False),
        sa.Column("period", sa.Date(), nullable=False),
        sa.Column("value", sa.Numeric(9, 6), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("index_code", "period", name="uq_reference_rate_period"),
    )


def downgrade() -> None:
    op.drop_table("reference_rates")
    op.drop_index("ix_loan_rate_overrides_loan_account_id", table_name="loan_rate_overrides")
    op.drop_index("ix_loan_rate_overrides_workspace_id", table_name="loan_rate_overrides")
    op.drop_table("loan_rate_overrides")
    op.drop_index("ix_loan_contract_periods_loan_account_id", table_name="loan_contract_periods")
    op.drop_index("ix_loan_contract_periods_workspace_id", table_name="loan_contract_periods")
    op.drop_table("loan_contract_periods")
