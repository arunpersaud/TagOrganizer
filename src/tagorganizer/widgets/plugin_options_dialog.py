"""Ask for a plugin's options before it runs.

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
"""

from qtpy.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
)


class PluginOptionsDialog(QDialog):
    """One checkbox per Option, each starting at its default."""

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.setWindowTitle(plugin.name)
        layout = QVBoxLayout(self)
        if plugin.description:
            layout.addWidget(QLabel(plugin.description))
        self.checkboxes = {}
        for option in plugin.options:
            box = QCheckBox(option.label, self)
            box.setChecked(option.default)
            layout.addWidget(box)
            self.checkboxes[option.key] = box
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> dict[str, bool]:
        return {key: box.isChecked() for key, box in self.checkboxes.items()}


def ask_plugin_options(plugin, parent=None) -> dict[str, bool] | None:
    """The values the user chose, or None if they cancelled the run."""
    dialog = PluginOptionsDialog(plugin, parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.values()
