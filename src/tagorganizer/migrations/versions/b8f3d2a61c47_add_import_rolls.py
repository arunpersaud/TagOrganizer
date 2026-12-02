"""Add import rolls

Revision ID: b8f3d2a61c47
Revises: e7a2b4c9d1f0
Create Date: 2026-12-01 12:00:00.000000

"""

import logging
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = "b8f3d2a61c47"
down_revision: Union[str, None] = "e7a2b4c9d1f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

# Copied rather than imported: a migration must keep doing what it did when it
# was written, whatever the app's pattern says later.
ROLL_NAME = re.compile(r"^\s*(\d{4}-\d{2}-\d{2}):(\d+)\s*$")


def upgrade() -> None:
    op.create_table(
        "roll",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("time", sa.DateTime(), nullable=False),
        sa.Column("source", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_roll")),
    )
    with op.batch_alter_table("roll", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_roll_time"), ["time"], unique=False)

    # Nullable and left empty: when the photos already in the library were
    # imported is not recorded anywhere, so no roll is invented for them.
    with op.batch_alter_table("item", schema=None) as batch_op:
        batch_op.add_column(sa.Column("roll_id", sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f("ix_item_roll_id"), ["roll_id"], unique=False)
        batch_op.create_foreign_key(
            batch_op.f("fk_item_roll_id_roll"), "roll", ["roll_id"], ["id"]
        )

    # A chip named like a roll filters on that roll, so a tag with such a
    # name could never be selected again. Unlikely, but cheap to rule out.
    connection = op.get_bind()
    tags = connection.execute(sa.text("SELECT id, name FROM tag")).all()
    taken = {name.casefold() for _, name in tags}
    for tag_id, name in tags:
        if not ROLL_NAME.match(name):
            continue
        new_name = f"{name} (tag)"
        number = 2
        while new_name.casefold() in taken:
            new_name = f"{name} (tag {number})"
            number += 1
        taken.add(new_name.casefold())
        connection.execute(
            sa.text("UPDATE tag SET name = :name WHERE id = :id"),
            {"name": new_name, "id": tag_id},
        )
        logger.warning(
            "Renamed tag %r to %r: import rolls are named that way", name, new_name
        )


def downgrade() -> None:
    with op.batch_alter_table("item", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_item_roll_id_roll"), type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_item_roll_id"))
        batch_op.drop_column("roll_id")
    with op.batch_alter_table("roll", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_roll_time"))
    op.drop_table("roll")
