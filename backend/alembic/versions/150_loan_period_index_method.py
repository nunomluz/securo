"""say how each Euribor contract period takes its rate

Revision ID: 150
Revises: 149

`loan_contract_periods.index_method` is `monthly_average` (the ECB's average of
the reset's lookback month) or `fixing` (the rate fixed on the reset day). It is
null for fixed and CUSTOM periods. Existing Euribor periods become
`monthly_average`, which is how they were always computed.
"""

import sqlalchemy as sa
from alembic import op

revision = "150"
down_revision = "149"
branch_labels = None
depends_on = None

CHECK = "ck_loan_contract_period_index_method"


def upgrade() -> None:
    op.add_column("loan_contract_periods", sa.Column("index_method", sa.String(20), nullable=True))
    op.execute(
        "UPDATE loan_contract_periods SET index_method = 'monthly_average' "
        "WHERE rate_type = 'indexed' AND index_code LIKE 'EURIBOR%'"
    )
    op.create_check_constraint(
        CHECK,
        "loan_contract_periods",
        "index_method IS NULL OR index_method IN ('monthly_average','fixing')",
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "loan_contract_periods", type_="check")
    op.drop_column("loan_contract_periods", "index_method")
