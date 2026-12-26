"""The file-moving and reporting plugins.

These move real files, so the destination logic is a pure function tested on
its own, and the plugins are exercised against a real temporary tree.
"""

from datetime import datetime
from pathlib import Path

import pytest
from sqlmodel import Session

from tagorganizer import db
from tagorganizer.models import Item
from tagorganizer.plugins.builtin._move import destination_for
from tagorganizer.plugins.builtin.fix_no_date_files import FixNoDateFiles
from tagorganizer.plugins.builtin.list_files_not_in_db import ListFilesNotInDb
from tagorganizer.plugins.builtin.list_files_outside_dirs import ListFilesOutsideDirs
from tagorganizer.plugins.builtin.move_files import MoveFiles
from tagorganizer.plugins.context import TaskContext
from tagorganizer.scope import Scope


def run(plugin, tmp_path, photos=None, videos=None):
    messages = []
    ctx = TaskContext(
        Scope.LIBRARY,
        Path(photos or tmp_path),
        Path(videos or tmp_path),
        messages.append,
    )
    list(plugin.run(ctx))
    return messages


class TestScopeRefusal:
    """Moving an arbitrary subset of a library is a footgun, and the reports
    are whole-library questions by nature."""

    def test_moving_files_is_library_only(self):
        assert MoveFiles().accepts_selection is False

    def test_fixing_no_date_files_is_library_only(self):
        assert FixNoDateFiles().accepts_selection is False

    def test_reports_are_library_only(self):
        assert ListFilesNotInDb().accepts_selection is False
        assert ListFilesOutsideDirs().accepts_selection is False

    def test_none_of_them_run_automatically(self):
        """Nothing that moves files may start on its own."""
        assert not any(
            p.auto
            for p in (
                MoveFiles(),
                FixNoDateFiles(),
                ListFilesNotInDb(),
                ListFilesOutsideDirs(),
            )
        )


class TestDestinationFor:
    def test_a_dated_photo_goes_in_a_year_month_day_tree(self, tmp_path):
        item = Item(uri="/x/a.JPG", date=datetime(2021, 3, 7))
        target = destination_for(item, tmp_path / "p", tmp_path / "v")
        assert target == tmp_path / "p" / "2021" / "03" / "07" / "a.jpg"

    def test_the_extension_case_is_normalised(self, tmp_path):
        item = Item(uri="/x/a.JPG", date=datetime(2021, 3, 7))
        assert destination_for(item, tmp_path / "p", tmp_path / "v").suffix == ".jpg"

    def test_a_video_goes_under_the_video_directory(self, tmp_path):
        item = Item(uri="/x/a.mp4", date=datetime(2021, 3, 7))
        target = destination_for(item, tmp_path / "p", tmp_path / "v")
        assert str(target).startswith(str(tmp_path / "v"))

    def test_an_undated_item_goes_to_no_date(self, tmp_path):
        item = Item(uri="/x/a.jpg", date=None)
        target = destination_for(item, tmp_path / "p", tmp_path / "v")
        assert target == tmp_path / "p" / "no-date" / "a.jpg"

    def test_an_unknown_extension_has_no_destination(self, tmp_path):
        item = Item(uri="/x/notes.txt", date=datetime(2021, 3, 7))
        assert destination_for(item, tmp_path / "p", tmp_path / "v") is None


