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

import configparser
import platformdirs
import logging
from pathlib import Path
import os

from . import db
from .backup import backup_on_open
from .migrations import needs_upgrade, upgrade_db, stamp_db
from .paths import same_path

# Define the application name and author
APP_NAME = "TagOrganizer"
APP_AUTHOR = "TagOrganizer"

logger = logging.getLogger(__name__)

# Define the path to the config file
config_dir = Path(platformdirs.user_config_dir(APP_NAME, APP_AUTHOR))
default_config_file_path = config_dir / "config.ini"
# Where AI access listens unless [DEFAULT] ai_port says otherwise.
DEFAULT_AI_PORT = 47615

PHOTO_SUFFIX = [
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
]
VIDEO_SUFFIX = [
    ".avi",
    ".mp4",
    ".mkv",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".3gp",
    ".m4v",
]
ALL_SUFFIX = PHOTO_SUFFIX + VIDEO_SUFFIX


def media_kind(path) -> str | None:
    """ "photo" or "video" by file suffix, or None for anything else."""
    suffix = Path(path).suffix.lower()
    if suffix in PHOTO_SUFFIX:
        return "photo"
    if suffix in VIDEO_SUFFIX:
        return "video"
    return None


class ProfileNotFoundError(Exception):
    """The requested profile is not defined in this config file.

    Raised rather than exiting: read_config runs while the GUI is up, and a
    profile the user mistyped must not take the application down with it.
    """

    def __init__(self, profile: str, config_file):
        super().__init__(f"profile {profile!r} not found in {config_file}")
        self.profile = profile
        self.config_file = Path(config_file)


class InvalidProfileError(ProfileNotFoundError):
    """The profile exists but cannot be used: a required setting is missing.

    A subclass of ProfileNotFoundError so the callers that catch the one
    catch the other too, and a half-written profile cannot crash a menu action.
    """

    def __init__(self, profile: str, config_file, reason: str):
        Exception.__init__(
            self, f"profile {profile!r} in {config_file} is unusable: {reason}"
        )
        self.profile = profile
        self.config_file = Path(config_file)
        self.reason = reason


_PROFILE_SETTINGS = ("database", "photo_path", "video_path")


def next_database_name(profile: str, exists, limit: int = 100_000) -> str | None:
    """First unused database file name for this profile.

    `exists` answers whether a candidate is taken, which keeps the search itself
    off the filesystem and testable.
    """
    name = f"media-{profile}.db"
    if not exists(name):
        return name

    for i in range(limit):
        name = f"media-{profile}-{i:05d}.db"
        if not exists(name):
            return name
    return None


