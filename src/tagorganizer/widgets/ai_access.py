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

The AI button in the status bar, and the window side of AI access.

One click shows the three levels - off, read-only, read-write - so the
current one is always in view and access can be cut at once. The level is
never saved: every start is off.
"""

from dataclasses import fields
from pathlib import Path

from qtpy.QtCore import QBuffer, QByteArray, QIODevice, Qt
from qtpy.QtGui import QAction, QActionGroup, QGuiApplication
from qtpy.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
)

from .. import ai_api, ai_server, db
from ..ai_server import Access
from ..scope import Scope
from ..widgets.tag_bar import Filters
from .helper import load_qimage, snap_thumbnail_size

LABELS = {
    Access.OFF: "AI: off",
    Access.READ: "AI: read-only",
    Access.WRITE: "AI: read-write",
}
STYLES = {
    Access.OFF: "",
    Access.READ: "QToolButton { background: #2e7d32; color: white; }",
    Access.WRITE: "QToolButton { background: #c62828; color: white; }",
}


class AiAccess:
    """Owns the access level, the server, and what the tools ask of the window."""

    def __init__(self, window):
        self.window = window
        self.level = Access.OFF
        self.runner: ai_server.Runner | None = None
        self.dispatch = ai_server.gui_dispatcher()

        self.button = QToolButton()
        self.button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.button.setToolTip("Lets an AI assistant such as Claude Code work here")
        menu = QMenu(self.button)
        group = QActionGroup(menu)
        self.actions = {}
        for level, text in (
            (Access.OFF, "Off"),
            (Access.READ, "Read-only"),
            (Access.WRITE, "Read-write"),
        ):
            action = QAction(text, menu, checkable=True)
            action.triggered.connect(lambda _=False, lv=level: self.set_level(lv))
            group.addAction(action)
            menu.addAction(action)
            self.actions[level] = action
        menu.addSeparator()
        menu.addAction("Connection details...", self.show_connection)
        menu.addAction("AI changes...", self.show_activity)
        self.button.setMenu(menu)
        self._show_level()

    # ---- level

    def token_file(self) -> Path:
        return ai_server.token_path(self.window.config.config_file)

    def set_level(self, level: Access) -> None:
        if level is self.level:
            return
        if level is not Access.OFF and self.runner is None:
            first_time = not self.token_file().exists()
            try:
                self._start()
            except Exception as error:  # a port problem, mostly
                self.window.messages.add(f"[ERROR] AI access did not start: {error}")
                QMessageBox.warning(
                    self.window, "AI access", f"AI access did not start:\n{error}"
                )
                self._show_level()
                return
            if first_time:
                self.level = level
                self._show_level()
                self.show_connection()
        if level is Access.OFF:
            self._stop()
        self.level = level
        self._show_level()
        where = f" on port {self.runner.port}" if self.runner else ""
        self.window.messages.add(f"AI access: {level.value}{where}")

    def _start(self) -> None:
        token = ai_server.load_token(self.token_file())
        service = ai_server.Service(self, lambda: self.level, self.dispatch)
        runner = ai_server.Runner(
            ai_server.build_server(service), token, self.window.config.get_ai_port()
        )
        runner.start()
        self.runner = runner

    def _stop(self) -> None:
        if self.runner is not None:
            self.runner.stop()
            self.runner = None

    def shutdown(self) -> None:
        self.level = Access.OFF
        self._stop()

    def _show_level(self) -> None:
        self.button.setText(LABELS[self.level])
        self.button.setStyleSheet(STYLES[self.level])
        self.actions[self.level].setChecked(True)

    # ---- dialogs

    def show_connection(self) -> None:
        ConnectionDialog(self).exec()

    def show_activity(self) -> None:
        ActivityDialog(self).exec()

    # ---- what the tools ask of the window (ai_server.Gui)

    @property
    def photos(self) -> Path:
        return self.window.config.photos

    @property
    def people_tag(self) -> str:
        return self.window.config.get_people_tag()

    def selection(self) -> list[int]:
        return sorted(self.window.selection.ids())

    def set_selection(self, ids: list[int], mode: str) -> int:
        selection = self.window.selection
        if mode == "replace":
            self.window.grid.clear_selection()
            selection.clear()
        if mode == "remove":
            for item_id in ids:
                selection.discard(item_id)
        else:
            selection.add_many(ids)
        self.window.update_items()
        self.window.update_numbers(selected=len(selection))
        return len(selection)

    def show_selection(self) -> None:
        if len(self.window.selection):
            self.window.show_selected_only()

    def current_filter(self) -> str:
        filters = self.window.tag_bar.get_filters()
        default = Filters()
        parts = []
        for field in fields(Filters):
            value = getattr(filters, field.name)
            if field.name in ("people_tag", "directories") or value == getattr(
                default, field.name
            ):
                continue
            if field.name == "item_ids":
                value = f"{len(value)} ids"
            parts.append(f"{field.name}: {value}")
        shown = db.get_number_of_items(filters)
        selected = len(self.window.selection)
        return f"{shown} item(s) shown, {selected} selected. " + (
            "Filters: " + "; ".join(parts) if parts else "No filters."
        )

    def thumbnail(self, item_id: int, size: int) -> bytes | None:
        items = db.get_items_by_ids([item_id])
        if not items:
            return None
        # A standard size, so the thumbnail cache is reused and not filled
        # with one-off widths.
        image = load_qimage(items[0], snap_thumbnail_size(size), self.photos)
        if image is None or image.isNull():
            return None
        if image.width() > size or image.height() > size:
            image = image.scaled(
                size,
                size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "JPEG", 85)
        buffer.close()
        return bytes(data)

    def data_changed(self, new_ids: list[int] | None = None) -> None:
        latest = ai_api.list_actions(1)
        if latest:
            self.window.messages.add(
                f"AI change {latest[0]['id']}: {latest[0]['summary']}"
            )
        self.window.refresh_after_data_change()
        if new_ids:
            # New files get the same automatic tasks as an import (dates,
            # places, hashes), on just those items.
            scope = Scope(tuple(new_ids), kind="imported")
            for plugin in self.window.tasks.registry.auto_plugins():
                plugin_scope = Scope.LIBRARY if plugin.auto_whole_library else scope
                self.window.tasks.run_plugin(plugin, plugin_scope)


class ConnectionDialog(QDialog):
    """The command that tells Claude Code about this program."""

    def __init__(self, access: AiAccess):
        super().__init__(access.window)
        self.access = access
        self.setWindowTitle("AI access - connection")
        self.setMinimumWidth(640)
        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                "Run this once in a terminal to connect Claude Code. The key is "
                "kept between runs; access is still off at every start until you "
                "choose a level with the AI button."
            )
        )
        self.command = QPlainTextEdit(readOnly=True)
        self.command.setMaximumHeight(80)
        layout.addWidget(self.command)
        self.status = QLabel()
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        copy = QPushButton("Copy")
        copy.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.command.toPlainText())
        )
        reset = QPushButton("New key")
        reset.setToolTip("Make a new key; assistants using the old one are cut off")
        reset.clicked.connect(self.new_key)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        for button in (copy, reset):
            buttons.addWidget(button)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.update_text()

    def update_text(self) -> None:
        access = self.access
        token = ai_server.load_token(access.token_file())
        port = (
            access.runner.port if access.runner else access.window.config.get_ai_port()
        )
        self.command.setPlainText(ai_server.connect_command(port, token))
        self.status.setText(
            f"Now: {access.level.value}"
            + (f", listening on 127.0.0.1:{port}" if access.runner else "")
        )

    def new_key(self) -> None:
        ai_server.reset_token(self.access.token_file())
        if self.access.runner is not None:
            # The server holds the key it started with.
            level = self.access.level
            self.access._stop()
            self.access._start()
            self.access.level = level
        self.update_text()


class ActivityDialog(QDialog):
    """Every change made through AI access, with Undo."""

    def __init__(self, access: AiAccess):
        super().__init__(access.window)
        self.access = access
        self.setWindowTitle("AI changes")
        self.resize(760, 400)
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["#", "When", "Change", "State"])
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.undo_button = QPushButton("Undo")
        self.undo_button.clicked.connect(self.undo_selected)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(self.undo_button)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.load()

    def load(self) -> None:
        self.rows = ai_api.list_actions(500)
        self.table.setRowCount(len(self.rows))
        for row, action in enumerate(self.rows):
            values = [
                str(action["id"]),
                action["time"],
                f"{action['tool']}: {action['summary']}",
                "undone" if action["undone"] else "",
            ]
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))

    def undo_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        try:
            message = ai_api.undo(self.rows[row]["id"])
        except ValueError as error:
            message = str(error)
        else:
            self.access.window.refresh_after_data_change()
        self.access.window.messages.add(message)
        self.load()
