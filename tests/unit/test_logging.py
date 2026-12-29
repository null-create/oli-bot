"""Tests for the centralized NDJSON logging setup."""

import json
import logging

from oli_bot.logger import NDJSONFormatter, setup_logging


def test_setup_logging_is_idempotent(tmp_path):
    path = tmp_path / "backend.ndjson"
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    try:
        setup_logging(log_path=str(path))
        setup_logging(log_path=str(path))

        handlers = [
            h for h in root.handlers if getattr(h, "_oli_ndjson_handler", False)
        ]
        assert len(handlers) == 1

        logging.getLogger("oli_bot.test_logging").debug("activity checkpoint")
        for handler in handlers:
            handler.flush()

        lines = [
            json.loads(line) for line in path.read_text().splitlines() if line.strip()
        ]
        assert lines[-1]["level"] == "DEBUG"
        assert lines[-1]["logger"] == "oli_bot.test_logging"
        assert lines[-1]["message"] == "activity checkpoint"
    finally:
        for handler in list(root.handlers):
            if handler not in original_handlers:
                root.removeHandler(handler)
                handler.close()
        root.handlers[:] = original_handlers


def test_ndjson_formatter_includes_exceptions():
    formatter = NDJSONFormatter()
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "oli_bot", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )
    payload = json.loads(formatter.format(record))
    assert payload["message"] == "failed"
    assert "ValueError: boom" in payload["exception"]
