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

What an AI assistant may read and change, with no Qt in sight.

The MCP server (ai_server.py) is a thin wrapper over these functions, so the
rules live here and are tested directly. Every function that changes the
library records an AiAction row in the same transaction, holding what the
change replaced, and undo() puts that back.

Nothing here writes, moves or deletes a file. The only change that reaches
outside the database is import_derived, and that only reads: it adds files an
assistant made from existing photos, from a folder set aside for them.

Errors meant for the assistant are raised as ValueError, with a message that
says what to do instead.
"""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
import sqlalchemy as sa
from sqlmodel import Session, delete, func, select

from . import config, db
from .models import AiAction, Item, ItemParentLink, ItemTagLink, Roll, Tag
from .widgets.tag_bar import Condition, Filters, is_reserved_name

# A page of query results. Large enough to be useful, small enough that an
# assistant does not swallow a whole library by accident.
MAX_PAGE = 500


class ItemQuery(BaseModel):
    """Which photos and videos to find. Every field given must hold."""

    tags_all: list[str] = Field(
        default_factory=list,
        description="Must carry every one of these tags (a tag matches its "
        "subtags too). An import label like '2024-04-15:3' matches that import.",
    )
    tags_any: list[str] = Field(
        default_factory=list, description="Must carry at least one of these tags."
    )
    tags_none: list[str] = Field(
        default_factory=list, description="Must carry none of these tags."
    )
    start: datetime | date | None = Field(
        default=None, description="Taken at or after this (local time)."
    )
    end: datetime | date | None = Field(
        default=None, description="Taken before this (local time, exclusive)."
    )
    south: float | None = Field(default=None, description="Minimum latitude.")
    north: float | None = Field(default=None, description="Maximum latitude.")
    west: float | None = Field(default=None, description="Minimum longitude.")
    east: float | None = Field(default=None, description="Maximum longitude.")
    media: Literal["photo", "video"] | None = None
    min_faces: int | None = Field(
        default=None,
        description="At least this many faces found. Only photos the face "
        "detection task has run over have a count.",
    )
    max_faces: int | None = None
    camera: str | None = Field(
        default=None, description="Camera name contains this (any case)."
    )
    path_contains: str | None = Field(
        default=None, description="File path contains this (any case)."
    )
    no_date: bool = False
    no_location: bool = False
    duplicates: bool = Field(
        default=False, description="Byte-identical copies of another item."
    )
    missing_file: bool = Field(
        default=False, description="File was gone when last checked."
    )
    unnamed_faces: bool = Field(
        default=False, description="Has faces but no tag from the People tree."
    )
    ids: list[int] | None = Field(
        default=None, description="Only these item ids (an empty list finds nothing)."
    )


def _as_datetime(value: datetime | date | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        if value is not None and value.tzinfo is not None:
            raise ValueError(
                "give times as local time without a time zone: the library "
                "stores the time the camera showed"
            )
        return value
    return datetime(value.year, value.month, value.day)


def _filters(query: ItemQuery, people_tag: str) -> Filters:
    """The part of a query the tag bar's Filters can already express."""
    for name in query.tags_all + query.tags_any + query.tags_none:
        if not name.strip():
            raise ValueError("a tag name in the query is empty")
    groups = [[Condition("tag", name) for name in query.tags_any]]
    return Filters(
        tags=list(query.tags_all) or None,
        start_date=_as_datetime(query.start),
        end_date=_as_datetime(query.end),
        min_latitude=query.south,
        max_latitude=query.north,
        min_longitude=query.west,
        max_longitude=query.east,
        no_time=query.no_date,
        no_gps=query.no_location,
        duplicates=query.duplicates,
        missing_file=query.missing_file,
        unnamed_faces=query.unnamed_faces,
        people_tag=people_tag,
        item_ids=query.ids,
        groups=[g for g in groups if g],
    )


def _where(statement, query: ItemQuery, session: Session, people_tag: str):
    statement = db.filter_query(statement, _filters(query, people_tag), session)
    for name in query.tags_none:
        statement = statement.where(sa.not_(db._tag_expression(name)))
    if query.media:
        statement = statement.where(Item.media == query.media)
    if query.min_faces is not None:
        statement = statement.where(Item.face_count >= query.min_faces)
    if query.max_faces is not None:
        statement = statement.where(Item.face_count <= query.max_faces)
    if query.camera:
        statement = statement.where(
            func.lower(Item.camera).contains(query.camera.lower())
        )
    if query.path_contains:
        statement = statement.where(
            func.lower(Item.uri).contains(query.path_contains.lower())
        )
    return statement


