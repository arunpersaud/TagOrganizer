"""Add the AI activity log

Revision ID: d4f7b2e8a913
Revises: c5e1a9d47b20
Create Date: 2026-12-01 18:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = "d4f7b2e8a913"
down_revision: Union[str, None] = "c5e1a9d47b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "aiaction",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("time", sa.DateTime(), nullable=False),
        sa.Column("tool", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("summary", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("undo", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("undone", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_aiaction")),
    )
    with op.batch_alter_table("aiaction", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_aiaction_time"), ["time"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("aiaction", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_aiaction_time"))
    op.drop_table("aiaction")
