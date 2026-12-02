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

Local MCP access, so an AI assistant such as Claude Code can work with the
running program.

The server listens on 127.0.0.1 only and wants a bearer token on every
request. It is off at every start; the status-bar button turns it on, as
read-only or read-write.

Threading is the load-bearing part. The HTTP server runs in a thread of its
own, and MCP runs each tool call in a worker thread - but the database may
only be used from the GUI thread (and the one task worker). So every tool
hands its work to a dispatcher, which runs it on the GUI thread and waits for
the answer. The tools themselves only translate arguments; the rules are in
ai_api.
"""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hmac
import logging
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable, Literal, Protocol

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

from . import ai_api, config
from .ai_api import ItemQuery

logger = logging.getLogger(__name__)

SERVER_NAME = "tagorganizer"
# How long a tool call may wait for the GUI thread. A modal dialog blocks the
# queue, so a call can wait until the user closes it.
CALL_TIMEOUT = 300
MAX_THUMBNAILS = 12

INSTRUCTIONS = """\
TagOrganizer is a photo and video library manager; this server talks to the
copy the user has open. Items have an id, a file path, a date (local camera
time), a location, a face count and tags. Tags form a tree; asking for a tag
includes its subtags. Each import is a group labelled 'YYYY-MM-DD:N', which
works wherever a tag name does.

Find items with query_items (a page plus the total) or find_ids (all ids).
Look at photos with get_thumbnails. Show results to the user with
set_selection; get_selection reads what they picked.

