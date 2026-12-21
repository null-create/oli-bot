from __future__ import annotations

import time

from rich.markup import escape as rich_escape
from textual.widgets import Collapsible, Static


def _escape_markup(text: object) -> str:
    """Escape untrusted text for safe interpolation into Rich markup.

    ``rich.markup.escape`` only escapes bracket sequences that look like
    complete tags (and requires a closing ``]``). Tool names/args/results are
    untrusted and may be truncated mid-tag, so an unclosed ``[tag=...`` token
    can make Rich consume our closing markup and raise ``MarkupError``.
    Escaping all backslashes and brackets keeps content literal.
    """
    return str(text).replace("\\", "\\\\").replace("[", "\\[")


def _format_params(parameters: dict) -> str:
    if not parameters:
        return ""
    params = ", ".join(f"{k}={v}" for k, v in parameters.items())
    if len(params) > 100:
        params = params[:100] + "…"
    return params


class ToolCallsPanel(Collapsible):
    """Collapsible group of tool calls for a single assistant segment.

    The title shows the running count (e.g. ``(2 tool calls)``) so the chat log
    stays compact; expanding it reveals the per-call status lines.
    """

    DEFAULT_CSS = """
    ToolCallsPanel {
        margin: 1 0;
        padding: 0;
    }
    """

    def __init__(self) -> None:
        self.entries: list[dict] = []
        self._details = Static("", classes="tool-calls-details")
        super().__init__(
            self._details,
            title="(0 tool calls)",
            collapsed=True,
            classes="message",
        )
        # Exposed for clipboard/copy handling parity with other message widgets.
        self.plain_text = "(0 tool calls)"
        self._plain_is_markup = True

    @property
    def count(self) -> int:
        return len(self.entries)

    def _summary(self) -> str:
        n = self.count
        label = "tool call" if n == 1 else "tool calls"
        suffixes: list[str] = []
        running = sum(1 for e in self.entries if e.get("status") == "running")
        interrupted = sum(
            1 for e in self.entries if e.get("status") == "interrupted"
        )
        if running:
            suffixes.append(f"{running} running")
        if interrupted:
            suffixes.append("interrupted")
        return f"({n} {label}{', ' + ', '.join(suffixes) if suffixes else ''})"

    def _render_details(self) -> str:
        return "\n".join(e.get("line", "") for e in self.entries)

    def _refresh(self) -> None:
        title = self._summary()
        self.title = title
        self._details.update(self._render_details())
        plain_lines = [title]
        for entry in self.entries:
            plain_lines.append(entry.get("plain", ""))
        self.plain_text = "\n".join(plain_lines)

    def begin_tool_call(self, name: str, parameters: dict) -> dict:
        params = _format_params(parameters)
        base = f"[bold]{_escape_markup(name)}[/bold]"
        if params:
            base += f"  [dim]· {_escape_markup(params)}[/dim]"
        entry = {
            "name": str(name),
            "params": params,
            "base": base,
            "status": "running",
            "start": time.monotonic(),
            "line": f"[dim]◐[/dim] {base}",
            "plain": f"◐ {name}" + (f" · {params}" if params else ""),
        }
        self.entries.append(entry)
        self._refresh()
        return entry

    def finish_tool_call(
        self, name: str, result: str, *, debug: bool = False
    ) -> dict | None:
        # Match the oldest still-running entry for this tool name, so repeated
        # calls with the same name update in FIFO order.
        entry = next(
            (
                e
                for e in self.entries
                if e.get("name") == str(name) and e.get("status") == "running"
            ),
            None,
        )
        if entry is None:
            running = [e for e in self.entries if e.get("status") == "running"]
            entry = running[-1] if running else None
        if entry is None:
            return None

        is_error = str(result).lstrip().startswith("Error")
        icon = "[red]✗[/red]" if is_error else "[green]✓[/green]"
        start = entry.get("start")
        elapsed = f"  [dim]· {time.monotonic() - start:.1f}s[/dim]" if start else ""
        line = f"{icon} {entry['base']}{elapsed}"
        plain = ("✗ " if is_error else "✓ ") + entry["name"]
        if entry.get("params"):
            plain += f" · {entry['params']}"
        if debug:
            result_text = _escape_markup(str(result)[:2000])
            line += f"\n  [dim]{result_text}[/dim]"
            plain += f"\n  {str(result)[:2000]}"
        entry["status"] = "error" if is_error else "done"
        entry["line"] = line
        entry["plain"] = plain
        entry["result"] = str(result)
        self._refresh()
        return entry

    def mark_interrupted(self) -> None:
        changed = False
        for entry in self.entries:
            if entry.get("status") == "running":
                entry["status"] = "interrupted"
                entry["line"] = (
                    f"[yellow]◐[/yellow] {entry['base']}  [dim]· interrupted[/dim]"
                )
                entry["plain"] = f"◐ {entry['name']} · interrupted"
                changed = True
        if changed:
            self._refresh()


__all__ = ["ToolCallsPanel"]
