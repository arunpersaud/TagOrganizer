"""Each item records whether it is a photo or a video."""

import sqlite3

import pytest
from sqlalchemy import create_engine as sa_create_engine
from sqlmodel import Session, SQLModel, select

from tagorganizer import config, db, migrations
from tagorganizer.dbmove import move_items, prepare_target
from tagorganizer.models import Item
from tagorganizer.widgets.tag_bar import Condition, Filters


@pytest.mark.parametrize(
    "path, kind",
    [
        ("/p/a.JPG", "photo"),
        ("/p/a.heic", "photo"),
        ("/p/clip.MOV", "video"),
        ("/p/clip.m4v", "video"),
        ("/p/notes.txt", None),
    ],
)
def test_the_kind_follows_the_suffix(path, kind):
    assert config.media_kind(path) == kind


def _uris(filters):
    with db.new_session() as session:
        query = db.filter_query(select(Item.uri), filters, session)
        return sorted(session.exec(query).all())


class TestAdding:
    def test_an_import_records_the_kind(self, temp_db):
        ids = db.add_images(["/p/a.jpg", "/p/b.mp4"])
        kinds = {i.uri: i.media for i in db.get_items_by_ids(ids)}
        assert kinds == {"/p/a.jpg": "photo", "/p/b.mp4": "video"}

    def test_adding_one_records_the_kind(self, temp_db):
        item_id = db.add_image("/p/b.webm")
        assert db.get_items_by_ids([item_id])[0].media == "video"


class TestVideosFilter:
    def test_the_chip_shows_only_videos(self, temp_db):
        db.add_images(["/p/a.jpg", "/p/b.mp4", "/p/c.mov"])
        assert _uris(Filters(videos=True)) == ["/p/b.mp4", "/p/c.mov"]

    def test_it_works_inside_an_or_group(self, temp_db):
        db.add_images(["/p/a.jpg", "/p/b.mp4", "/p/c.jpg"])
        db.add_tag("Beach")
        db.set_tag_photo_by_ids(db.get_items_by_ids([1])[0].id, db.get_tag("Beach").id)
        group = [Condition("videos", True), Condition("tag", "Beach")]
        assert _uris(Filters(groups=[group])) == ["/p/a.jpg", "/p/b.mp4"]


class TestMigration:
    PREVIOUS = "b8f3d2a61c47"

    @pytest.fixture
    def old_library(self, tmp_path, monkeypatch):
        path = tmp_path / "library.db"
        db.set_engine(str(path))
        monkeypatch.setenv("TAGORGANIZER_DB_URL", f"sqlite:///{path}")
        migrations.upgrade_db(self.PREVIOUS)
        db.engine.dispose()
        connection = sqlite3.connect(path)
        connection.executescript(
            """
            INSERT INTO item (id, uri, uri_md5, data_xxhash) VALUES
                (1, '/p/a.JPG', '', ''),
                (2, '/p/b.Mp4', '', ''),
                (3, 'C:\\p\\c.mov', '', ''),
                (4, '/p/d.xyz', '', '');
            INSERT INTO tag (id, name, parent_id) VALUES (1, 'Videos', NULL);
            """
        )
        connection.commit()
        connection.close()
        return path

    def test_existing_items_are_classified(self, old_library):
        migrations.upgrade_db()
        kinds = {i.id: i.media for i in db.get_items_by_ids([1, 2, 3, 4])}
        assert kinds == {1: "photo", 2: "video", 3: "video", 4: None}

    def test_a_tag_named_videos_is_renamed(self, old_library):
        migrations.upgrade_db()
        assert [t.name for t in db.get_all_tags()] == ["Videos (tag)"]


def test_the_kind_moves_to_another_profile(tmp_path):
    source_path = tmp_path / "source.db"
    target_path = tmp_path / "target.db"
    engine = sa_create_engine(f"sqlite:///{source_path}")
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    prepare_target(target_path)
    db.set_engine(str(source_path))
    ids = db.add_images(["/p/a.mp4"])

    with db.new_session() as session:
        move_items(session, target_path, ids)

    target = sa_create_engine(f"sqlite:///{target_path}")
    with Session(target) as session:
        assert session.exec(select(Item.media)).one() == "video"
    target.dispose()