def _tag_names(session: Session, item_ids: list[int]) -> dict[int, list[str]]:
    names: dict[int, list[str]] = {i: [] for i in item_ids}
    for chunk in db.chunk_ids(item_ids):
        rows = session.exec(
            select(ItemTagLink.item_id, Tag.name)
            .join(Tag, Tag.id == ItemTagLink.tag_id)
            .where(ItemTagLink.item_id.in_(chunk))
            .order_by(Tag.name)
        ).all()
        for item_id, name in rows:
            names[item_id].append(name)
    return names


def _roll_labels(session: Session, roll_ids) -> dict[int, str]:
    roll_ids = [r for r in set(roll_ids) if r is not None]
    if not roll_ids:
        return {}
    rolls = session.exec(select(Roll).where(Roll.id.in_(roll_ids))).all()
    return {roll.id: roll.name for roll in rolls}


def _describe(items: list[Item], session: Session) -> list[dict]:
    ids = [item.id for item in items]
    tags = _tag_names(session, ids)
    rolls = _roll_labels(session, [item.roll_id for item in items])
    return [
        {
            "id": item.id,
            "path": item.uri,
            "date": item.date.isoformat(sep=" ") if item.date else None,
            "latitude": item.latitude,
            "longitude": item.longitude,
            "camera": item.camera,
            "media": item.media,
            "faces": item.face_count,
            "import": rolls.get(item.roll_id),
            "tags": tags[item.id],
        }
        for item in items
    ]


# ---------------------------------------------------------------- reading


def library_summary(people_tag: str = "People") -> dict:
    with db.new_session() as session:
        total = session.exec(select(func.count(Item.id))).one()
        kinds = dict(
            session.exec(
                select(Item.media, func.count(Item.id)).group_by(Item.media)
            ).all()
        )
        first, last = session.exec(
            select(func.min(Item.date), func.max(Item.date))
        ).one()
        no_date = session.exec(
            select(func.count(Item.id)).where(Item.date == sa.null())
        ).one()
        no_location = session.exec(
            select(func.count(Item.id)).where(Item.latitude == sa.null())
        ).one()
        tags = session.exec(select(func.count(Tag.id))).one()
    return {
        "items": total,
        "photos": kinds.get("photo", 0),
        "videos": kinds.get("video", 0),
        "first_date": first.isoformat(sep=" ") if first else None,
        "last_date": last.isoformat(sep=" ") if last else None,
        "without_date": no_date,
        "without_location": no_location,
        "tags": tags,
        "imports": len(db.get_rolls()),
        "people_tag": people_tag,
    }


def list_tags() -> list[dict]:
    """Every tag as its full path, with how many items carry it directly."""
    with db.new_session() as session:
        tags = {t.id: t for t in session.exec(select(Tag)).all()}
        counts = dict(
            session.exec(
                select(ItemTagLink.tag_id, func.count()).group_by(ItemTagLink.tag_id)
            ).all()
        )

    def path(tag):
        names, seen = [], set()
        while tag is not None and tag.id not in seen:
            seen.add(tag.id)
            names.append(tag.name)
            tag = tags.get(tag.parent_id)
        return "/".join(reversed(names))

    return sorted(
        (
            {"name": t.name, "path": path(t), "items": counts.get(t.id, 0)}
            for t in tags.values()
        ),
        key=lambda entry: entry["path"].casefold(),
    )


def list_imports() -> list[dict]:
    return [
        {"label": label, "items": count, "source": source}
        for label, count, source in db.get_rolls()
    ]


def query_items(
    query: ItemQuery, limit: int = 100, offset: int = 0, people_tag: str = "People"
) -> dict:
    """A page of matching items, oldest first, and how many match in all."""
    limit = max(1, min(limit, MAX_PAGE))
    with db.new_session() as session:
        total = session.exec(
            _where(select(func.count(Item.id)), query, session, people_tag)
        ).one()
        items = session.exec(
            _where(select(Item), query, session, people_tag)
            .order_by(Item.date.is_(None), Item.date, Item.id)
            .offset(max(offset, 0))
            .limit(limit)
        ).all()
        return {"total": total, "offset": offset, "items": _describe(items, session)}


