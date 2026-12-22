"""Маскировка секретов в журнале: текст, URL Bot API и traceback."""

from __future__ import annotations

import io
import logging

from app.main import RedactingFormatter, RedactSecrets

TOKEN = "123456789:" + "A" * 35


def _logger() -> tuple[logging.Logger, io.StringIO]:
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.addFilter(RedactSecrets())
    h.setFormatter(RedactingFormatter("%(message)s"))
    lg = logging.getLogger("test-redact")
    lg.handlers[:] = [h]
    lg.propagate = False
    lg.setLevel(logging.INFO)
    return lg, buf


def test_token_in_bot_api_url_is_masked():
    lg, buf = _logger()
    lg.info("POST https://api.telegram.org/bot%s/getUpdates", TOKEN)
    assert TOKEN not in buf.getvalue() and "***" in buf.getvalue()


def test_token_in_traceback_is_masked():
    lg, buf = _logger()
    try:
        raise RuntimeError(f"failed url /bot{TOKEN}/sendMessage refresh_token=abc.def")
    except RuntimeError:
        lg.exception("send failed")
    out = buf.getvalue()
    assert "Traceback" in out
    assert TOKEN not in out and "abc.def" not in out


def test_python_repr_of_token_dict_is_masked():
    lg, buf = _logger()
    lg.info("payload %s", {"refresh_token": "r-secret-1", "client_secret": "c-secret-2"})
    out = buf.getvalue()
    assert "r-secret-1" not in out and "c-secret-2" not in out
