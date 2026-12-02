"""What an AI assistant can read and change, and that every change undoes."""

from datetime import date, datetime

import pytest

from tagorganizer import ai_api, db
from tagorganizer.ai_api import ItemQuery


@pytest.fixture
def library(temp_db):
    ids = db.add_images(
        ["/p/yosemite1.jpg", "/p/yosemite2.jpg", "/p/office.jpg", "/p/clip.mp4"]
    )
    y1, y2, office, clip = ids
    db.set_date([y1], datetime(2012, 6, 1, 10))
    db.set_date([y2], datetime(2021, 6, 1, 10))
    db.set_date([office], datetime(2015, 3, 3, 9))
    db.set_location([y1, y2], 37.74, -119.59)
    db.set_location([office], 37.87, -122.27)
    db.set_face_counts([(y1, 3), (y2, 1), (office, 3)])
    ai_api.add_tags([y1, y2], ["Yosemite"])
    ai_api.add_tags([office], ["Work"])
    return {"y1": y1, "y2": y2, "office": office, "clip": clip}


def _ids(query):
    return set(ai_api.find_ids(query))


class TestQuerying:
    def test_tag_and_time_frame(self, library):
        query = ItemQuery(
            tags_all=["yosemite"], start=date(2010, 1, 1), end=date(2020, 1, 1)
        )
        assert _ids(query) == {library["y1"]}

    def test_faces(self, library):
        assert _ids(ItemQuery(min_faces=3, max_faces=3)) == {
            library["y1"],
            library["office"],
        }

    def test_area(self, library):
        query = ItemQuery(south=37.8, north=37.9, west=-122.5, east=-122.0)
        assert _ids(query) == {library["office"]}

    def test_any_and_none_of_tags(self, library):
        assert _ids(ItemQuery(tags_any=["Work", "Yosemite"])) == {
            library["y1"],
            library["y2"],
            library["office"],
        }
        assert _ids(ItemQuery(tags_none=["Work", "Yosemite"])) == {library["clip"]}

    def test_media_and_path(self, library):
        assert _ids(ItemQuery(media="video")) == {library["clip"]}
        assert _ids(ItemQuery(path_contains="OFFICE")) == {library["office"]}

    def test_a_page_says_how_many_match_in_all(self, library):
        result = ai_api.query_items(ItemQuery(media="photo"), limit=2)
        assert result["total"] == 3
        assert len(result["items"]) == 2
        # Oldest first.
        assert result["items"][0]["id"] == library["y1"]
        assert result["items"][0]["tags"] == ["Yosemite"]

    def test_a_time_zone_is_refused(self, library):
        with pytest.raises(ValueError, match="local time"):
            ai_api.find_ids(ItemQuery(start="2012-01-01T00:00:00+02:00"))

    def test_summary_and_tags(self, library):
        summary = ai_api.library_summary()
        assert (summary["items"], summary["videos"], summary["tags"]) == (4, 1, 2)
        assert {t["name"]: t["items"] for t in ai_api.list_tags()} == {
            "Work": 1,
            "Yosemite": 2,
        }

    def test_an_unknown_item_is_an_error(self, library):
        with pytest.raises(ValueError, match="no item"):
            ai_api.get_item(999)


class TestTagging:
    def test_adding_logs_and_undo_takes_it_back(self, library):
        office = library["office"]
        result = ai_api.add_tags([office, library["y1"]], ["Work", "Berkeley"])
        # Work was already on the office photo: three new links, one new tag.
        assert (result["links_added"], result["tags_created"]) == (3, 1)

        ai_api.undo(result["action"])
        assert ai_api.get_item(office)["tags"] == ["Work"]
        assert db.get_tag("Berkeley") is None

    def test_undo_keeps_a_new_tag_that_is_used_since(self, library):
        result = ai_api.add_tags([library["y1"]], ["Berkeley"])
        db.set_tag_photo_by_ids(library["office"], db.get_tag("Berkeley").id)
        ai_api.undo(result["action"])
        assert db.get_tag("Berkeley") is not None

    def test_a_reserved_name_is_refused(self, library):
        with pytest.raises(ValueError, match="built-in"):
            ai_api.add_tags([library["y1"]], ["Videos"])

    def test_removing_and_undo(self, library):
        result = ai_api.remove_tags([library["y1"], library["y2"]], ["Yosemite"])
        assert result["links_removed"] == 2
        assert ai_api.get_item(library["y1"])["tags"] == []
        ai_api.undo(result["action"])
        assert ai_api.get_item(library["y2"])["tags"] == ["Yosemite"]

    def test_a_missing_item_changes_nothing(self, library):
        with pytest.raises(ValueError, match="no such item"):
            ai_api.add_tags([library["y1"], 999], ["Berkeley"])
        assert db.get_tag("Berkeley") is None
        assert all("Berkeley" not in a["summary"] for a in ai_api.list_actions())


