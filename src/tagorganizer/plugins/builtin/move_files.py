"""Move files that live outside the configured library into it.

Copyright 2024 Arun Persaud.

This file is part of TagOrganizer, distributed under the GNU General Public
License v3 or later. See the LICENSE file for details.
"""

from pathlib import Path

from tagorganizer.paths import is_inside
from tagorganizer.plugins import Option, Plugin
from tagorganizer.plugins.builtin._move import destination_for, move_item

CHUNK = 10


class MoveFiles(Plugin):
    name = "Move Files to Default Dirs"
    description = "Move (or copy) files outside the configured directories into them."
    category = "Files"
    # Moving an arbitrary subset of a library invites confusion about what
    # just happened to which files.
    accepts_selection = False
    # Moving is what a library wants; copying is for files on a drive that
    # should keep its own photos, such as a camera card or a backup disk.
    options = (
        Option(
            "copy",
            "Copy instead of move: leave the originals where they are",
            default=False,
        ),
    )

    def run(self, ctx):
        copy = ctx.options.get("copy", False)
        roots = [Path(ctx.photos).resolve(), Path(ctx.videos).resolve()]
        items = ctx.items_outside_library()
        total = len(items)
        done = 0
        moved = 0

        for item in items:
            if ctx.cancelled:
                break
            done += 1
            if done % CHUNK == 0:
                yield total, done
            source = Path(item.uri)
            if not source.is_file():
                ctx.message(f"[Error] item {item.uri} does not exist")
                continue
            # The database compares the stored path as text. A path stored
            # through a symlink can name a file that is already in the library,
            # and filing it again would rearrange the user's own folders.
            real = source.resolve()
            if any(is_inside(real, root) for root in roots):
                ctx.message(f"[Skip] {item.uri} is already in the library, as {real}")
                continue

            target = destination_for(item, ctx.photos, ctx.videos)
            if target is None:
                ctx.message(f"[Error] cannot handle {source.suffix} for {item.uri}")
                continue
            # Undated items are filed under no-date/, which FixNoDateFiles
            # empties once a date is found. That is the intended destination,
            # so this is a note, not an error.
            if not item.date:
                ctx.message(
                    f"[Note] item {item.uri} has no date; filing it under no-date"
                )

            if move_item(item, target, ctx, copy=copy):
                moved += 1

        ctx.message(f"items outside the library: {total}")
        ctx.message(f"{'copied' if copy else 'moved'} {moved} items")
        yield total, done
