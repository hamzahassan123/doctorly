"""Add patient user memories.

Revision ID: 20261215_0005
Revises: 20261111_0004
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261215_0005"
down_revision: Union[str, None] = "20261111_0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_memories",
        sa.Column("patient_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.String(length=200), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "key IN ('preferred_doctor', 'preferred_time_of_day', 'preferred_language')",
            name=op.f("ck_user_memories_valid_user_memory_key"),
        ),
        sa.ForeignKeyConstraint(
            ["patient_id"],
            ["patient_profiles.user_id"],
            name=op.f("fk_user_memories_patient_id_patient_profiles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("patient_id", "key", name=op.f("pk_user_memories")),
        sa.UniqueConstraint(
            "patient_id",
            "key",
            name=op.f("uq_user_memories_patient_key"),
        ),
    )


def downgrade() -> None:
    op.drop_table("user_memories")
