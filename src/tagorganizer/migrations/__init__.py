"""DB migrations"""

import logging
from pathlib import Path

from contextlib import closing
import sqlite3

from alembic.config import Config
from alembic import command
from alembic.script import ScriptDirectory


ROOT_PATH = Path(__file__).parent.parent
ALEMBIC_CFG = Config(ROOT_PATH / "alembic.ini")

logger = logging.getLogger(__name__)


def current_db(verbose=False):
    command.current(ALEMBIC_CFG, verbose=verbose)


def upgrade_db(revision="head"):
    logger.info("upgrading database to %s", revision)
    command.upgrade(ALEMBIC_CFG, revision)


def downgrade_db(revision):
    command.downgrade(ALEMBIC_CFG, revision)


def stamp_db(revision="head"):
    """Stamp the database at a revision without running migrations.

    Used for newly created databases that already have the full schema
    created via SQLModel.metadata.create_all().
    """
    logger.info("stamping new database at %s", revision)
    command.stamp(ALEMBIC_CFG, revision)


def needs_upgrade(db_path: Path) -> bool:
    """Whether opening this database will run a migration.

    Read straight from the file, without an engine: this is asked before the
    database is opened, to decide whether to back it up first. A database that
    records no revision, or one this build does not know, counts as needing
    one - better a backup too many than an upgrade without one.
    """
    head = ScriptDirectory.from_config(ALEMBIC_CFG).get_current_head()
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            row = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()
    except sqlite3.Error:
        return True
    return row is None or row[0] != head
