"""The checkboxes offered before a plugin with options runs."""

from tagorganizer.plugins.builtin.move_files import MoveFiles


def test_each_option_starts_at_its_default(qapp):
    from tagorganizer.widgets.plugin_options_dialog import PluginOptionsDialog

    dialog = PluginOptionsDialog(MoveFiles())
    assert dialog.values() == {"copy": False}


def test_a_ticked_box_is_reported(qapp):
    from tagorganizer.widgets.plugin_options_dialog import PluginOptionsDialog

    dialog = PluginOptionsDialog(MoveFiles())
    dialog.checkboxes["copy"].setChecked(True)
    assert dialog.values() == {"copy": True}
