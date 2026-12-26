"""Local copies of a profile's database.

The database is the only record of the tagging: nothing is written back to
the photos. So it is copied before every schema upgrade and at most once a
day when it is opened, into a "backups" folder beside it, and the oldest
copies are dropped once there are more than KEEP.

Copies are made with SQLite's online backup API rather than a file copy: it
gives a consistent snapshot even while the application has the database open,
which a byte copy taken mid-write does not.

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

from contextlib import closing
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import re
import sqlite3

logger = logging.getLogger(__name__)

KEEP = 10
DAILY = timedelta(days=1)
_STAMP = "%Y%m%d-%H%M%S"


class BackupError(RuntimeError):
    """A backup that had to be made could not be."""


def backup_dir(db_path) -> Path:
    return Path(db_path).parent / "backups"


def _pattern(db_path) -> re.Pattern:
    # Anchored on the full stem, so the backups of "default.db" are never
    # confused with those of "default2.db" kept in the same folder.
    stem = re.escape(Path(db_path).stem)
    return re.compile(rf"^{stem}-(\d{{8}}-\d{{6}})(?:-[a-z0-9-]+)?\.db$")


def backups_of(db_path) -> list[tuple[datetime, Path]]:
    """This database's backups, newest first, with when each was taken."""
    folder = backup_dir(db_path)
    if not folder.is_dir():
        return []
    pattern = _pattern(db_path)
    found = []
    for entry in os.scandir(folder):
        match = pattern.match(entry.name)
        if match:
            taken = datetime.strptime(match.group(1), _STAMP)
            found.append((taken, Path(entry.path)))
    found.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    return found


def make_backup(db_path, reason: str = "", now: datetime | None = None) -> Path:
    """Copy the database into its backups folder and return the copy's path.

    Written under a temporary name and renamed into place, so an interrupted
    backup never leaves a file that looks complete. Raises OSError or
    sqlite3.Error on failure.
    """
    db_path = Path(db_path)
    folder = backup_dir(db_path)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime(_STAMP)
    suffix = f"-{reason}" if reason else ""
    target = folder / f"{db_path.stem}-{stamp}{suffix}.db"
    counter = 1
    while target.exists():
        counter += 1
        target = folder / f"{db_path.stem}-{stamp}{suffix}-{counter}.db"
    partial = target.with_name(target.name + ".partial")
    try:
        # Opened read-only through a URI, so a missing source raises instead
        # of being created empty and backed up as if it were the library.
        source_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(partial)) as copy,
        ):
            source.backup(copy)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    logger.info("backed up %s to %s", db_path, target)
    return target


def prune(db_path, keep: int = KEEP) -> list[Path]:
    """Delete all but the newest keep backups; returns what was deleted."""
    removed = []
    for _taken, path in backups_of(db_path)[keep:]:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            logger.warning("could not remove old backup %s", path, exc_info=True)
    return removed


def backup_on_open(
    db_path, upgrading: bool, now: datetime | None = None, keep: int = KEEP
) -> Path | None:
    """Back up an existing database as it is opened, when one is due.

    Always before a schema upgrade, which rewrites tables and cannot be
    undone; otherwise when the newest backup is a day old or more. A failed
    backup before an upgrade raises BackupError, and the upgrade is not run:
    migrating without a copy to go back to is exactly what this is here to
    prevent. A failed daily backup is logged and the database opens anyway.
    """
    now = now or datetime.now()
    existing = backups_of(db_path)
    due = upgrading or not existing or now - existing[0][0] >= DAILY
    if not due:
        return None
    try:
        made = make_backup(db_path, "before-upgrade" if upgrading else "", now)
    except (OSError, sqlite3.Error) as error:
        if upgrading:
            raise BackupError(
                f"could not back up {db_path} before upgrading it, so it was "
                f"not upgraded: {error}"
            ) from error
        logger.error("could not back up %s: %s", db_path, error)
        return None
    prune(db_path, keep)
    return made
