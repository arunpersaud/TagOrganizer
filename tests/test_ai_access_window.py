"""The AI button in the status bar, and tool calls reaching the real window."""

import asyncio
import threading
import time

from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from tagorganizer import ai_api, ai_server, db
from tagorganizer.ai_server import Access


def _window(window_for):
    window = window_for()
    # Any free port, and a key already there so no dialog opens.
    window.config.config["DEFAULT"]["ai_port"] = "0"
    ai_server.load_token(window.ai_access.token_file())
    return window


def _call_from_another_thread(qapp, port, token, name, arguments):
    """Call a tool the way an assistant does, while the GUI thread keeps
    running its event loop - as it would in the program."""
    outcome = {}

    async def run():
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
        transport = streamable_http_client(
            f"http://127.0.0.1:{port}/mcp", http_client=http
        )
        async with http, Client(transport) as client:
            return await client.call_tool(name, arguments)

    def target():
        try:
            outcome["result"] = asyncio.run(run())
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=target)
    thread.start()
    deadline = time.monotonic() + 20
    while thread.is_alive() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    thread.join(1)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def test_access_is_off_at_start(window_for):
    window = window_for()
    assert window.ai_access.level is Access.OFF
    assert window.ai_access.runner is None
    assert window.ai_access.button.text() == "AI: off"
    # Leftmost in the status bar.
    assert window.status_bar.children().index(window.ai_access.button) < (
        window.status_bar.children().index(window.numbers_label)
    )


def test_choosing_a_level_starts_and_off_stops(window_for):
    window = _window(window_for)
    window.ai_access.actions[Access.READ].trigger()
    assert window.ai_access.level is Access.READ
    assert window.ai_access.runner is not None
    assert window.ai_access.button.text() == "AI: read-only"

    window.ai_access.actions[Access.OFF].trigger()
    assert window.ai_access.runner is None
    assert window.ai_access.button.text() == "AI: off"


def test_a_tool_call_runs_on_the_gui_thread_and_selects(qapp, window_for, monkeypatch):
    window = _window(window_for)
    ids = db.add_images(["/p/a.jpg", "/p/b.mp4"])
    threads = []
    real = window.ai_access.set_selection

    def recording(*args):
        threads.append(threading.current_thread())
        return real(*args)

    monkeypatch.setattr(window.ai_access, "set_selection", recording)
    window.refresh_after_data_change()
    window.ai_access.set_level(Access.READ)
    token = ai_server.load_token(window.ai_access.token_file())

    result = _call_from_another_thread(
        qapp,
        window.ai_access.runner.port,
        token,
        "set_selection",
        {"query": {"media": "video"}},
    )
    assert not result.is_error, result.content
    # The database and the widgets belong to the GUI thread.
    assert threads == [threading.main_thread()]
    assert window.selection.ids() == [ids[1]]
    assert window.tag_bar.get_filters().item_ids == [ids[1]]


def test_a_change_shows_up_and_undoes(qapp, window_for):
    window = _window(window_for)
    (item,) = db.add_images(["/p/a.jpg"])
    window.ai_access.set_level(Access.WRITE)
    token = ai_server.load_token(window.ai_access.token_file())

    result = _call_from_another_thread(
        qapp,
        window.ai_access.runner.port,
        token,
        "add_tags",
        {"tags": ["Work"], "note": "test", "ids": [item]},
    )
    assert not result.is_error, result.content
    assert "AI change" in window.messages.text_edit.toPlainText()
    assert any(t.name == "Work" for t in db.get_all_tags())

    (action,) = ai_api.list_actions()
    ai_api.undo(action["id"])
    assert ai_api.get_item(item)["tags"] == []


def test_closing_the_window_stops_the_server(window_for):
    window = _window(window_for)
    window.ai_access.set_level(Access.READ)
    runner = window.ai_access.runner
    window.close()
    assert not runner.thread.is_alive()
