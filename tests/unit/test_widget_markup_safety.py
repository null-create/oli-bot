"""Untrusted model/session values must render as text, not Rich markup."""

from pathlib import Path

import pytest
from rich.text import Text
from textual.app import App, ComposeResult

from oli_bot.models import HostConfig, TodoItem, TodoListState
from oli_bot.screens import (
    ConfirmScreen,
    ModelPicker,
    PermissionScreen,
    ServerListScreen,
    SessionListScreen,
    TodoWidget,
    WorkspaceListScreen,
)


def test_todo_content_is_escaped():
    widget = TodoWidget()
    widget.update_todos(
        TodoListState(
            items=[
                TodoItem(
                    content="literal [bold]not bold[/bold] and [unclosed",
                    status="pending",
                    priority="high",
                )
            ],
            total_count=1,
            pending_count=1,
            in_progress_count=0,
            completed_count=0,
            cancelled_count=0,
        )
    )
    rendered = Text.from_markup(widget._build_markup())
    assert "literal [bold]not bold[/bold] and [unclosed" in rendered.plain


class _ScreenHost(App):
    def __init__(self, screen):
        super().__init__()
        self.screen_to_show = screen
        self.result = "not-dismissed"

    def on_mount(self):
        self.push_screen(self.screen_to_show, callback=self._capture_result)

    def _capture_result(self, result):
        self.result = result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("screen", "selector"),
    [
        (PermissionScreen("run [bold]literal[/bold] [unclosed"), "#permission-desc"),
        (ConfirmScreen("[bold]title", "message [unclosed"), "#confirm-message"),
    ],
)
async def test_modal_text_does_not_parse_markup(screen, selector):
    app = _ScreenHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        label = app.screen.query_one(selector)
        assert label._render_markup is False
        assert "[unclosed" in str(label.content) or "[bold]" in str(label.content)


@pytest.mark.asyncio
async def test_session_list_uses_literal_rich_text():
    screen = SessionListScreen(
        [
            {
                "id": "12345678-abcd",
                "name": "literal [bold]name[/bold] [unclosed",
                "msg_count": 2,
                "updated_at": "2026-01-01T00:00:00",
            }
        ],
        "",
    )
    app = _ScreenHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        label = app.screen.query_one("ListItem Label")
        assert isinstance(label.content, Text)
        assert "literal [bold]name[/bold] [unclosed" in label.content.plain


@pytest.mark.asyncio
async def test_workspace_selection_uses_index_not_rendered_markup():
    current = Path("/tmp/[bold]current")
    other = Path("/tmp/[red]other")
    screen = WorkspaceListScreen(current, [current, other])
    app = _ScreenHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        list_view = app.screen.query_one("ListView")
        list_view.index = 1
        item = list(list_view.children)[1]
        list_view.post_message(list_view.Selected(list_view, item, 1))
        await pilot.pause()
        assert app.result == str(other)


@pytest.mark.asyncio
async def test_server_and_model_names_are_literal_text():
    server_screen = ServerListScreen(
        [HostConfig(name="[bold]server", url="http://[unclosed", active=True)]
    )
    app = _ScreenHost(server_screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        label = app.screen.query_one("ListItem Label")
        assert isinstance(label.content, Text)
        assert "[bold]server" in label.content.plain

    model_screen = ModelPicker(["model[bold]", "other"], "")
    app = _ScreenHost(model_screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        label = app.screen.query_one("ListItem Label")
        assert isinstance(label.content, Text)
        assert label.content.plain == "  model[bold]"
