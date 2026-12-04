"""mark a mortgage payment part as an early repayment, with its fee

Revision ID: 151
Revises: 150

A breakdown row gains a kind (`regular` or `early_repayment`), the prepayment
fee paid on top of the principal, and what an early repayment does to the loan
(`reduce_payment` or `reduce_term`). Existing rows are regular with no fee.

The rule that an early repayment has an effect and a regular part has none is
written as an OR of two ANDs instead of comparing two booleans, which works the
same on SQLite and PostgreSQL.
"""

import sqlalchemy as sa
from alembic import op

revision = "151"
down_revision = "150"
branch_labels = None
depends_on = None

TABLE = "mortgage_payment_allocations"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("kind", sa.String(length=20), server_default="regular", nullable=False),
    )
    op.add_column(
        TABLE,
        sa.Column("fee_amount", sa.Numeric(15, 2), server_default="0", nullable=False),
    )
    op.add_column(TABLE, sa.Column("early_effect", sa.String(length=20), nullable=True))
    op.create_check_constraint("ck_mortgage_payment_fee_nonnegative", TABLE, "fee_amount >= 0")
    op.create_check_constraint(
        "ck_mortgage_payment_kind", TABLE, "kind IN ('regular', 'early_repayment')"
    )
    op.create_check_constraint(
        "ck_mortgage_payment_early_effect_value",
        TABLE,
        "early_effect IS NULL OR early_effect IN ('reduce_payment', 'reduce_term')",
    )
    op.create_check_constraint(
        "ck_mortgage_payment_early_effect",
        TABLE,
        "(kind = 'early_repayment' AND early_effect IS NOT NULL)"
        " OR (kind <> 'early_repayment' AND early_effect IS NULL)",
    )
    # The per-row early-principal probe of the reports reads only these rows.
    op.create_index(
        "ix_mortgage_payment_allocations_early_payment",
        TABLE,
        ["payment_transaction_id"],
        postgresql_where=sa.text("kind = 'early_repayment'"),
    )


def downgrade() -> None:
    op.drop_index("ix_mortgage_payment_allocations_early_payment", table_name=TABLE)
    op.drop_constraint("ck_mortgage_payment_early_effect", TABLE, type_="check")
    op.drop_constraint("ck_mortgage_payment_early_effect_value", TABLE, type_="check")
    op.drop_constraint("ck_mortgage_payment_kind", TABLE, type_="check")
    op.drop_constraint("ck_mortgage_payment_fee_nonnegative", TABLE, type_="check")
    op.drop_column(TABLE, "early_effect")
    op.drop_column(TABLE, "fee_amount")
    op.drop_column(TABLE, "kind")
