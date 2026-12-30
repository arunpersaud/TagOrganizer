"""The MCP server: access levels, the tools, and the HTTP gate in front of them."""

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from tagorganizer import ai_api, ai_server, db
from tagorganizer.ai_api import ItemQuery
from tagorganizer.ai_server import Access, Service, build_server


class FakeGui:
    def __init__(self, photos: Path):
        self.photos = photos
        self.people_tag = "People"
        self.selected: list[int] = []
        self.shown = False
        self.changes = []

    def selection(self):
        return list(self.selected)

    def set_selection(self, ids, mode):
        if mode == "replace":
            self.selected = list(ids)
        elif mode == "add":
            self.selected = sorted(set(self.selected) | set(ids))
        else:
            self.selected = [i for i in self.selected if i not in ids]
        return len(self.selected)

    def show_selection(self):
        self.shown = True

    def current_filter(self):
        return "No filters."

    def thumbnail(self, item_id, size):
        return b"\xff\xd8\xff\xd9"

    def data_changed(self, new_ids=None):
        self.changes.append(new_ids)


@pytest.fixture
def setup(temp_db, tmp_path):
    ids = db.add_images(["/p/a.jpg", "/p/b.jpg", "/p/c.mp4"])
    gui = FakeGui(tmp_path)
    level = {"now": Access.READ}
    server = build_server(Service(gui, lambda: level["now"], lambda fn: fn()))
    return server, gui, level, ids


def call(server, name, arguments=None):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments or {})

    return asyncio.run(run())


def text(result):
    return " ".join(c.text for c in result.content if c.type == "text")


class TestAccessLevels:
    def test_reading_works_read_only(self, setup):
        server, _, _, _ = setup
        result = call(server, "query_items", {"query": {"media": "video"}})
        assert not result.is_error
        assert json.loads(text(result))["total"] == 1

    def test_a_change_is_refused_read_only(self, setup):
        server, _, _, ids = setup
        result = call(server, "add_tags", {"tags": ["X"], "note": "n", "ids": ids})
        assert result.is_error
        assert "read-write" in text(result)
        assert db.get_tag("X") is None

    def test_a_change_goes_through_read_write(self, setup):
        server, gui, level, ids = setup
        level["now"] = Access.WRITE
        result = call(server, "add_tags", {"tags": ["X"], "note": "n", "ids": ids})
        assert not result.is_error
        assert db.get_tag("X") is not None
        assert gui.changes == [None]

    def test_off_refuses_even_reading(self, setup):
        server, _, level, _ = setup
        level["now"] = Access.OFF
        assert call(server, "list_tags").is_error


class TestTargets:
    def test_the_selection_can_be_the_target(self, setup):
        server, gui, level, ids = setup
        level["now"] = Access.WRITE
        gui.selected = [ids[0]]
        call(server, "add_tags", {"tags": ["X"], "note": "n", "selection": True})
        assert ai_api.find_ids(ItemQuery(tags_all=["X"])) == [ids[0]]

    def test_two_targets_at_once_are_refused(self, setup):
        server, _, level, ids = setup
        level["now"] = Access.WRITE
        result = call(
            server,
            "add_tags",
            {"tags": ["X"], "note": "n", "ids": ids, "selection": True},
        )
        assert result.is_error
        assert "exactly one" in text(result)


class TestSelection:
    def test_select_by_query_and_show(self, setup):
        server, gui, _, ids = setup
        result = call(server, "set_selection", {"query": {"media": "photo"}})
        assert text(result) == "2 item(s) selected"
        assert gui.selected == ids[:2]
        assert gui.shown

    def test_query_within_the_selection(self, setup):
        server, gui, _, ids = setup
        gui.selected = [ids[1], ids[2]]
        result = call(
            server, "find_ids", {"query": {"media": "photo"}, "in_selection": True}
        )
        assert str(ids[1]) in text(result)
        assert str(ids[0]) not in text(result)


class TestThumbnails:
    def test_images_come_back(self, setup):
        server, _, _, ids = setup
        result = call(server, "get_thumbnails", {"item_ids": ids[:2]})
        assert [c.type for c in result.content] == ["text", "image"] * 2

    def test_too_many_are_refused(self, setup):
        server, _, _, _ = setup
        result = call(server, "get_thumbnails", {"item_ids": list(range(13))})
        assert result.is_error


class TestToken:
    def test_made_once_private_and_kept(self, tmp_path):
        path = tmp_path / "ai-token"
        token = ai_server.load_token(path)
        assert ai_server.load_token(path) == token
        # Windows has no owner-only mode bits; the file sits in the user's
        # own profile folder there.
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    def test_reset_makes_a_new_one(self, tmp_path):
        path = tmp_path / "ai-token"
        token = ai_server.load_token(path)
        assert ai_server.reset_token(path) != token


class TestHttp:
    @pytest.fixture
    def running(self, setup):
        server, _, _, _ = setup
        runner = ai_server.Runner(server, "secret", port=0)
        runner.start()
        yield runner
        runner.stop()

    def test_without_the_token_nothing_gets_in(self, running):
        url = f"http://127.0.0.1:{running.port}/mcp"
        response = httpx2.post(url, json={})
        assert response.status_code == 401
        response = httpx2.post(url, json={}, headers={"Authorization": "Bearer nope"})
        assert response.status_code == 401

    def test_a_foreign_host_name_is_refused(self, running):
        """A web page cannot reach the server by pointing its own name at
        127.0.0.1 (DNS rebinding): only the local names are answered."""

        def post(host):
            return httpx2.post(
                f"http://127.0.0.1:{running.port}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                },
                headers={
                    "Authorization": "Bearer secret",
                    "Host": host,
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
            )

        assert post(f"127.0.0.1:{running.port}").status_code == 200
        assert post("evil.example").status_code in (400, 403, 421)

    def test_with_the_token_tools_answer(self, running):
        async def run():
            http = create_mcp_http_client(headers={"Authorization": "Bearer secret"})
            transport = streamable_http_client(
                f"http://127.0.0.1:{running.port}/mcp", http_client=http
            )
            async with http, Client(transport) as client:
                return await client.call_tool("library_summary", {})

        result = asyncio.run(run())
        assert not result.is_error
        assert json.loads(text(result))["items"] == 3

    def test_a_taken_port_falls_back_to_a_free_one(self, setup, running):
        server, _, _, _ = setup
        other = ai_server.Runner(server, "secret", port=running.port)
        try:
            assert other.port != running.port
        finally:
            other.sock.close()