def find_ids(query: ItemQuery, people_tag: str = "People") -> list[int]:
    """Every matching id, for selecting or changing a whole set at once."""
    with db.new_session() as session:
        return list(
            session.exec(
                _where(select(Item.id), query, session, people_tag).order_by(Item.id)
            ).all()
        )


def get_item(item_id: int) -> dict:
    with db.new_session() as session:
        item = session.get(Item, item_id)
        if item is None:
            raise ValueError(f"there is no item {item_id}")
        (described,) = _describe([item], session)
    described["file_exists"] = Path(item.uri).exists()
    described["derived_from"] = db.get_parent_ids(item_id)
    described["derived"] = db.get_child_ids(item_id)
    return described


def item_paths(item_ids: list[int]) -> dict[int, str]:
    return {item.id: item.uri for item in db.get_items_by_ids(item_ids)}


# ---------------------------------------------------------------- changing


def _existing_ids(session: Session, item_ids) -> list[int]:
    wanted = list(dict.fromkeys(item_ids))
    found = set()
    for chunk in db.chunk_ids(wanted):
        found.update(session.exec(select(Item.id).where(Item.id.in_(chunk))).all())
    missing = [i for i in wanted if i not in found]
    if missing:
        shown = ", ".join(map(str, missing[:10]))
        raise ValueError(
            f"no such item(s): {shown}{'...' if len(missing) > 10 else ''}"
        )
    return wanted


def _log(session: Session, tool: str, summary: str, undo: dict) -> int:
    action = AiAction(
        time=datetime.now(), tool=tool, summary=summary, undo=json.dumps(undo)
    )
    session.add(action)
    session.flush()
    return action.id


def _find_tag(session: Session, name: str) -> Tag | None:
    return session.exec(
        select(Tag).where(func.lower(Tag.name) == name.strip().lower())
    ).first()


def _links(session: Session, item_ids, tag_ids) -> set[tuple[int, int]]:
    found = set()
    for chunk in db.chunk_ids(item_ids, size=db._LINK_CHUNK):
        found.update(
            tuple(row)
            for row in session.exec(
                select(ItemTagLink.item_id, ItemTagLink.tag_id).where(
                    ItemTagLink.item_id.in_(chunk), ItemTagLink.tag_id.in_(tag_ids)
                )
            ).all()
        )
    return found


def add_tags(item_ids: list[int], tags: list[str], note: str = "") -> dict:
    """Tag items, creating tags that do not exist yet."""
    names = [t.strip() for t in tags if t.strip()]
    if not names:
        raise ValueError("no tag names given")
    for name in names:
        if is_reserved_name(name):
            raise ValueError(f"{name!r} is a built-in filter name, not a tag")
    with db.new_session() as session:
        ids = _existing_ids(session, item_ids)
        tag_ids, created = [], []
        for name in names:
            tag = _find_tag(session, name)
            if tag is None:
                tag = Tag(name=name)
                session.add(tag)
                session.flush()
                created.append(tag.id)
            tag_ids.append(tag.id)
        tag_ids = list(dict.fromkeys(tag_ids))

        have = _links(session, ids, tag_ids)
        added = [(i, t) for i in ids for t in tag_ids if (i, t) not in have]
        if added:
            session.execute(
                sa.insert(ItemTagLink),
                [{"item_id": i, "tag_id": t} for i, t in added],
            )
        summary = f"tagged {len(ids)} item(s) with {', '.join(names)}"
        action = _log(
            session,
            "add_tags",
            _with_note(summary, note),
            {"links": added, "created_tags": created},
        )
        session.commit()
    return {"action": action, "links_added": len(added), "tags_created": len(created)}


def remove_tags(item_ids: list[int], tags: list[str], note: str = "") -> dict:
    """Take tags off items. Only the tag itself, not its subtags."""
    with db.new_session() as session:
        ids = _existing_ids(session, item_ids)
        tag_ids = []
        for name in tags:
            tag = _find_tag(session, name)
            if tag is None:
                raise ValueError(f"there is no tag {name!r}")
            tag_ids.append(tag.id)
        removed = sorted(tuple(link) for link in _links(session, ids, tag_ids))
        for chunk in db.chunk_ids(ids, size=db._LINK_CHUNK):
            session.exec(
                delete(ItemTagLink).where(
                    ItemTagLink.item_id.in_(chunk), ItemTagLink.tag_id.in_(tag_ids)
                )
            )
        summary = f"removed {', '.join(tags)} from {len(ids)} item(s)"
        action = _log(
            session, "remove_tags", _with_note(summary, note), {"links": removed}
        )
        session.commit()
    return {"action": action, "links_removed": len(removed)}


