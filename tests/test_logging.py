import json
import logging

import pytest

from backend.core.logging import JsonFormatter, configure_logging


def _record(msg="hello", **extra):
    record = logging.LogRecord("backend.test", logging.INFO, __file__, 1, msg, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_basic_fields():
    payload = json.loads(JsonFormatter().format(_record()))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "backend.test"
    assert payload["message"] == "hello"
    assert payload["timestamp"].endswith("+00:00")


def test_json_formatter_includes_extra_and_redacts_secrets():
    payload = json.loads(
        JsonFormatter().format(_record(market_id=7, api_key="abc", auth_token="xyz"))
    )
    assert payload["market_id"] == 7
    assert payload["api_key"] == "***"
    assert payload["auth_token"] == "***"


def test_json_formatter_includes_exception():
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
        )
    payload = json.loads(JsonFormatter().format(record))
    assert "RuntimeError: boom" in payload["exception"]


def test_configure_logging_is_idempotent():
    root = logging.getLogger()
    before = len(root.handlers)
    configure_logging("DEBUG", "json")
    configure_logging("INFO", "text")
    ours = [h for h in root.handlers if getattr(h, "_analysin", False)]
    assert len(ours) == 1
    assert len(root.handlers) <= before + 1
    assert root.level == logging.INFO


def test_configure_logging_rejects_unknown_format():
    with pytest.raises(ValueError):
        configure_logging("INFO", "xml")
