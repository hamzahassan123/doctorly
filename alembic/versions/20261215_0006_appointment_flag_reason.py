"""Add a reason to appointment flags.

Revision ID: 20261215_0006
Revises: 20261215_0005
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261215_0006"
down_revision: Union[str, None] = "20261215_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "appointments",
        sa.Column("flag_reason", sa.String(length=40), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("appointments", "flag_reason")