class TestMoveFiles:
    def test_a_file_is_moved_and_the_item_follows_it(self, temp_db, tmp_path):
        source = tmp_path / "loose" / "a.jpg"
        source.parent.mkdir()
        source.write_bytes(b"photo")
        target_root = tmp_path / "library"

        with Session(temp_db) as session:
            session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
            session.commit()

        run(MoveFiles(), tmp_path, photos=target_root, videos=target_root)

        moved = target_root / "2021" / "03" / "07" / "a.jpg"
        assert moved.is_file(), "the file was not moved"
        assert not source.exists()
        assert db.get_all_items()[0].uri == str(moved)

    def test_the_hashes_are_recomputed_for_the_new_path(self, temp_db, tmp_path):
        """uri_md5 keys the thumbnail cache, so a stale one orphans the cache."""
        source = tmp_path / "loose" / "a.jpg"
        source.parent.mkdir()
        source.write_bytes(b"photo")
        target_root = tmp_path / "library"

        with Session(temp_db) as session:
            session.add(
                Item(uri=str(source), date=datetime(2021, 3, 7), uri_md5="stale")
            )
            session.commit()

        run(MoveFiles(), tmp_path, photos=target_root, videos=target_root)
        assert db.get_all_items()[0].uri_md5 != "stale"

    def test_a_missing_file_is_reported_not_fatal(self, temp_db, tmp_path):
        with Session(temp_db) as session:
            session.add(Item(uri=str(tmp_path / "gone.jpg"), date=datetime(2021, 3, 7)))
            session.commit()

        messages = run(
            MoveFiles(), tmp_path, photos=tmp_path / "lib", videos=tmp_path / "lib"
        )
        assert any("does not exist" in m for m in messages)

    def test_an_existing_destination_is_not_overwritten(self, temp_db, tmp_path):
        """Two photos with the same name on the same day must not clobber."""
        source = tmp_path / "loose" / "a.jpg"
        source.parent.mkdir()
        source.write_bytes(b"new")
        target_root = tmp_path / "library"
        existing = target_root / "2021" / "03" / "07" / "a.jpg"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"original")

        with Session(temp_db) as session:
            session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
            session.commit()

        run(MoveFiles(), tmp_path, photos=target_root, videos=target_root)
        assert existing.read_bytes() == b"original"
        assert source.exists(), "the source was removed despite the collision"


class TestMoveItemOrdering:
    """The move is the last step that can fail, so a failure leaves the file and
    the item agreeing about where it is."""

    def _item(self, temp_db, tmp_path):
        source = tmp_path / "loose" / "a.jpg"
        source.parent.mkdir()
        source.write_bytes(b"photo")
        with Session(temp_db) as session:
            session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
            session.commit()
        return (
            db.get_all_items()[0],
            source,
            tmp_path / "lib" / "2021" / "03" / "07" / "a.jpg",
        )

    def test_a_hash_failure_leaves_the_file_where_the_item_says(
        self, temp_db, tmp_path, monkeypatch
    ):
        from tagorganizer.plugins.builtin import _move

        item, source, target = self._item(temp_db, tmp_path)

        def hashing_fails(path):
            raise OSError("eio")

        monkeypatch.setattr(_move, "calculate_xxhash", hashing_fails)
        ctx = TaskContext(
            Scope.LIBRARY, tmp_path / "lib", tmp_path / "lib", lambda text: None
        )
        assert _move.move_item(item, target, ctx) is False
        assert source.exists(), "the file was moved although the item was not"
        assert not target.exists()
        assert item.uri == str(source)

    def test_a_failed_thumbnail_cleanup_does_not_undo_the_move(
        self, temp_db, tmp_path, monkeypatch
    ):
        from tagorganizer.plugins.builtin import _move

        item, _source, target = self._item(temp_db, tmp_path)

        def fail(md5, photos):
            raise OSError("cache busy")

        monkeypatch.setattr(_move, "forget_thumbnail", fail)
        ctx = TaskContext(
            Scope.LIBRARY, tmp_path / "lib", tmp_path / "lib", lambda text: None
        )
        assert _move.move_item(item, target, ctx) is True
        assert target.is_file()
        assert item.uri == str(target)

    def test_a_partial_copy_is_removed_and_the_source_kept(
        self, temp_db, tmp_path, monkeypatch
    ):
        from tagorganizer.plugins.builtin import _move

        item, source, target = self._item(temp_db, tmp_path)

        def partial_copy(src, dst):
            Path(dst).write_bytes(b"part")
            raise OSError("no space left")

        monkeypatch.setattr(_move.shutil, "move", partial_copy)
        ctx = TaskContext(
            Scope.LIBRARY, tmp_path / "lib", tmp_path / "lib", lambda text: None
        )
        assert _move.move_item(item, target, ctx) is False
        assert source.read_bytes() == b"photo"
        assert not target.exists()


