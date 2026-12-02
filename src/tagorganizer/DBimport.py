"""
Copyright 2024 Arun Persaud.

This file is part of TagOrganizer.

TagOrganizer is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or (at
your option) any later version.

TagOrganizer is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
General Public License for more details.

You should have received a copy of the GNU General Public License
along with TagOrganizer. If not, see <https://www.gnu.org/licenses/>.

"""

import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

from sqlalchemy import create_engine as sa_create_engine, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from . import config, db
from .models import Item, ItemTagLink

logger = logging.getLogger(__name__)


def fspot_uri_to_path(uri: str, windows: bool = os.name == "nt") -> str:
    """Turn an F-Spot ``file://`` URI into the path string the library stores.

    F-Spot percent-encodes every character that is not safe in a URI, not only
    spaces and ampersands, so decode it all. A Windows URI keeps a slash before
    the drive (``file:///C:/x``), which must go; and ``add_directory`` stores
    Windows paths with backslashes, so an imported photo must too, or importing
    the same file both ways would create two items.
    """
    path = unquote(uri.removeprefix("file://"))
    if windows:
        if re.match(r"/[A-Za-z]:", path):
            path = path[1:]
        return str(PureWindowsPath(path))
    return path


def read_fspot_rolls(connection) -> dict[int, datetime]:
    """F-Spot roll id -> when that roll was imported, as naive local time.

    A roll with an unusable time is left out, and its photos then go into the
    roll made for the import as a whole.
    """
    try:
        rows = connection.execute(text("SELECT id, time FROM rolls")).fetchall()
    except OperationalError:
        # Every F-Spot release has the table; a database without it can
        # still be imported, as one roll.
        logger.warning("no rolls table; the photos go into one roll")
        return {}
    rolls = {}
    for roll_id, time in rows:
        if not time or time <= 0:
            continue
        try:
            # Local time, as for the photo dates below.
            rolls[roll_id] = datetime.fromtimestamp(time)
        except (ValueError, OSError):
            logger.warning("F-Spot roll %s has an unusable time %r", roll_id, time)
    return rolls