def _with_note(summary: str, note: str) -> str:
    return f"{summary} - {note.strip()}" if note.strip() else summary


def _columns(session: Session, ids, *columns) -> list[tuple]:
    rows = []
    for chunk in db.chunk_ids(ids):
        rows.extend(
            session.exec(select(Item.id, *columns).where(Item.id.in_(chunk))).all()
        )
    return rows


def set_date(item_ids: list[int], when: datetime, note: str = "") -> dict:
    """Give items a date. Only the library changes, never the files."""
    when = _as_datetime(when)
    with db.new_session() as session:
        ids = _existing_ids(session, item_ids)
        old = [
            [i, d.isoformat() if d else None]
            for i, d in _columns(session, ids, Item.date)
        ]
        for chunk in db.chunk_ids(ids):
            session.execute(sa.update(Item).where(Item.id.in_(chunk)).values(date=when))
        summary = f"set the date of {len(ids)} item(s) to {when:%Y-%m-%d %H:%M:%S}"
        action = _log(
            session,
            "set_date",
            _with_note(summary, note),
            {"old": old, "new": when.isoformat()},
        )
        session.commit()
    return {"action": action, "changed": len(ids)}


def shift_dates(item_ids: list[int], seconds: float, note: str = "") -> dict:
    """Move items' dates by the same amount, e.g. to fix a camera clock."""
    delta = timedelta(seconds=seconds)
    with db.new_session() as session:
        ids = _existing_ids(session, item_ids)
        rows = [(i, d) for i, d in _columns(session, ids, Item.date) if d is not None]
        old = [[i, d.isoformat()] for i, d in rows]
        new = {i: (d + delta) for i, d in rows}
        if new:
            session.execute(
                sa.update(Item.__table__)
                .where(Item.__table__.c.id == sa.bindparam("item_id"))
                .values(date=sa.bindparam("new_date")),
                [{"item_id": i, "new_date": d} for i, d in new.items()],
            )
        summary = f"shifted the date of {len(rows)} item(s) by {delta}"
        action = _log(
            session,
            "shift_dates",
            _with_note(summary, note),
            {"old": old, "new_each": {str(i): d.isoformat() for i, d in new.items()}},
        )
        session.commit()
    return {
        "action": action,
        "changed": len(rows),
        "without_date": len(ids) - len(rows),
    }


def set_location(
    item_ids: list[int], latitude: float, longitude: float, note: str = ""
) -> dict:
    """Give items a location. Only the library changes, never the files."""
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("latitude must be within ±90 and longitude within ±180")
    with db.new_session() as session:
        ids = _existing_ids(session, item_ids)
        old = [
            list(row) for row in _columns(session, ids, Item.latitude, Item.longitude)
        ]
        for chunk in db.chunk_ids(ids):
            session.execute(
                sa.update(Item)
                .where(Item.id.in_(chunk))
                .values(latitude=latitude, longitude=longitude)
            )
        summary = (
            f"set the location of {len(ids)} item(s) to {latitude:.5f}, {longitude:.5f}"
        )
        action = _log(
            session,
            "set_location",
            _with_note(summary, note),
            {"old": old, "new": [latitude, longitude]},
        )
        session.commit()
    return {"action": action, "changed": len(ids)}


def mark_derived(item_id: int, parent_ids: list[int], note: str = "") -> dict:
    """Record that one item was made from others. Existing lineage is kept."""
    with db.new_session() as session:
        _existing_ids(session, [item_id, *parent_ids])
        added = _add_parents(session, item_id, parent_ids)
        summary = f"marked item {item_id} as made from {len(parent_ids)} item(s)"
        action = _log(
            session, "mark_derived", _with_note(summary, note), {"parents": added}
        )
        session.commit()
    return {"action": action, "links_added": len(added)}


