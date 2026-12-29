"""Regression tests for the terminal startup sequence."""

from oli_bot import chat
from oli_bot.server import ServerStartupError


def test_main_prints_starting_server_before_tui(monkeypatch, capsys):
    monkeypatch.setattr(chat.sys, "argv", ["oli"])
    events: list[str] = []
    instances: list[chat.PrivateServer] = []

    async def fake_start(self):
        events.append("server.start")
        self._process = None  # keep running=False harmless; client() not called

    async def fake_stop(self):
        events.append("server.stop")

    async def fake_run_async(self):
        events.append("tui.run_async")
        assert self.server is instances[0]

    monkeypatch.setattr(chat.PrivateServer, "start", fake_start)
    monkeypatch.setattr(chat.PrivateServer, "stop", fake_stop)

    orig_init = chat.PrivateServer.__init__

    def spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        instances.append(self)

    monkeypatch.setattr(chat.PrivateServer, "__init__", spy_init)
    monkeypatch.setattr(chat.OliBot, "run_async", fake_run_async)

    chat.main()

    assert events == ["server.start", "tui.run_async", "server.stop"]
    out = capsys.readouterr().out
    assert out.startswith("starting server...\n")
    assert "starting server..." in out.split(chat.LOGO)[0]


def test_main_reports_startup_failure(monkeypatch, capsys):
    monkeypatch.setattr(chat.sys, "argv", ["oli"])

    async def fake_start(self):
        raise ServerStartupError("bad port")

    monkeypatch.setattr(chat.PrivateServer, "start", fake_start)
    try:
        chat.main()
    except SystemExit as exc:
        assert "Failed to start server: bad port" in str(exc)
    else:
        raise AssertionError("expected SystemExit on server startup failure")
    assert capsys.readouterr().out.strip() == "starting server..."
