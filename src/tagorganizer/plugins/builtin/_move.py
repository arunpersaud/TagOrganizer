"""Shared logic for the two plugins that move files into the library.

Underscore-prefixed so discovery skips it: it defines no plugin of its own.

Copyright 2024 Arun Persaud.

This file is part of TagOrganizer, distributed under the GNU General Public
License v3 or later. See the LICENSE file for details.
"""

import logging
import shutil
from pathlib import Path

from tagorganizer import config
from tagorganizer.widgets.helper import (
    calculate_md5,
    calculate_xxhash,
    forget_thumbnail,
)

logger = logging.getLogger(__name__)


def destination_for(item, photo_dir: Path, video_dir: Path) -> Path | None:
    """Where this item belongs, or None if its type is not one we handle.

    Photos and videos go to different trees, then by capture date, so a
    library stays browsable on disk as well as in the app. Undated items go to
    'no-date', which FixNoDateFiles later empties once dates are known.
    """
    filepath = Path(item.uri)
    ext = filepath.suffix.lower()

    if ext in config.PHOTO_SUFFIX:
        root = Path(photo_dir)
    elif ext in config.VIDEO_SUFFIX:
        root = Path(video_dir)
    else:
        return None

    if item.date:
        target = (
            root
            / f"{item.date.year:04d}"
            / f"{item.date.month:02d}"
            / f"{item.date.day:02d}"
            / filepath.name
        )
    else:
        target = root / "no-date" / filepath.name

    # Normalise the extension case, so 'a.JPG' and 'a.jpg' cannot both exist.
    return target.with_suffix(ext)


def move_item(item, target: Path, ctx, copy: bool = False) -> bool:
    """Move (or copy) one file, repoint its item and save it. True if it went.

    Never overwrites: two photos taken the same day can share a filename, and
    losing one silently would be unrecoverable. A destination that another
    item already claims is refused as well, even when its file is gone: the
    item cannot take a path that is already taken in the library.

    With copy, the original stays where it was - an external drive keeps its
    photos - and the item follows the new copy in the library.

    The file operation is the last step before saving, and everything that
    might raise is computed first, so a failure leaves the file where the item
    says it is. If saving fails after the file went, the file is put back (or
    the copy removed), so the library and the disk still agree.
    """
    source = Path(item.uri)
    if target.exists():
        ctx.message(f"File already exists in the correct directory: {target}")
        return False
    if ctx.has_item(target):
        ctx.message(f"Another item already records the path {target}; not moving")
        return False

    old = (item.uri, item.uri_md5, item.data_xxhash)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        new_uri = str(target)
        new_md5 = calculate_md5(new_uri)
        # Moving does not change the content, so the content hash is taken
        # from the source before the move and not recomputed afterwards.
        new_xxhash = calculate_xxhash(source)
        if copy:
            shutil.copy2(source, target)
        else:
            shutil.move(source, target)
    except Exception as error:
        logger.exception("Failed to move %s to %s", source, target)
        # A copy that failed part way leaves a partial file at the target. The
        # target did not exist when we started, so removing it while the source
        # is still in place cannot destroy anything the user had.
        if target.exists() and source.exists():
            target.unlink(missing_ok=True)
        ctx.message(f"Failed to move {source} to {target}: {error}")
        return False

    item.uri = new_uri
    item.uri_md5 = new_md5
    item.data_xxhash = new_xxhash
    try:
        # Saved at once. A failure partway through a batch used to leave
        # moved files the database did not know about.
        ctx.update([item])
    except Exception as error:
        logger.exception("Could not record the move of %s", source)
        item.uri, item.uri_md5, item.data_xxhash = old
        _undo_file_operation(source, target, copy, ctx)
        ctx.message(f"Could not record {target} in the library: {error}")
        return False

    try:
        # The thumbnail cache is keyed on the uri hash, which changed with the
        # path, so the old entries could never be hit again. Failing to clear
        # them costs only disk space, so it does not undo the move.
        forget_thumbnail(old[1], ctx.photos)
    except OSError as error:
        ctx.message(f"Moved, but could not clear the old thumbnails: {error}")

    verb = "Copied" if copy else "Moved"
    ctx.message(f"{verb} {source} to {target}")
    return True


def _undo_file_operation(source: Path, target: Path, copy: bool, ctx) -> None:
    """Put the disk back the way the item still describes it."""
    try:
        if copy:
            target.unlink(missing_ok=True)
        else:
            shutil.move(target, source)
    except Exception as error:
        logger.exception("Could not undo the move of %s", source)
        ctx.message(
            f"[Error] {source} is now at {target}, but the library still "
            f"lists the old path: {error}"
        )
