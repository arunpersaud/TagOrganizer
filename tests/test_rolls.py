"""Import rolls: every import is a group that can be found again.

Labels are "YYYY-MM-DD:id" - the day of the import and the roll's id. A chip
with such a name filters on the roll, so no tag may take one.
"""

import sqlite3
from datetime import datetime

import pytest
from sqlalchemy import create_engine as sa_create_engine, text
from sqlmodel import Session, SQLModel, select

from tagorganizer import db, migrations
from tagorganizer.DBimport import import_f_spot
from tagorganizer.dbmove import move_items, prepare_target
from tagorganizer.models import Item, Roll
from tagorganizer.widgets.tag_bar import Condition, Filters, is_reserved_name

from test_dbimport import create_fspot_database


def _rolls():
    with db.new_session() as session:
        return session.exec(select(Roll).order_by(Roll.id)).all()


def _uris(filters):
    with db.new_session() as session:
        query = db.filter_query(select(Item.uri), filters, session)
        return sorted(session.exec(query).all())


def _label(roll_id):
    with db.new_session() as session:
        return session.get(Roll, roll_id).name


class TestAddingMakesARoll:
    def test_one_import_is_one_roll(self, temp_db):
        ids = db.add_images(["/p/a.jpg", "/p/b.jpg"], source="/p")
        rolls = _rolls()
        assert len(rolls) == 1
        assert rolls[0].source == "/p"
        assert {i.roll_id for i in db.get_items_by_ids(ids)} == {rolls[0].id}

    def test_each_import_gets_its_own_roll(self, temp_db):
        first = db.add_images(["/p/a.jpg"])
        second = db.add_images(["/p/b.jpg"])
        rolls = {i.roll_id for i in db.get_items_by_ids(first + second)}
        assert len(rolls) == 2

    def test_an_import_that_adds_nothing_leaves_no_roll(self, temp_db):
        db.add_images(["/p/a.jpg"])
        db.add_images(["/p/a.jpg"])
        assert len(_rolls()) == 1

    def test_a_file_already_there_keeps_its_roll(self, temp_db):
        (old,) = db.add_images(["/p/a.jpg"])
        before = db.get_items_by_ids([old])[0].roll_id
        db.add_images(["/p/a.jpg", "/p/b.jpg"])
        assert db.get_items_by_ids([old])[0].roll_id == before

    def test_the_label_is_the_day_and_the_id(self, temp_db):
        with db.new_session() as session:
            roll = db.new_roll(session, time=datetime(2024, 4, 15, 9, 30))
            session.commit()
            assert roll.name == f"2024-04-15:{roll.id}"


class TestFilteringByRoll:
    @pytest.fixture
    def two_rolls(self, temp_db):
        first = db.add_images(["/p/a.jpg", "/p/b.jpg"])
        second = db.add_images(["/p/c.jpg"])
        return first, second

    def test_a_roll_chip_shows_that_import(self, two_rolls):
        first, _ = two_rolls
        label = _label(db.get_items_by_ids(first)[0].roll_id)
        assert _uris(Filters(tags=[label])) == ["/p/a.jpg", "/p/b.jpg"]

    def test_a_wrong_day_matches_nothing(self, two_rolls):
        first, _ = two_rolls
        roll_id = db.get_items_by_ids(first)[0].roll_id
        assert _uris(Filters(tags=[f"1999-01-01:{roll_id}"])) == []

    def test_rolls_can_be_grouped_with_or(self, two_rolls):
        first, second = two_rolls
        labels = [
            _label(db.get_items_by_ids(ids)[0].roll_id) for ids in (first, second)
        ]
        group = [Condition("tag", label) for label in labels]
        assert _uris(Filters(groups=[group])) == ["/p/a.jpg", "/p/b.jpg", "/p/c.jpg"]

    def test_the_list_counts_photos_newest_first(self, two_rolls):
        _, second = two_rolls
        rolls = db.get_rolls()
        assert [count for _, count, _ in rolls] == [1, 2]
        assert rolls[0][0] == _label(db.get_items_by_ids(second)[0].roll_id)

    def test_a_roll_whose_photos_are_gone_is_not_listed(self, two_rolls):
        _, second = two_rolls
        db.delete_item(second[0])
        assert [count for _, count, _ in db.get_rolls()] == [2]


class TestRollNamesAreReserved:
    @pytest.mark.parametrize("name", ["2024-04-15:2", " 2024-04-15:12 "])
    def test_a_roll_label_is_reserved(self, name):
        assert is_reserved_name(name)

    @pytest.mark.parametrize("name", ["2024-04-15", "Trip 2024-04-15:2", "a:2"])
    def test_other_names_are_not(self, name):
        assert not is_reserved_name(name)

    def test_renaming_a_tag_to_a_roll_label_is_refused(self, temp_db):
        tag_id = db.add_tag("Beach")
        with pytest.raises(ValueError):
            db.rename_tag(tag_id, "2024-04-15:2")


