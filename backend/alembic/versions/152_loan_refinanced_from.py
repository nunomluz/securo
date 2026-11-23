"""remember which loan a refinanced loan paid off

Revision ID: 152
Revises: 151

`accounts.refinanced_from_account_id` points at the loan a refinance with
another lender settled. It is nullable and set to NULL when that loan is
deleted, so no existing row changes.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "152"
down_revision = "151"
branch_labels = None
depends_on = None

FK = "fk_accounts_refinanced_from_account_id"
INDEX = "ix_accounts_refinanced_from_account_id"


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("refinanced_from_account_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        FK, "accounts", "accounts", ["refinanced_from_account_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(INDEX, "accounts", ["refinanced_from_account_id"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="accounts")
    op.drop_constraint(FK, "accounts", type_="foreignkey")
    op.drop_column("accounts", "refinanced_from_account_id")
