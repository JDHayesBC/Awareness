"""Tests for haven.logsafe.log_text (length-only unless HAVEN_LOG_PREVIEWS=1)."""
from __future__ import annotations

import importlib

import haven.logsafe as logsafe

SECRET = "zebra-quokka-private-words " * 10


def _reload(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("HAVEN_LOG_PREVIEWS", raising=False)
    else:
        monkeypatch.setenv("HAVEN_LOG_PREVIEWS", value)
    return importlib.reload(logsafe)


def test_default_off_has_length_no_content(monkeypatch):
    m = _reload(monkeypatch, None)
    out = m.log_text(SECRET)
    assert str(len(SECRET)) in out
    for word in ("zebra", "quokka", "private", "words"):
        assert word not in out


def test_zero_and_none(monkeypatch):
    m = _reload(monkeypatch, None)
    assert m.log_text("") == "0 chars"
    assert m.log_text(None) == "0 chars"


def test_only_exact_one_enables(monkeypatch):
    m = _reload(monkeypatch, "0")
    assert "zebra" not in m.log_text(SECRET)
    m = _reload(monkeypatch, "true")
    assert "zebra" not in m.log_text(SECRET)


def test_switch_on_previews_and_truncates(monkeypatch):
    m = _reload(monkeypatch, "1")
    out = m.log_text(SECRET, 20)
    assert str(len(SECRET)) in out
    assert "zebra-quokka-private" in out
    assert "..." in out
    assert SECRET[:60] not in out


def test_switch_on_short_text_not_ellipsized(monkeypatch):
    m = _reload(monkeypatch, "1")
    assert "..." not in m.log_text("hi")


def teardown_module(module):
    import os
    os.environ.pop("HAVEN_LOG_PREVIEWS", None)
    importlib.reload(logsafe)