def import_f_spot(filename: Path):
    if not filename.is_file():
        logger.error(
            "[Error] f-spot database %s cannot be opened... existing", filename
        )
        sys.exit(2)

    logger.info("Importing from %s", filename)
    logger.info("Assuming this is an F-Spot database.")

    DATABASE_URL = f"sqlite:///{filename}"
    # Use raw SQLAlchemy engine to avoid registering F-Spot tables in SQLModel.metadata
    fspot_engine = sa_create_engine(DATABASE_URL)

    with fspot_engine.connect() as connection:
        logger.info("Trying to access the data...")

        # Check photos table exists and is readable
        try:
            result = connection.execute(
                text(
                    "SELECT id, time, base_uri, filename, roll_id FROM photos LIMIT 20"
                )
            )
            photos_check = result.fetchall()
            if not photos_check:
                logger.error("Could not open the photo table")
                sys.exit(1)
        except Exception:
            logger.error("Could not open the photo table")
            sys.exit(1)

        # Check tags table exists and is readable
        try:
            result = connection.execute(
                text("SELECT id, name, category_id FROM tags LIMIT 20")
            )
            tags_check = result.fetchall()
            if not tags_check:
                logger.error("Could not open the tags table")
                sys.exit(1)
        except Exception:
            logger.error("Could not open the tags table")
            sys.exit(1)

        # Check photo_tags table exists and is readable
        try:
            result = connection.execute(
                text("SELECT photo_id, tag_id FROM photo_tags LIMIT 20")
            )
            photostags_check = result.fetchall()
            if not photostags_check:
                logger.error("Could not open the photo-tag link table")
                sys.exit(1)
        except Exception:
            logger.error("Could not open the photo-tag link table")
            sys.exit(1)

        logger.info("Access was successfull!")

    # Import tags
    logger.info("Importing tags...")
    with fspot_engine.connect() as connection:
        result = connection.execute(text("SELECT id, name, category_id FROM tags"))
        tags = result.fetchall()

    tag_lookup = {}  # from F-spot ID to new id
    for tag_row in tags:
        fspot_id, name, category_id = tag_row
        new_id = db.add_tag(name)
        tag_lookup[fspot_id] = new_id

    # Set parent relationships
    for tag_row in tags:
        fspot_id, name, category_id = tag_row
        if not category_id or category_id <= 0:
            continue
        # A category missing from the tags table would otherwise abort the
        # import partway through; the tag is kept, just unparented.
        if category_id not in tag_lookup:
            logger.warning(
                "tag %r names a category %s that does not exist", name, category_id
            )
            continue
        try:
            db.set_parent_tag_by_id(tag_lookup[fspot_id], tag_lookup[category_id])
        except ValueError as exc:
            # F-Spot lets categories nest in a loop; the tag stays where it is.
            logger.warning("not nesting tag %r: %s", name, exc)

    logger.info("Importing tags...done")

    # Import images with optimized transaction handling
    logger.info("Importing images...")
    with fspot_engine.connect() as connection:
        result = connection.execute(
            text("SELECT id, time, base_uri, filename, roll_id FROM photos")
        )
        photos = result.fetchall()
        fspot_rolls = read_fspot_rolls(connection)

    photos_lookup = {}  # from F-spot ID to new id

    # Use a single session for all photo inserts to reduce transactions
    with Session(db.engine) as session:
        # F-Spot roll id -> our Roll, made the first time one of its photos
        # is actually added, so rolls whose files are all gone stay out.
        rolls = {}
        for photo_row in photos:
            fspot_id, time, base_uri, filename_col, fspot_roll = photo_row

            filename = fspot_uri_to_path(f"{base_uri}/{filename_col}")

            file = Path(filename)
            if not file.is_file():
                logger.warning("Image %s does not exist...skipping", file)
                continue

            # Check if already in db
            existing = session.exec(select(Item).where(Item.uri == filename)).first()
            if existing:
                logger.warning("Item with uri '%s' already exists in DB", filename)
                photos_lookup[fspot_id] = existing.id
                continue

            # F-Spot's own roll keeps its import time. A photo whose roll is
            # missing from the rolls table shares one roll for this import, so
            # it can still be found as "what came over from F-Spot".
            if fspot_roll not in fspot_rolls:
                fspot_roll = None
            if fspot_roll not in rolls:
                if fspot_roll is None:
                    rolls[None] = db.new_roll(session, f"F-Spot import of {filename}")
                else:
                    rolls[fspot_roll] = db.new_roll(
                        session,
                        f"F-Spot roll {fspot_roll}",
                        fspot_rolls[fspot_roll],
                    )

            # Create item with date from F-Spot timestamp
            item = Item(
                uri=str(filename),
                roll_id=rolls[fspot_roll].id,
                media=config.media_kind(filename),
            )
            if time and time > 0:
                try:
                    # Naive local time, as EXIF dates are read. A UTC value here
                    # would show every imported photo hours away from its real
                    # time, and a photo sorted onto the wrong day.
                    item.date = datetime.fromtimestamp(time)
                except (ValueError, OSError):
                    # Handle invalid timestamps - leave date as None
                    item.date = None

            session.add(item)
            session.flush()  # Get the id without committing
            photos_lookup[fspot_id] = item.id

        session.commit()

    logger.info("Importing images...done")

    # Add links between images and tags with optimized transaction handling
    logger.info("Adding links between images and tags")
    with fspot_engine.connect() as connection:
        result = connection.execute(text("SELECT photo_id, tag_id FROM photo_tags"))
        photostags = result.fetchall()

    # Use a single session for all link inserts to reduce transactions
    with Session(db.engine) as session:
        for photo_tag_row in photostags:
            photo_id, tag_id = photo_tag_row

            tag_id_new = tag_lookup.get(tag_id)
            item_id = photos_lookup.get(photo_id)

            if (tag_id_new is None) or (item_id is None):
                logger.warning("[Warning] missing ids... skipping one tag<->item pair")
                continue

            # Check if link already exists
            existing = session.exec(
                select(ItemTagLink).where(
                    ItemTagLink.item_id == item_id,
                    ItemTagLink.tag_id == tag_id_new,
                )
            ).first()
            if existing:
                continue

            link = ItemTagLink(item_id=item_id, tag_id=tag_id_new)
            session.add(link)

        session.commit()

    logger.info("Adding links between images and tags...done")

    logger.info("Import done")
    sys.exit(0)
