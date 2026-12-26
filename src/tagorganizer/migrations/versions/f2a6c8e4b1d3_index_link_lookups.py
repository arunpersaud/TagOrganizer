"""Index the link columns that are looked up on their own

ItemTagLink's primary key is (item_id, tag_id), which serves lookups by
item but not by tag - and filtering by a tag is exactly a lookup by tag, so
every tag filter scanned the whole link table. The same holds for finding an
item's derived copies (ItemParentLink by parent) and a tag's children.

Revision ID: f2a6c8e4b1d3
Revises: d4f7b2e8a913
Create Date: 2026-12-26 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "f2a6c8e4b1d3"
down_revision: Union[str, None] = "d4f7b2e8a913"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("itemtaglink", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_itemtaglink_tag_id"), ["tag_id"])
    with op.batch_alter_table("itemparentlink", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_itemparentlink_parent_id"), ["parent_id"])
    with op.batch_alter_table("tag", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_tag_parent_id"), ["parent_id"])


def downgrade() -> None:
    with op.batch_alter_table("tag", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_tag_parent_id"))
    with op.batch_alter_table("itemparentlink", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_itemparentlink_parent_id"))
    with op.batch_alter_table("itemtaglink", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_itemtaglink_tag_id"))