class RecordingContext(TaskContext):
    """Records each persist, so the tests can see when records were saved."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saves = []

    def update(self, items):
        self.saves.append(len(items))
        super().update(items)


class TestPersistsEachMove:
    def test_each_move_is_saved_as_it_happens(self, temp_db, tmp_path):
        """A failure partway through a batch used to leave moved files the
        database did not know about. Each move is recorded straight away."""
        with Session(temp_db) as session:
            for i in range(3):
                source = tmp_path / "loose" / f"p{i}.jpg"
                source.parent.mkdir(exist_ok=True)
                source.write_bytes(b"x")
                session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
            session.commit()

        lib = tmp_path / "lib"
        ctx = RecordingContext(Scope.LIBRARY, lib, lib, lambda text: None)
        list(MoveFiles().run(ctx))
        assert ctx.saves == [1, 1, 1]


class TestUndatedMoves:
    def test_an_undated_file_is_filed_without_an_error(self, temp_db, tmp_path):
        """No-date/ is where undated items are meant to go, so reporting it as
        an error was wrong about what happened."""
        source = tmp_path / "loose" / "a.jpg"
        source.parent.mkdir()
        source.write_bytes(b"x")
        with Session(temp_db) as session:
            session.add(Item(uri=str(source)))
            session.commit()

        lib = tmp_path / "lib"
        messages = run(MoveFiles(), tmp_path, photos=lib, videos=lib)
        assert (lib / "no-date" / "a.jpg").is_file()
        assert not any("[Error]" in m for m in messages), messages


class TestFixNoDateFiles:
    def test_an_item_that_now_has_a_date_is_moved_out(self, temp_db, tmp_path):
        target_root = tmp_path / "library"
        source = target_root / "no-date" / "a.jpg"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"photo")

        with Session(temp_db) as session:
            session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
            session.commit()

        run(FixNoDateFiles(), tmp_path, photos=target_root, videos=target_root)

        assert (target_root / "2021" / "03" / "07" / "a.jpg").is_file()

    def test_an_item_still_without_a_date_is_left_alone(self, temp_db, tmp_path):
        target_root = tmp_path / "library"
        source = target_root / "no-date" / "a.jpg"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"photo")

        with Session(temp_db) as session:
            session.add(Item(uri=str(source), date=None))
            session.commit()

        run(FixNoDateFiles(), tmp_path, photos=target_root, videos=target_root)
        assert source.is_file()


class TestListFilesNotInDb:
    def test_reports_a_file_on_disk_that_is_not_in_the_database(
        self, temp_db, tmp_path
    ):
        (tmp_path / "orphan.jpg").write_bytes(b"x")
        messages = run(ListFilesNotInDb(), tmp_path)
        assert any("orphan.jpg" in m for m in messages)

    def test_a_file_already_in_the_database_is_not_reported(self, temp_db, tmp_path):
        known = tmp_path / "known.jpg"
        known.write_bytes(b"x")
        with Session(temp_db) as session:
            session.add(Item(uri=str(known)))
            session.commit()

        messages = run(ListFilesNotInDb(), tmp_path)
        assert not any("known.jpg" in m for m in messages)

    def test_thumbnail_caches_are_not_reported(self, temp_db, tmp_path):
        """The cache lives beside the photos; it is not a missing import."""
        cache = tmp_path / "thumbnails"
        cache.mkdir()
        (cache / "abc.jpg").write_bytes(b"x")

        messages = run(ListFilesNotInDb(), tmp_path)
        assert not any("abc.jpg" in m for m in messages)

    def test_a_photo_in_a_folder_named_like_the_cache_is_reported(
        self, temp_db, tmp_path
    ):
        """Only whole components count: 'my-thumbnails-2020' is a folder of
        photos, not the cache."""
        folder = tmp_path / "my-thumbnails-2020"
        folder.mkdir()
        (folder / "holiday.jpg").write_bytes(b"x")

        messages = run(ListFilesNotInDb(), tmp_path)
        assert any("holiday.jpg" in m for m in messages), messages


class TestListFilesOutsideDirs:
    def test_reports_an_item_stored_outside_the_configured_tree(
        self, temp_db, tmp_path
    ):
        outside = tmp_path / "elsewhere" / "stray.jpg"
        outside.parent.mkdir()
        outside.write_bytes(b"x")

        with Session(temp_db) as session:
            session.add(Item(uri=str(outside)))
            session.commit()

        messages = run(
            ListFilesOutsideDirs(),
            tmp_path,
            photos=tmp_path / "library",
            videos=tmp_path / "library",
        )
        assert any("stray.jpg" in m for m in messages)


def _can_symlink() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        try:
            (Path(scratch) / "link").symlink_to(scratch)
        except (OSError, NotImplementedError):
            return False
    return True


def _loose_item(temp_db, tmp_path, name="a.jpg"):
    source = tmp_path / "loose" / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"photo")
    with Session(temp_db) as session:
        session.add(Item(uri=str(source), date=datetime(2021, 3, 7)))
        session.commit()
    return source, tmp_path / "lib" / "2021" / "03" / "07" / name


def _ctx(tmp_path, messages=None, options=None):
    sink = messages.append if messages is not None else (lambda text: None)
    lib = tmp_path / "lib"
    return TaskContext(Scope.LIBRARY, lib, lib, sink, options=options)


class TestDestinationClaimedInTheDatabase:
    def test_a_path_another_item_records_is_not_taken(self, temp_db, tmp_path):
        """The other item's file is gone, so the disk check passes; the move
        used to go ahead and then fail to save on the unique uri."""
        source, target = _loose_item(temp_db, tmp_path)
        with Session(temp_db) as session:
            session.add(Item(uri=str(target), file_missing=True))
            session.commit()

        messages = []
        list(MoveFiles().run(_ctx(tmp_path, messages)))
        assert source.is_file(), "the file moved although it could not be saved"
        assert not target.exists()
        assert any("already records" in m for m in messages), messages
        assert str(source) in {item.uri for item in db.get_all_items()}


class TestSaveFailureAfterTheMove:
    def _failing_ctx(self, tmp_path, monkeypatch, options=None):
        ctx = _ctx(tmp_path, options=options)

        def fail(items):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(ctx, "update", fail)
        return ctx

    def test_the_file_is_moved_back(self, temp_db, tmp_path, monkeypatch):
        from tagorganizer.plugins.builtin import _move

        source, target = _loose_item(temp_db, tmp_path)
        item = db.get_all_items()[0]
        ctx = self._failing_ctx(tmp_path, monkeypatch)
        assert _move.move_item(item, target, ctx) is False
        assert source.read_bytes() == b"photo"
        assert not target.exists()
        assert item.uri == str(source)

    def test_a_copy_is_removed(self, temp_db, tmp_path, monkeypatch):
        from tagorganizer.plugins.builtin import _move

        source, target = _loose_item(temp_db, tmp_path)
        item = db.get_all_items()[0]
        ctx = self._failing_ctx(tmp_path, monkeypatch)
        assert _move.move_item(item, target, ctx, copy=True) is False
        assert source.is_file()
        assert not target.exists()


class TestCopyInsteadOfMove:
    def test_moving_is_the_default(self):
        assert MoveFiles().default_options() == {"copy": False}

    def test_a_copy_leaves_the_original_and_the_item_follows_the_copy(
        self, temp_db, tmp_path
    ):
        source, target = _loose_item(temp_db, tmp_path)
        list(MoveFiles().run(_ctx(tmp_path, options={"copy": True})))
        assert source.read_bytes() == b"photo"
        assert target.read_bytes() == b"photo"
        assert db.get_all_items()[0].uri == str(target)


class TestAlreadyInsideThroughALink:
    @pytest.mark.skipif(not _can_symlink(), reason="cannot create symlinks here")
    def test_a_library_photo_stored_through_a_symlink_stays_put(
        self, temp_db, tmp_path
    ):
        """Stored through a link, the path does not start with the library
        folder, so the database counts it as outside. Filing it would
        rearrange the user's own folders."""
        lib = tmp_path / "lib"
        photo = lib / "holiday" / "a.jpg"
        photo.parent.mkdir(parents=True)
        photo.write_bytes(b"photo")
        link = tmp_path / "link"
        link.symlink_to(lib)
        stored = link / "holiday" / "a.jpg"
        with Session(temp_db) as session:
            session.add(Item(uri=str(stored), date=datetime(2021, 3, 7)))
            session.commit()

        messages = []
        list(MoveFiles().run(_ctx(tmp_path, messages)))
        assert photo.is_file()
        assert not (lib / "2021").exists()
        assert any("already in the library" in m for m in messages), messages