class TestDatesAndPlaces:
    def test_set_date_and_undo(self, library):
        y1, clip = library["y1"], library["clip"]
        result = ai_api.set_date([y1, clip], datetime(2000, 1, 1))
        assert db.get_items_by_ids([clip])[0].date == datetime(2000, 1, 1)
        ai_api.undo(result["action"])
        dates = {i.id: i.date for i in db.get_items_by_ids([y1, clip])}
        assert dates == {y1: datetime(2012, 6, 1, 10), clip: None}

    def test_undo_leaves_a_date_changed_since(self, library):
        y1, y2 = library["y1"], library["y2"]
        result = ai_api.set_date([y1, y2], datetime(2000, 1, 1))
        db.set_date([y2], datetime(2030, 1, 1))
        message = ai_api.undo(result["action"])
        assert "left 1 alone" in message
        dates = {i.id: i.date for i in db.get_items_by_ids([y1, y2])}
        assert dates == {y1: datetime(2012, 6, 1, 10), y2: datetime(2030, 1, 1)}

    def test_shifting_a_camera_clock(self, library):
        y1, clip = library["y1"], library["clip"]
        result = ai_api.shift_dates([y1, clip], -3600)
        assert result["without_date"] == 1
        assert db.get_items_by_ids([y1])[0].date == datetime(2012, 6, 1, 9)
        ai_api.undo(result["action"])
        assert db.get_items_by_ids([y1])[0].date == datetime(2012, 6, 1, 10)

    def test_set_location_and_undo(self, library):
        office, clip = library["office"], library["clip"]
        result = ai_api.set_location([office, clip], 1.0, 2.0)
        ai_api.undo(result["action"])
        places = {
            i.id: (i.latitude, i.longitude) for i in db.get_items_by_ids([office, clip])
        }
        assert places == {office: (37.87, -122.27), clip: (None, None)}

    def test_a_location_off_the_globe_is_refused(self, library):
        with pytest.raises(ValueError):
            ai_api.set_location([library["y1"]], 91, 0)


class TestDerived:
    def test_marking_and_undo(self, library):
        y1, y2 = library["y1"], library["y2"]
        result = ai_api.mark_derived(y2, [y1])
        assert db.get_parent_ids(y2) == [y1]
        ai_api.undo(result["action"])
        assert db.get_parent_ids(y2) == []

    def test_a_cycle_is_refused(self, library):
        y1, y2 = library["y1"], library["y2"]
        ai_api.mark_derived(y2, [y1])
        with pytest.raises(ValueError, match="ancestor"):
            ai_api.mark_derived(y1, [y2])

    def test_importing_new_files_from_the_folder(self, library, tmp_path):
        out = tmp_path / "derived"
        out.mkdir()
        made = out / "y1-bw.jpg"
        made.write_bytes(b"x")
        result = ai_api.import_derived(
            [str(made)], out, parent_ids=[library["y1"]], tags=["B&W"], note="b/w"
        )
        (new,) = result["ids"]
        item = ai_api.get_item(new)
        assert item["derived_from"] == [library["y1"]]
        assert item["tags"] == ["B&W"]
        assert item["import"] == result["import"]

        ai_api.undo(result["action"])
        with pytest.raises(ValueError):
            ai_api.get_item(new)
        assert made.exists()
        assert all(entry["source"] != "AI: b/w" for entry in ai_api.list_imports())

    def test_files_outside_the_folder_are_refused(self, library, tmp_path):
        out = tmp_path / "derived"
        out.mkdir()
        elsewhere = tmp_path / "other.jpg"
        elsewhere.write_bytes(b"x")
        with pytest.raises(ValueError, match="not inside"):
            ai_api.import_derived([str(elsewhere)], out)
        with pytest.raises(ValueError, match="not inside"):
            ai_api.import_derived([str(out / ".." / "other.jpg")], out)


class TestLog:
    def test_newest_first_and_undo_only_once(self, library):
        first = ai_api.add_tags([library["clip"]], ["A"])["action"]
        second = ai_api.add_tags([library["clip"]], ["B"])["action"]
        actions = ai_api.list_actions()
        assert [a["id"] for a in actions[:2]] == [second, first]
        ai_api.undo(first)
        with pytest.raises(ValueError, match="already undone"):
            ai_api.undo(first)
        assert next(a for a in ai_api.list_actions() if a["id"] == first)["undone"]
