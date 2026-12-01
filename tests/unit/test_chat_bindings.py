"""Regression tests for the TUI key bindings."""

from oli_bot.chat import OliBot


def test_copy_is_bound_to_ctrl_c_not_ctrl_y():
    keys = {binding[0] for binding in OliBot.BINDINGS}
    assert "ctrl+c" in keys
    assert "ctrl+y" not in keys
    copy_bindings = [b for b in OliBot.BINDINGS if b[1] == "copy_last_message"]
    assert len(copy_bindings) == 1
    assert copy_bindings[0][0] == "ctrl+c"
