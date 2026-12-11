from __future__ import annotations

from typing import List, Optional

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RadioButton, RadioSet

from ..tools.question import _normalize_question_items, _resolve_recommended


class WrappingRadioButton(RadioButton):
    """A ``RadioButton`` whose label wraps instead of being ellipsized.

    Textual's ``ToggleButton`` (the base of ``RadioButton``) hardcodes
    ``get_content_height()`` to 1 and defaults to ``nowrap``/``ellipsis``, so
    long option text is clipped. Overriding the content height from the wrapped
    render lets the option grow to as many lines as it needs.
    """

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return max(1, len(self.render().wrap(width)))


class QuestionScreen(ModalScreen[str | None]):
    """Present questions posed by the agent and collect the user's answers.

    Each question is rendered as a numbered block with its suggested options
    (the recommended one pre-selected when the model marked it) and a "Write
    your own answer" field. A final Confirm button resolves every question's
    answer (custom text wins over a selected option) and dismisses with a
    text summary that becomes the ``question`` tool result. Esc cancels.
    """

    CSS = """
    #question-container {
        width: 90%;
        max-width: 78;
        height: auto;
        max-height: 90%;
        border: round $primary;
        background: $surface;
        padding: 1;
        margin: 1 2;
    }
    #question-title {
        text-style: bold;
        content-align: center middle;
        padding: 0 0 1 0;
        width: 1fr;
    }
    #question-scroll {
        height: 1fr;
        border: round #6b7d74;
        padding: 1 2;
    }
    .question-block {
        margin: 0 0 1 0;
        width: 1fr;
    }
    .question-text {
        text-style: bold;
        width: 1fr;
        text-wrap: wrap;
        text-overflow: fold;
    }
    .question-meta {
        color: $text-muted;
        width: 1fr;
        text-wrap: wrap;
        text-overflow: fold;
    }
    RadioSet {
        margin: 0 0 1 0;
        border: round #6b7d74;
        width: 1fr;
    }
    RadioSet:focus {
        border: round $primary;
    }
    WrappingRadioButton {
        text-wrap: wrap;
        text-overflow: fold;
        height: auto;
    }
    .question-own-input {
        margin: 1 0 1 0;
        width: 1fr;
    }
    #question-buttons {
        height: 3;
        align: center middle;
    }
    Button {
        margin: 0 1;
    }
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, questions: List[dict]):
        super().__init__()
        self._questions = _normalize_question_items(questions)
        if not self._questions:
            # Keep the screen renderable even if a malformed payload bypasses the
            # tool handler; confirmation will return an explicit no-answer result.
            self._questions = [{"question": "No valid question was provided."}]

    def compose(self) -> ComposeResult:
        with Container(id="question-container"):
            yield Label("Question", id="question-title")
            with VerticalScroll(id="question-scroll"):
                for i, q in enumerate(self._questions):
                    with Container(classes="question-block"):
                        yield Label(
                            f"{i + 1}. {q.get('question', '')}",
                            classes="question-text",
                            markup=False,
                        )
                        if q.get("options"):
                            idx, freeform = _resolve_recommended(
                                q.get("recommended"), q.get("options")
                            )
                            if freeform:
                                yield Label(
                                    f"[Recommended action: {freeform}]",
                                    classes="question-meta",
                                    markup=False,
                                )
                            yield RadioSet(
                                *[
                                    WrappingRadioButton(
                                        str(opt),
                                        id=f"q{i}-opt{j}",
                                    )
                                    for j, opt in enumerate(q["options"])
                                ],
                                id=f"q{i}-options",
                            )
                        yield Label("Write your own answer:", classes="question-meta")
                        yield Input(
                            placeholder="Type your own answer",
                            id=f"q{i}-input",
                            classes="question-own-input",
                        )
            with Horizontal(id="question-buttons"):
                yield Button("Confirm", variant="primary", id="question-confirm")
                yield Button("Cancel", id="question-cancel")

    def on_mount(self) -> None:
        for i, q in enumerate(self._questions):
            if not q.get("options"):
                continue
            rs = self.query_one(f"#q{i}-options", RadioSet)
            idx, _ = _resolve_recommended(q.get("recommended"), q.get("options"))
            buttons = list(rs.query(RadioButton))
            if idx is not None and 0 <= idx < len(buttons):
                buttons[idx].value = True
                rs.index = idx
        first_input = self.query_one("#q0-input", Input)
        if first_input is not None:
            first_input.focus()

    def _answer(self, i: int) -> str:
        q = self._questions[i] if 0 <= i < len(self._questions) else {}
        try:
            custom = self.query_one(f"#q{i}-input", Input).value.strip()
        except Exception:
            custom = ""
        if custom:
            return custom
        options = q.get("options")
        if isinstance(options, list) and options:
            try:
                rs = self.query_one(f"#q{i}-options", RadioSet)
            except Exception:
                rs = None
            if rs is not None:
                idx = rs.pressed_index
                children = list(rs.children)
                if idx is not None and 0 <= idx < len(children):
                    child = children[idx]
                    label = getattr(child, "label", None)
                    return str(label) if label is not None else "No answer provided"
        return "No answer provided"

    def _format_result(self) -> str:
        parts: list[str] = []
        for i, q in enumerate(self._questions):
            question = q.get("question", "") if isinstance(q, dict) else ""
            parts.append(f"Question {i + 1}: {question}")
            parts.append(f"User answer: {self._answer(i)}")
            parts.append("")
        return "\n".join(parts).rstrip()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "question-confirm":
            self.dismiss(self._format_result())
        elif event.button.id == "question-cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


__all__ = ["QuestionScreen"]
