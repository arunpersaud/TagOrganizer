"""Add media kind (photo or video) to items

Revision ID: c5e1a9d47b20
Revises: b8f3d2a61c47
Create Date: 2026-12-01 14:00:00.000000

"""

import logging
from pathlib import PurePath
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = "c5e1a9d47b20"
down_revision: Union[str, None] = "b8f3d2a61c47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

# Copied rather than imported: a migration must keep doing what it did when it
# was written, whatever the app's lists say later.
PHOTO_SUFFIX = {
    ".jpg",
    ".jpeg",
    ".bmp",
    ".gif",
    ".png",
    ".pbm",
    ".pgm",
    ".tiff",
    ".tif",
    ".webp",
    ".heic",
    ".heif",
}
VIDEO_SUFFIX = {
    ".avi",
    ".mp4",
    ".mkv",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".3gp",
    ".m4v",
}


def _kind(uri: str) -> str | None:
    # PurePath, not Path: a library moved between systems can hold Windows
    # paths, and only the suffix is wanted.
    suffix = PurePath(uri.replace("\\", "/")).suffix.lower()
    if suffix in PHOTO_SUFFIX:
        return "photo"
    if suffix in VIDEO_SUFFIX:
        return "video"
    return None


def upgrade() -> None:
    with op.batch_alter_table("item", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("media", sqlmodel.sql.sqltypes.AutoString(), nullable=True)
        )
        batch_op.create_index(batch_op.f("ix_item_media"), ["media"], unique=False)

    # Every existing item is classified now, from its suffix, the same way
    # new ones are when added.
    connection = op.get_bind()
    rows = connection.execute(sa.text("SELECT id, uri FROM item")).all()
    updates = [
        {"id": item_id, "media": kind}
        for item_id, uri in rows
        if (kind := _kind(uri)) is not None
    ]
    if updates:
        connection.execute(
            sa.text("UPDATE item SET media = :media WHERE id = :id"), updates
        )

    # "Videos" is now a built-in filter; a tag of that name could no longer
    # be selected.
    tags = connection.execute(sa.text("SELECT id, name FROM tag")).all()
    taken = {name.casefold() for _, name in tags}
    for tag_id, name in tags:
        if name.strip().casefold() != "videos":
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
            "Renamed tag %r to %r: a built-in filter has its name", name, new_name
        )


def downgrade() -> None:
    with op.batch_alter_table("item", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_item_media"))
        batch_op.drop_column("media")