def _add_parents(session: Session, child_id: int, parent_ids) -> list[list[int]]:
    have = set(
        session.exec(
            select(ItemParentLink.parent_id).where(ItemParentLink.child_id == child_id)
        ).all()
    )
    added = []
    for parent_id in dict.fromkeys(parent_ids):
        if parent_id == child_id or child_id in db._ancestor_ids(session, parent_id):
            raise ValueError(
                f"item {child_id} cannot be made from {parent_id}: "
                "it would become its own ancestor"
            )
        if parent_id not in have:
            session.add(ItemParentLink(child_id=child_id, parent_id=parent_id))
            added.append([child_id, parent_id])
    session.flush()
    return added


def derived_folder(photos: Path) -> Path:
    """Where an assistant puts files it made, for import_derived to take in."""
    return Path(photos) / "derived"


def import_derived(
    paths: list[str],
    output_dir: Path,
    parent_ids: list[int] | None = None,
    tags: list[str] | None = None,
    note: str = "",
) -> dict:
    """Add files an assistant made from existing items, as one new import.

    Only files inside output_dir are taken, so an assistant cannot add (and
    later have undone) anything else on disk. Each one may be linked to the
    items it was made from and tagged. A path already in the library is
    refused rather than updated: an original is never replaced.
    """
    output_dir = Path(output_dir).resolve()
    files = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_relative_to(output_dir):
            raise ValueError(f"{raw} is not inside {output_dir}; put new files there")
        if not path.is_file():
            raise ValueError(f"{raw} is not a file")
        if config.media_kind(path) is None:
            raise ValueError(f"{raw} is not a photo or video type the library takes")
        files.append(str(path))
    if not files:
        raise ValueError("no files given")
    files = list(dict.fromkeys(files))

    with db.new_session() as session:
        known = set()
        for chunk in db.chunk_ids(files):
            known.update(
                session.exec(select(Item.uri).where(Item.uri.in_(chunk))).all()
            )
        if known:
            raise ValueError(f"already in the library: {sorted(known)[0]}")
        if parent_ids:
            _existing_ids(session, parent_ids)

        roll = db.new_roll(
            session, source=f"AI: {note.strip()}" if note.strip() else "AI"
        )
        items = [
            Item(uri=f, roll_id=roll.id, media=config.media_kind(f)) for f in files
        ]
        session.add_all(items)
        session.flush()
        ids = [item.id for item in items]
        parents = []
        for item_id in ids:
            parents.extend(_add_parents(session, item_id, parent_ids or []))
        label = roll.name
        action = _log(
            session,
            "import_derived",
            _with_note(f"added {len(ids)} new file(s) as import {label}", note),
            {"items": ids, "roll": roll.id},
        )
        session.commit()

    result = {"action": action, "ids": ids, "import": label}
    if tags:
        # A second logged action: undoing the import takes the tag links with
        # the items anyway, and tags can be undone on their own.
        result["tagging"] = add_tags(ids, tags, note)["action"]
    return result


# ---------------------------------------------------------------- log, undo


def list_actions(limit: int = 50) -> list[dict]:
    with db.new_session() as session:
        actions = session.exec(
            select(AiAction).order_by(AiAction.id.desc()).limit(limit)
        ).all()
        return [
            {
                "id": a.id,
                "time": a.time.isoformat(sep=" ", timespec="seconds"),
                "tool": a.tool,
                "summary": a.summary,
                "undone": a.undone,
            }
            for a in actions
        ]


def undo(action_id: int) -> str:
    """Put back what one logged change replaced; returns what was done.

    Only values the change itself set are put back: a date edited again
    afterwards, by hand or by a later change, is left alone and counted as
    skipped rather than silently overwritten.
    """
    with db.new_session() as session:
        action = session.get(AiAction, action_id)
        if action is None:
            raise ValueError(f"there is no logged change {action_id}")
        if action.undone:
            raise ValueError(f"change {action_id} was already undone")
        tool = action.tool
        message = _UNDO[tool](session, json.loads(action.undo))
        action.undone = True
        session.add(action)
        session.commit()
    return f"undid change {action_id} ({tool}): {message}"


def _undo_links_added(session: Session, payload: dict) -> str:
    links = payload["links"]
    for i, t in links:
        session.exec(
            delete(ItemTagLink).where(ItemTagLink.item_id == i, ItemTagLink.tag_id == t)
        )
    session.flush()
    dropped = 0
    for tag_id in payload.get("created_tags", []):
        in_use = session.exec(
            select(func.count())
            .select_from(ItemTagLink)
            .where(ItemTagLink.tag_id == tag_id)
        ).one()
        children = session.exec(
            select(func.count()).select_from(Tag).where(Tag.parent_id == tag_id)
        ).one()
        tag = session.get(Tag, tag_id)
        if tag is not None and not in_use and not children:
            session.delete(tag)
            dropped += 1
    return f"removed {len(links)} tag link(s), {dropped} new tag(s)"


