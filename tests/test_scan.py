"""What an import picks up from a folder, and what it leaves alone."""

import os

import pytest

from tagorganizer.scan import is_thumbnail_cache, media_files


def touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def names(found, root):
    return sorted(p.relative_to(root.resolve()).as_posix() for p in found)


def _can_symlink() -> bool:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as scratch:
        try:
            (Path(scratch) / "link").symlink_to(scratch)
        except (OSError, NotImplementedError):
            return False
    return True


# Windows only makes symlinks with developer mode or admin rights.
needs_symlinks = pytest.mark.skipif(
    not _can_symlink(), reason="cannot create symlinks here"
)


class TestMediaFiles:
    def test_finds_photos_and_videos_in_any_case(self, tmp_path):
        touch(tmp_path / "a.jpg")
        touch(tmp_path / "sub" / "b.JPG")
        touch(tmp_path / "sub" / "c.Mp4")
        touch(tmp_path / "notes.txt")
        assert names(media_files(tmp_path), tmp_path) == [
            "a.jpg",
            "sub/b.JPG",
            "sub/c.Mp4",
        ]

    def test_our_thumbnail_cache_is_not_imported(self, tmp_path):
        """Importing the photo folder used to add every cached PNG as a photo,
        and the next import added thumbnails of those."""
        touch(tmp_path / "a.jpg")
        touch(tmp_path / "thumbnails" / "256" / "ab" / "cdef.png")
        touch(tmp_path / "thumbnails" / "preview" / "64" / "ab" / "cdef.png")
        assert names(media_files(tmp_path), tmp_path) == ["a.jpg"]

    def test_a_folder_of_photos_called_thumbnails_is_imported(self, tmp_path):
        touch(tmp_path / "thumbnails" / "holiday.jpg")
        assert names(media_files(tmp_path), tmp_path) == ["thumbnails/holiday.jpg"]

    def test_hidden_files_and_folders_are_skipped(self, tmp_path):
        touch(tmp_path / "._a.jpg")
        touch(tmp_path / ".Trashes" / "b.jpg")
        touch(tmp_path / "c.jpg")
        assert names(media_files(tmp_path), tmp_path) == ["c.jpg"]

    def test_photo_library_bundles_are_skipped(self, tmp_path):
        touch(tmp_path / "Photos Library.photoslibrary" / "originals" / "a.heic")
        touch(tmp_path / "b.jpg")
        assert names(media_files(tmp_path), tmp_path) == ["b.jpg"]

    @needs_symlinks
    def test_paths_are_resolved_through_a_symlinked_root(self, tmp_path):
        real = tmp_path / "real"
        touch(real / "a.jpg")
        link = tmp_path / "link"
        link.symlink_to(real)
        assert media_files(link) == [(real / "a.jpg").resolve()]

    @needs_symlinks
    def test_a_symlinked_file_is_stored_as_the_file_it_names(self, tmp_path):
        target = touch(tmp_path / "elsewhere" / "a.jpg")
        (tmp_path / "in").mkdir()
        (tmp_path / "in" / "a.jpg").symlink_to(target)
        assert media_files(tmp_path / "in") == [target.resolve()]

    @needs_symlinks
    def test_a_folder_link_loop_does_not_hang(self, tmp_path):
        touch(tmp_path / "a.jpg")
        (tmp_path / "loop").symlink_to(tmp_path)
        assert names(media_files(tmp_path), tmp_path) == ["a.jpg"]

    @pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs chmod")
    def test_an_unreadable_folder_does_not_stop_the_import(self, tmp_path):
        locked = tmp_path / "locked"
        touch(locked / "a.jpg")
        touch(tmp_path / "b.jpg")
        locked.chmod(0)
        try:
            assert names(media_files(tmp_path), tmp_path) == ["b.jpg"]
        finally:
            locked.chmod(0o755)


class TestIsThumbnailCache:
    def test_recognises_the_cache_layout(self, tmp_path):
        touch(tmp_path / "thumbnails" / "128" / "ab" / "c.png")
        assert is_thumbnail_cache(tmp_path / "thumbnails")

    def test_a_folder_with_photos_in_it_is_not_the_cache(self, tmp_path):
        touch(tmp_path / "thumbnails" / "128" / "ab" / "c.png")
        touch(tmp_path / "thumbnails" / "mine.jpg")
        assert not is_thumbnail_cache(tmp_path / "thumbnails")
