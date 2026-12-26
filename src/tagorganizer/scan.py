"""Find the photos and videos under a folder the user wants to import.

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

import os
from pathlib import Path

from . import config

# Folders that hold another program's private copies of photos rather than
# photos of the user's own: importing them would add every proxy, preview and
# edit render as a photo of its own. Matched on the suffix, case ignored.
_FOREIGN_LIBRARY_SUFFIXES = (".photoslibrary", ".photolibrary", ".aplibrary")


def is_thumbnail_cache(directory: Path) -> bool:
    """Whether a folder is our own thumbnail cache.

    The cache sits at <photo dir>/thumbnails and holds one folder per size
    plus "preview". Recognised by that layout and not by the name alone, so
    a folder of the user's own called "thumbnails" is still imported. An
    empty "thumbnails" folder has nothing to import either way.
    """
    if directory.name != "thumbnails":
        return False
    try:
        with os.scandir(directory) as listing:
            children = list(listing)
    except OSError:
        return False
    return all(
        entry.is_dir(follow_symlinks=False)
        and (entry.name.isdigit() or entry.name == "preview")
        for entry in children
    )


def _skip_directory(path: Path) -> bool:
    name = path.name
    return (
        name.startswith(".")
        or name.lower().endswith(_FOREIGN_LIBRARY_SUFFIXES)
        or is_thumbnail_cache(path)
    )


def media_files(directory) -> list[Path]:
    """Every photo and video beneath directory, as absolute resolved paths.

    One walk that prunes as it goes, rather than listing everything and
    filtering afterwards: skipped trees, such as a photo library bundle with
    tens of thousands of proxies, are never descended into, and os.scandir
    answers is-file from the directory listing without a stat per file.

    Left out: hidden files and folders (macOS "._" resource forks on external
    drives, .Trashes, .DS_Store), our own thumbnail cache, and other programs'
    photo library bundles.

    The root is resolved, so the stored paths are the canonical ones the
    library folders are compared with; a path through a symlink would make a
    photo already inside the library look as if it lived elsewhere. Symlinks
    to folders are not followed, which also means a link loop cannot hang the
    walk. A symlink to a file is resolved to the file it names.

    Returned in a stable, sorted order, so an import's ids follow the folders.
    """
    root = Path(directory).expanduser().resolve()
    suffixes = {ext.lower() for ext in config.ALL_SUFFIX}
    found = []
    pending = [root]
    while pending:
        here = pending.pop()
        try:
            with os.scandir(here) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            # An unreadable folder costs its own photos, not the import.
            continue
        subdirectories = []
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                path = here / entry.name
                if not _skip_directory(path):
                    subdirectories.append(path)
                continue
            name = entry.name
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() not in suffixes:
                continue
            if entry.is_symlink():
                target = (here / name).resolve()
                if target.is_file():
                    found.append(target)
            elif entry.is_file(follow_symlinks=False):
                found.append(here / name)
        # Reversed onto the stack, so folders come off it in name order.
        pending.extend(reversed(subdirectories))
    return found