def _undo_links_removed(session: Session, payload: dict) -> str:
    links = [tuple(link) for link in payload["links"]]
    item_ids = {i for i, _ in links}
    tag_ids = {t for _, t in links}
    items = set(_existing_only(session, Item, item_ids))
    tags = set(_existing_only(session, Tag, tag_ids))
    have = _links(session, list(items), list(tags)) if items and tags else set()
    back = [(i, t) for i, t in links if i in items and t in tags and (i, t) not in have]
    if back:
        session.execute(
            sa.insert(ItemTagLink), [{"item_id": i, "tag_id": t} for i, t in back]
        )
    return f"put back {len(back)} of {len(links)} tag link(s)"


def _existing_only(session: Session, model, ids) -> list[int]:
    found = []
    for chunk in db.chunk_ids(list(ids)):
        found.extend(session.exec(select(model.id).where(model.id.in_(chunk))).all())
    return found


def _undo_dates(session: Session, payload: dict) -> str:
    old = {i: (datetime.fromisoformat(d) if d else None) for i, d in payload["old"]}
    if "new_each" in payload:
        expected = {
            int(i): datetime.fromisoformat(d) for i, d in payload["new_each"].items()
        }
    else:
        new = datetime.fromisoformat(payload["new"])
        expected = {i: new for i in old}
    current = dict(_columns(session, list(old), Item.date))
    restore = [i for i in old if i in current and current[i] == expected.get(i)]
    if restore:
        session.execute(
            sa.update(Item.__table__)
            .where(Item.__table__.c.id == sa.bindparam("item_id"))
            .values(date=sa.bindparam("old_date")),
            [{"item_id": i, "old_date": old[i]} for i in restore],
        )
    return _restored(len(restore), len(old))


def _undo_location(session: Session, payload: dict) -> str:
    new = tuple(payload["new"])
    old = {i: (lat, lon) for i, lat, lon in payload["old"]}
    current = {
        i: (lat, lon)
        for i, lat, lon in _columns(session, list(old), Item.latitude, Item.longitude)
    }
    restore = [i for i in old if current.get(i) == new]
    if restore:
        table = Item.__table__
        session.execute(
            sa.update(table)
            .where(table.c.id == sa.bindparam("item_id"))
            .values(latitude=sa.bindparam("lat"), longitude=sa.bindparam("lon")),
            [{"item_id": i, "lat": old[i][0], "lon": old[i][1]} for i in restore],
        )
    return _restored(len(restore), len(old))


def _restored(done: int, total: int) -> str:
    skipped = total - done
    text = f"restored {done} item(s)"
    if skipped:
        text += f", left {skipped} alone (changed again since, or gone)"
    return text


def _undo_parents(session: Session, payload: dict) -> str:
    for child, parent in payload["parents"]:
        session.exec(
            delete(ItemParentLink).where(
                ItemParentLink.child_id == child, ItemParentLink.parent_id == parent
            )
        )
    return f"removed {len(payload['parents'])} lineage link(s)"


def _undo_import(session: Session, payload: dict) -> str:
    ids = _existing_only(session, Item, payload["items"])
    for chunk in db.chunk_ids(ids):
        session.exec(delete(ItemTagLink).where(ItemTagLink.item_id.in_(chunk)))
        session.exec(delete(ItemParentLink).where(ItemParentLink.child_id.in_(chunk)))
        session.exec(delete(ItemParentLink).where(ItemParentLink.parent_id.in_(chunk)))
        session.exec(delete(Item).where(Item.id.in_(chunk)))
    remaining = session.exec(
        select(func.count()).select_from(Item).where(Item.roll_id == payload["roll"])
    ).one()
    roll = session.get(Roll, payload["roll"])
    if roll is not None and not remaining:
        session.delete(roll)
    return f"took {len(ids)} item(s) out of the library; the files stay on disk"


_UNDO = {
    "add_tags": _undo_links_added,
    "remove_tags": _undo_links_removed,
    "set_date": _undo_dates,
    "shift_dates": _undo_dates,
    "set_location": _undo_location,
    "mark_derived": _undo_parents,
    "import_derived": _undo_import,
}
