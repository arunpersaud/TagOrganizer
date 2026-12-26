"""Local copies of the database: before every upgrade, and daily on open."""

from datetime import datetime, timedelta
import sqlite3

import pytest

from tagorganizer import backup


def make_db(path, rows=("a",)):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE t (name TEXT)")
        connection.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
    return path


def names_in(path):
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("SELECT name FROM t")]


NOON = datetime(2026, 12, 26, 12, 0, 0)


class TestMakeBackup:
    def test_the_copy_holds_the_data(self, tmp_path):
        db_file = make_db(tmp_path / "default.db", ["a", "b"])
        made = backup.make_backup(db_file, now=NOON)
        assert made.parent == tmp_path / "backups"
        assert names_in(made) == ["a", "b"]

    def test_a_copy_taken_while_a_write_is_open_is_consistent(self, tmp_path):
        """A byte copy mid-transaction can catch half a write; the backup API
        copies the last committed state."""
        db_file = make_db(tmp_path / "default.db", ["a"])
        writer = sqlite3.connect(db_file)
        try:
            writer.execute("INSERT INTO t VALUES ('uncommitted')")
            made = backup.make_backup(db_file, now=NOON)
        finally:
            writer.rollback()
            writer.close()
        assert names_in(made) == ["a"]

    def test_two_backups_in_one_second_do_not_overwrite(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        first = backup.make_backup(db_file, now=NOON)
        second = backup.make_backup(db_file, now=NOON)
        assert first != second
        assert first.exists() and second.exists()

    def test_a_missing_database_is_an_error_not_an_empty_backup(self, tmp_path):
        with pytest.raises(sqlite3.Error):
            backup.make_backup(tmp_path / "gone.db", now=NOON)
        assert not (tmp_path / "gone.db").exists()
        assert list((tmp_path / "backups").iterdir()) == []


class TestPrune:
    def test_only_the_newest_are_kept(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        made = [
            backup.make_backup(db_file, now=NOON + timedelta(days=i)) for i in range(5)
        ]
        removed = backup.prune(db_file, keep=3)
        assert sorted(removed) == sorted(made[:2])
        assert [p for _, p in backup.backups_of(db_file)] == made[:1:-1]

    def test_another_databases_backups_are_left_alone(self, tmp_path):
        """default.db and default2.db can share a folder; the prefix must not
        make one prune the other's copies."""
        mine = make_db(tmp_path / "default.db")
        other = make_db(tmp_path / "default2.db")
        theirs = backup.make_backup(other, now=NOON)
        for i in range(3):
            backup.make_backup(mine, now=NOON + timedelta(days=i))
        backup.prune(mine, keep=1)
        assert theirs.exists()


class TestBackupOnOpen:
    def test_a_first_open_is_backed_up(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        assert backup.backup_on_open(db_file, upgrading=False, now=NOON)

    def test_a_second_open_the_same_day_is_not(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        backup.backup_on_open(db_file, upgrading=False, now=NOON)
        later = NOON + timedelta(hours=5)
        assert backup.backup_on_open(db_file, upgrading=False, now=later) is None

    def test_a_day_later_it_is_again(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        backup.backup_on_open(db_file, upgrading=False, now=NOON)
        later = NOON + timedelta(days=1)
        assert backup.backup_on_open(db_file, upgrading=False, now=later)

    def test_an_upgrade_is_always_backed_up(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        backup.backup_on_open(db_file, upgrading=False, now=NOON)
        made = backup.backup_on_open(
            db_file, upgrading=True, now=NOON + timedelta(minutes=1)
        )
        assert made is not None and "before-upgrade" in made.name

    def test_old_backups_are_pruned(self, tmp_path):
        db_file = make_db(tmp_path / "default.db")
        for i in range(5):
            backup.backup_on_open(
                db_file, upgrading=False, now=NOON + timedelta(days=i), keep=2
            )
        assert len(backup.backups_of(db_file)) == 2

    def test_a_failed_backup_before_an_upgrade_stops_the_upgrade(
        self, tmp_path, monkeypatch
    ):
        db_file = make_db(tmp_path / "default.db")

        def fail(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(backup, "make_backup", fail)
        with pytest.raises(backup.BackupError):
            backup.backup_on_open(db_file, upgrading=True, now=NOON)

    def test_a_failed_daily_backup_still_opens(self, tmp_path, monkeypatch):
        db_file = make_db(tmp_path / "default.db")

        def fail(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(backup, "make_backup", fail)
        assert backup.backup_on_open(db_file, upgrading=False, now=NOON) is None