class ConfigManager:
    def __init__(self, config_file: Path | None = None, profile: str | None = None):
        self.config = None

        # Both are chosen before read_config runs. Opening the default library
        # first and switching afterwards would create and migrate a database
        # the user never asked for - which is exactly what --config used to do.
        self.profile = profile or "default"
        self.config_file = config_file or default_config_file_path

        # locations needed in app
        self.db = None
        self.photos = None
        self.videos = None

        self.read_config()

    def read_config(self):
        if not self.config_file.exists():
            # First run: there is no existing configuration to protect, and
            # create_default_config writes through self.config, so it has to
            # exist. The no-mutation-on-failure guarantee below is about
            # switching to a bad config file while the application is running,
            # and that path always has a file already.
            if self.config is None:
                self.config = configparser.ConfigParser()
            self.create_default_config()

        config = configparser.ConfigParser()
        config.read(self.config_file)

        # Everything is checked before anything is assigned. The DEFAULT
        # section counts as present to configparser, but it is not a profile:
        # its settings are the global ones, so selecting it used to fail with
        # a KeyError rather than a message.
        if self.profile == configparser.DEFAULTSECT or self.profile not in config:
            raise ProfileNotFoundError(self.profile, self.config_file)
        section = config[self.profile]
        for setting in _PROFILE_SETTINGS:
            if not section.get(setting):
                raise InvalidProfileError(
                    self.profile, self.config_file, f"no '{setting}' setting"
                )
        db_path_text = section["database"]
        photos = Path(section["photo_path"]).expanduser().resolve()
        videos = Path(section["video_path"]).expanduser().resolve()

        # Opening the database is the step that can fail (a migration can
        # refuse an old file). The previous library stays in place until it
        # has opened, so a failure leaves the application on the profile it
        # was showing.
        previous_db = getattr(self, "db", None)
        previous_url = os.environ.get("TAGORGANIZER_DB_URL")
        db.set_engine(db_path_text)
        os.environ["TAGORGANIZER_DB_URL"] = f"sqlite:///{db_path_text}"
        try:
            self._open_database(Path(db_path_text))
        except Exception:
            if previous_db is not None:
                db.set_engine(previous_db)
                if previous_url is None:
                    os.environ.pop("TAGORGANIZER_DB_URL", None)
                else:
                    os.environ["TAGORGANIZER_DB_URL"] = previous_url
            raise

        self.config = config
        self.db = db_path_text
        self.photos = photos
        self.videos = videos

    def _open_database(self, db_path: Path) -> None:
        """Create the database if it is new, otherwise bring it up to date."""
        db_is_new = not db_path.exists()

        # Building the schema and stamping it are only ever correct together:
        # create_all writes the *current* models, so the migrations that would
        # have built them must be marked done rather than run.
        if db_is_new:
            db.create_db()
            stamp_db("head")
        else:
            # An existing database belongs to the migrations. Calling
            # create_all here would create any table a pending migration is
            # about to add, and that migration would then fail on the table it
            # found already there - leaving the application unable to open a
            # library it opened fine yesterday.
            #
            # Backed up first: the database is the only record of the tagging,
            # and an upgrade rewrites it in place.
            backup_on_open(db_path, upgrading=needs_upgrade(db_path))
            upgrade_db()

    def find_new_database_name(self, dir, profile=None):
        """Find an unused database name in `dir`."""
        if profile is None:
            profile = self.profile
        return next_database_name(profile, lambda name: (dir / name).exists())

    def create_default_config(self):
        # Get the user data directory for the application
        data_dir = Path(platformdirs.user_data_dir(APP_NAME, APP_AUTHOR))

        # Ensure the data directory exists
        data_dir.mkdir(parents=True, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)

        photo_dir = platformdirs.user_pictures_dir()
        video_dir = platformdirs.user_videos_dir()

        self.create_new_profile("default", data_dir, photo_dir, video_dir)

    def create_new_profile(
        self, name: str, database_path: Path, photo_dir: str, video_dir: str
    ):
        name = name.strip()
        if not name:
            logger.error("refusing to create a profile with an empty name")
            return
        if name == configparser.DEFAULTSECT:
            # configparser treats the literal [DEFAULT] section as the fallback
            # for every other section, so a profile by that exact name would leak
            # its keys into all others. Section names are case-sensitive, so
            # "default" is fine; only the literal "DEFAULT" is forbidden.
            logger.error("'DEFAULT' is reserved; pick another profile name")
            return
        if name in self.config:
            logger.error("profile %r already exists in the config; not adding it", name)
            return

        database_path = Path(database_path)
        database_path.mkdir(parents=True, exist_ok=True)

        db_name = self.find_new_database_name(database_path, name)
        if db_name is None:
            logger.error("cannot find an unused database name in %s", database_path)
            return

        db_path = database_path / db_name

        self.config[name] = {
            "database": str(db_path),
            "photo_path": photo_dir,
            "video_path": video_dir,
        }
        with self.config_file.open("w") as configfile:
            self.config.write(configfile)

    def get_disabled_plugins(self) -> set[str]:
        """Plugin names the user has switched off.

        Stored in [DEFAULT] because it is global rather than per profile, and
        because configparser does not report DEFAULT as a section - so it
        cannot turn up in the Profiles menu the way a [plugins] section would.

        Semicolon-separated: plugin names are menu labels and contain spaces,
        so commas would be ambiguous.
        """
        raw = self.config.defaults().get("disabled_plugins", "")
        return {name.strip() for name in raw.split(";") if name.strip()}

    def get_people_tag(self) -> str:
        """The tag whose subtree names people, for the Unnamed faces filter.

        Global, in [DEFAULT], like disabled_plugins: the tag tree is per
        library, but how the user names it is a habit, not a library property.
        """
        return self.config.defaults().get("people_tag", "").strip() or "People"

    def get_ai_port(self) -> int:
        """The port AI access listens on, in [DEFAULT] like the other globals.

        Fixed, so the command that connects an assistant stays valid from
        one run to the next.
        """
        raw = self.config.defaults().get("ai_port", "").strip()
        try:
            port = int(raw)
        except ValueError:
            return DEFAULT_AI_PORT
        return port if 0 <= port < 65536 else DEFAULT_AI_PORT

    def set_disabled_plugins(self, names) -> None:
        """Store the switched-off plugins and write the config out."""
        self.config["DEFAULT"]["disabled_plugins"] = ";".join(sorted(names))
        with open(self.config_file, "w") as handle:
            self.config.write(handle)

    def get_profiles(self):
        return self.config.sections()

    def other_profiles_sharing_photos(self) -> list[str]:
        """Other profiles whose photo folder is this profile's photo folder.

        Thumbnails live inside the photo folder and are named only by the
        item's hash, so profiles on one folder share a single cache. A profile
        cannot see another's items, which is why this is asked for: a task
        that deletes cache entries it does not recognise needs to know.
        """
        mine = str(self.photos)
        sharing = []
        for name in self.get_profiles():
            if name == self.profile:
                continue
            raw = self.config[name].get("photo_path")
            if not raw:
                continue
            other = str(Path(raw).expanduser().resolve())
            if same_path(mine, other, self.photos):
                sharing.append(name)
        return sharing

    def get_profile_database(self, name: str) -> Path:
        """Return the configured database path for a profile.

        Raises ProfileNotFoundError if the profile is not defined.
        """
        if name not in self.config:
            raise ProfileNotFoundError(name, self.config_file)
        return Path(self.config[name]["database"])

    def set_config_file(self, config_file: Path):
        self._switch(config_file=Path(config_file), profile="default")

    def set_current_profile(self, profile_name):
        self._switch(profile=profile_name)

    def _switch(self, config_file=None, profile=None):
        """Load another config or profile, or leave everything as it was.

        The caller's error handling assumes a refused switch changed nothing,
        so the names are put back if the load fails.
        """
        previous = (self.config_file, self.profile)
        if config_file is not None:
            self.config_file = config_file
        if profile is not None:
            self.profile = profile
        try:
            self.read_config()
        except Exception:
            self.config_file, self.profile = previous
            raise