class TestMigration:
    PREVIOUS = "e7a2b4c9d1f0"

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
            INSERT INTO item (id, uri, uri_md5, data_xxhash)
            VALUES (1, '/p/a.jpg', '', '');
            INSERT INTO tag (id, name, parent_id)
            VALUES (1, '2024-04-15:2', NULL), (2, 'Beach', NULL);
            """
        )
        connection.commit()
        connection.close()
        return path

    def test_existing_items_have_no_roll(self, old_library):
        migrations.upgrade_db()
        assert db.get_items_by_ids([1])[0].roll_id is None
        assert db.get_rolls() == []

    def test_a_tag_named_like_a_roll_is_renamed(self, old_library):
        migrations.upgrade_db()
        names = {t.name for t in db.get_all_tags()}
        assert names == {"2024-04-15:2 (tag)", "Beach"}


class TestFSpotRolls:
    @pytest.fixture
    def fspot(self, tmp_path):
        for i in range(1, 4):
            (tmp_path / f"photo{i}.jpg").write_bytes(b"fake image data")
        path = tmp_path / "fspot.db"
        create_fspot_database(path, tmp_path)
        return path

    def _add_rolls(self, path):
        engine = sa_create_engine(f"sqlite:///{path}")
        with engine.connect() as connection:
            connection.execute(text("CREATE TABLE rolls (id INTEGER, time INTEGER)"))
            # 2015-06-01 12:00 UTC and 2016-07-01 12:00 UTC
            connection.execute(
                text("INSERT INTO rolls VALUES (7, 1433160000), (8, 1467374400)")
            )
            connection.execute(text("UPDATE photos SET roll_id = 7 WHERE id IN (1,2)"))
            connection.execute(text("UPDATE photos SET roll_id = 8 WHERE id = 3"))
            connection.commit()
        engine.dispose()

    def _roll_of(self, name):
        with db.new_session() as session:
            item = session.exec(select(Item).where(Item.uri.endswith(name))).one()
            return session.get(Roll, item.roll_id)

    def test_fspot_rolls_are_kept_with_their_time(self, temp_db, fspot):
        self._add_rolls(fspot)
        with pytest.raises(SystemExit):
            import_f_spot(fspot)
        first, second, third = (self._roll_of(f"photo{i}.jpg") for i in (1, 2, 3))
        assert first.id == second.id != third.id
        assert first.time == datetime.fromtimestamp(1433160000)
        assert first.source == "F-Spot roll 7"

    def test_without_a_rolls_table_the_import_is_one_roll(self, temp_db, fspot):
        with pytest.raises(SystemExit):
            import_f_spot(fspot)
        rolls = {self._roll_of(f"photo{i}.jpg").id for i in (1, 2, 3)}
        assert len(rolls) == 1


class TestMovingToAnotherProfile:
    def test_moved_photos_arrive_in_a_new_roll(self, tmp_path):
        source_path = tmp_path / "source.db"
        target_path = tmp_path / "target.db"
        engine = sa_create_engine(f"sqlite:///{source_path}")
        SQLModel.metadata.create_all(engine)
        engine.dispose()
        prepare_target(target_path)
        db.set_engine(str(source_path))
        ids = db.add_images(["/p/a.jpg", "/p/b.jpg"])

        with db.new_session() as session:
            move_items(session, target_path, ids, source_label="profile home")

        target = sa_create_engine(f"sqlite:///{target_path}")
        with Session(target) as session:
            items = session.exec(select(Item)).all()
            rolls = session.exec(select(Roll)).all()
        target.dispose()
        assert len(rolls) == 1
        assert rolls[0].source == "moved from profile home"
        assert {item.roll_id for item in items} == {rolls[0].id}


class TestTagView:
    def test_imports_are_listed_and_double_click_filters(self, window_for):
        window = window_for()
        db.add_images(["/p/a.jpg", "/p/b.jpg"])
        db.add_images(["/p/c.jpg"])
        window.refresh_after_data_change()

        model = window.tag_view.tag_model
        heading = model.findItems("Imports")[0]
        assert heading.rowCount() == 2

        newest = heading.child(0)
        window.tag_view.select_tag(newest.index())
        assert window.tag_bar.get_filters().tags == [newest.text().split(" ")[0]]
        assert db.get_number_of_items(window.tag_bar.get_filters()) == 1

    def test_double_clicking_the_heading_adds_no_chip(self, window_for):
        window = window_for()
        db.add_images(["/p/a.jpg"])
        window.refresh_after_data_change()
        heading = window.tag_view.tag_model.findItems("Imports")[0]
        window.tag_view.select_tag(heading.index())
        assert window.tag_bar.get_filters().tags == []