Changes (tags, dates, locations, lineage, new derived files) only touch the
library database, never the files, and need read-write access. Each one is
logged and can be undone (list_changes, undo_change). Give every change a
short note saying why. To process photos with a script: read the paths, write
the results into the derived folder (see library_summary), never over an
original, then call import_derived.
"""


class Access(Enum):
    OFF = "off"
    READ = "read-only"
    WRITE = "read-write"


class Gui(Protocol):
    """What the tools need from the window. MainWindow provides it."""

    photos: Path
    people_tag: str

    def selection(self) -> list[int]: ...
    def set_selection(self, ids: list[int], mode: str) -> int: ...
    def show_selection(self) -> None: ...
    def current_filter(self) -> str: ...
    def thumbnail(self, item_id: int, size: int) -> bytes | None: ...
    def data_changed(self, new_ids: list[int] | None = None) -> None: ...


# ----------------------------------------------------------------- token


def token_path(config_file: Path) -> Path:
    return Path(config_file).parent / "ai-token"


def load_token(path: Path) -> str:
    """The stored token, made on first use.

    Kept across runs so the assistant has to be told about the server only
    once. It is only a key: whether anyone may connect is decided by the
    access level, which is off at every start.
    """
    try:
        token = path.read_text().strip()
        if token:
            return token
    except FileNotFoundError:
        pass
    return reset_token(path)


def reset_token(path: Path) -> str:
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Created private rather than chmod-ed after: the token is never readable
    # by anyone else, not even for a moment.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")
    os.chmod(path, 0o600)
    return token


def connect_command(port: int, token: str) -> str:
    return (
        f"claude mcp add --transport http {SERVER_NAME} "
        f"http://127.0.0.1:{port}/mcp "
        f'--header "Authorization: Bearer {token}"'
    )


# ----------------------------------------------------------------- tools


@dataclass
class Service:
    """Everything a tool call needs: the window, the access level, the thread."""

    gui: Gui
    access: Callable[[], Access]
    # Runs a function on the GUI thread and returns its result. Tests pass
    # one that just calls it.
    dispatch: Callable[[Callable[[], Any]], Any]

    def run(self, fn: Callable[[], Any], write: bool = False) -> Any:
        def guarded():
            # Checked on the GUI thread, at the moment of the call: the user
            # may have turned access down since the request arrived.
            level = self.access()
            if level is Access.OFF:
                raise ToolError("AI access has been turned off in TagOrganizer")
            if write and level is not Access.WRITE:
                raise ToolError(
                    "TagOrganizer allows reading only. Ask the user to switch "
                    "AI access to read-write (the AI button in the status bar)."
                )
            try:
                return fn()
            except ValueError as error:
                raise ToolError(str(error)) from error

        return self.dispatch(guarded)

    def targets(
        self, ids: list[int] | None, query: ItemQuery | None, selection: bool
    ) -> list[int]:
        """The items a change is for: given ids, a query, or the selection."""
        given = sum(x is not None and x is not False for x in (ids, query, selection))
        if given != 1:
            raise ValueError("give exactly one of ids, query or selection=true")
        if ids is not None:
            return list(ids)
        if query is not None:
            return ai_api.find_ids(query, self.gui.people_tag)
        return self.gui.selection()

    def changed(self, fn: Callable[[], dict], new_ids=None) -> dict:
        result = fn()
        self.gui.data_changed(result.get("ids") if new_ids else None)
        return result


def build_server(service: Service) -> MCPServer:
    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)
    run, gui = service.run, service.gui

    def derived_folder() -> Path:
        return ai_api.derived_folder(gui.photos)

    # ---- reading

    @server.tool()
    def library_summary() -> dict:
        """Counts, date span and settings of the library the user has open."""

        def work():
            summary = ai_api.library_summary(gui.people_tag)
            summary["derived_folder"] = str(derived_folder())
            summary["access"] = service.access().value
            return summary

        return run(work)

    @server.tool()
    def list_tags() -> list[dict]:
        """Every tag with its full path in the tree and how many items carry it."""
        return run(ai_api.list_tags)

    @server.tool()
    def list_imports() -> list[dict]:
        """Every import (roll), newest first: label, item count and source."""
        return run(ai_api.list_imports)

    @server.tool()
    def query_items(
        query: ItemQuery, limit: int = 100, offset: int = 0, in_selection: bool = False
    ) -> dict:
        """A page of items matching the query, oldest first, with the total count.

        in_selection limits the search to what the user has selected.
        """

        def work():
            q = _within_selection(query, in_selection, gui)
            return ai_api.query_items(q, limit, offset, gui.people_tag)

        return run(work)

    @server.tool()
    def find_ids(query: ItemQuery, in_selection: bool = False) -> list[int]:
        """Every id matching the query (no details), e.g. to select or tag them."""
        return run(
            lambda: ai_api.find_ids(
                _within_selection(query, in_selection, gui), gui.people_tag
            )
        )

    @server.tool()
    def get_item(item_id: int) -> dict:
        """Everything known about one item: path, date, place, tags, lineage."""
        return run(lambda: ai_api.get_item(item_id))

    @server.tool(structured_output=False)
    def get_thumbnails(item_ids: list[int], size: int = 384) -> list:
        """Small JPEG previews of up to 12 items, to look at what is in them."""
        if len(item_ids) > MAX_THUMBNAILS:
            raise ToolError(f"at most {MAX_THUMBNAILS} thumbnails per call")
        size = max(64, min(size, 1024))

        def work():
            content: list = []
            for item_id in item_ids:
                data = gui.thumbnail(item_id, size)
                content.append(f"item {item_id}" + ("" if data else ": no preview"))
                if data:
                    content.append(Image(data=data, format="jpeg"))
            return content

        return run(work)

    @server.tool()
    def get_selection() -> list[int]:
        """The ids of the items the user has selected."""
        return run(gui.selection)

    @server.tool()
    def get_current_view() -> str:
        """The filters the user's window shows at the moment, in words."""
        return run(gui.current_filter)

    @server.tool()
    def set_selection(
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        mode: Literal["replace", "add", "remove"] = "replace",
        show: bool = True,
    ) -> str:
        """Select items in the user's window, by ids or by a query.

        show narrows the view to the selection, so the user sees exactly
        those items. Selecting changes nothing in the library, so it works
        with read-only access too.
        """

        def work():
            chosen = service.targets(ids, query, False)
            count = gui.set_selection(chosen, mode)
            if show:
                gui.show_selection()
            return f"{count} item(s) selected"

        return run(work)

    # ---- changing

    def target_args_doc(fn):
        fn.__doc__ = (fn.__doc__ or "") + (
            "\n\nThe items are given by exactly one of: ids, query, or "
            "selection=true (what the user has selected)."
        )
        return fn

    @server.tool()
    @target_args_doc
    def add_tags(
        tags: list[str],
        note: str,
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        selection: bool = False,
    ) -> dict:
        """Tag items, creating tags that do not exist yet. Logged; can be undone."""
        return run(
            lambda: service.changed(
                lambda: ai_api.add_tags(
                    service.targets(ids, query, selection), tags, note
                )
            ),
            write=True,
        )

    @server.tool()
    @target_args_doc
    def remove_tags(
        tags: list[str],
        note: str,
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        selection: bool = False,
    ) -> dict:
        """Take tags off items (the tags stay). Logged; can be undone."""
        return run(
            lambda: service.changed(
                lambda: ai_api.remove_tags(
                    service.targets(ids, query, selection), tags, note
                )
            ),
            write=True,
        )

    @server.tool()
    @target_args_doc
    def set_date(
        date: str,
        note: str,
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        selection: bool = False,
    ) -> dict:
        """Set the date of items, as local time 'YYYY-MM-DD HH:MM:SS'.

        Only the library changes, never the files. Logged; can be undone.
        """

        def work():
            try:
                when = datetime.fromisoformat(date)
            except ValueError:
                raise ValueError(f"cannot read {date!r} as a date and time") from None
            return ai_api.set_date(service.targets(ids, query, selection), when, note)

        return run(lambda: service.changed(work), write=True)

    @server.tool()
    @target_args_doc
    def shift_dates(
        seconds: float,
        note: str,
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        selection: bool = False,
    ) -> dict:
        """Move the dates of items by the same number of seconds (negative is
        earlier), e.g. to correct a camera clock. Logged; can be undone."""
        return run(
            lambda: service.changed(
                lambda: ai_api.shift_dates(
                    service.targets(ids, query, selection), seconds, note
                )
            ),
            write=True,
        )

    @server.tool()
    @target_args_doc
    def set_location(
        latitude: float,
        longitude: float,
        note: str,
        ids: list[int] | None = None,
        query: ItemQuery | None = None,
        selection: bool = False,
    ) -> dict:
        """Set the location of items. Only the library changes, never the
        files. Logged; can be undone."""
        return run(
            lambda: service.changed(
                lambda: ai_api.set_location(
                    service.targets(ids, query, selection), latitude, longitude, note
                )
            ),
            write=True,
        )

    @server.tool()
    def mark_derived(item_id: int, parent_ids: list[int], note: str) -> dict:
        """Record that item_id was made from the parent items (an edit, a
        panorama). Logged; can be undone."""
        return run(
            lambda: service.changed(
                lambda: ai_api.mark_derived(item_id, parent_ids, note)
            ),
            write=True,
        )

    @server.tool()
    def import_derived(
        paths: list[str],
        note: str,
        parent_ids: list[int] | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """Add new files made from existing items, as one new import.

        The files must be inside the derived folder (library_summary names
        it) and not yet in the library. Each is linked to parent_ids and
        tagged. Undo takes them out of the library; the files stay on disk.
        """
        return run(
            lambda: service.changed(
                lambda: ai_api.import_derived(
                    paths, derived_folder(), parent_ids, tags, note
                ),
                new_ids=True,
            ),
            write=True,
        )

    @server.tool()
    def list_changes(limit: int = 50) -> list[dict]:
        """The changes made through this access, newest first."""
        return run(lambda: ai_api.list_actions(limit))

    @server.tool()
    def undo_change(change_id: int) -> str:
        """Undo one logged change. Values edited again since are left alone."""

        def work():
            message = ai_api.undo(change_id)
            gui.data_changed()
            return message

        return run(work, write=True)

    return server


def _within_selection(query: ItemQuery, in_selection: bool, gui: Gui) -> ItemQuery:
    if not in_selection:
        return query
    chosen = set(gui.selection())
    ids = chosen if query.ids is None else chosen & set(query.ids)
    return query.model_copy(update={"ids": sorted(ids)})


# ----------------------------------------------------------------- serving


class BearerAuth:
    """ASGI middleware: every HTTP request must carry the token."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope.get("headers", [])).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"text/plain")],
                    }
                )
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


def _bind(port: int) -> socket.socket:
    """A listening socket on port, or any free one if port is taken."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        logger.warning("port %s is in use; using a free one", port)
        sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    return sock


class Runner:
    """The HTTP server in a thread of its own."""

    def __init__(
        self, server: MCPServer, token: str, port: int = config.DEFAULT_AI_PORT
    ):
        self.sock = _bind(port)
        self.port = self.sock.getsockname()[1]
        hosts = [f"127.0.0.1:{self.port}", f"localhost:{self.port}"]
        app = server.streamable_http_app(
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=hosts,
                allowed_origins=[f"http://{h}" for h in hosts],
            ),
        )
        config = uvicorn.Config(
            BearerAuth(app, token), log_level="warning", lifespan="on"
        )
        self.uvicorn = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.uvicorn.run,
            kwargs={"sockets": [self.sock]},
            name="ai-server",
            daemon=True,
        )

    def start(self, timeout: float = 10) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.uvicorn.started and self.thread.is_alive():
            if time.monotonic() > deadline:
                break
            time.sleep(0.02)
        if not self.uvicorn.started:
            self.stop()
            raise RuntimeError("the AI access server did not start")

    def stop(self, timeout: float = 5) -> None:
        self.uvicorn.should_exit = True
        # Open streams (an assistant keeps one) would hold a graceful shutdown
        # until they end; the program is closing or access was turned off, so
        # they are cut.
        self.uvicorn.force_exit = True
        if self.thread.is_alive():
            self.thread.join(timeout)
        self.sock.close()


# ----------------------------------------------------------------- GUI thread


def gui_dispatcher():
    """A dispatch function that runs work on the thread that called this.

    Made on the GUI thread, it returns a callable that any thread can use to
    have a function run there, waiting for its result. Called from the GUI
    thread itself it runs the function at once - queueing would deadlock.
    """
    from qtpy.QtCore import QObject, QThread, Qt, Signal

    class Bridge(QObject):
        call = Signal(object)

        def __init__(self):
            super().__init__()
            self.call.connect(self.run, Qt.ConnectionType.QueuedConnection)

        def run(self, job):
            fn, future = job
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn())
            except BaseException as error:  # handed to the waiting thread
                future.set_exception(error)

    bridge = Bridge()

    def dispatch(fn):
        if QThread.currentThread() is bridge.thread():
            return fn()
        future: Future = Future()
        bridge.call.emit((fn, future))
        return future.result(CALL_TIMEOUT)

    dispatch.bridge = bridge  # keeps the QObject alive with the function
    return dispatch
