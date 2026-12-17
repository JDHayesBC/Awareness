"""home_guard (GH #436): the parts that decide what gets said."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import home_guard as hg  # noqa: E402


def boom():
    raise RuntimeError("no permission")


def test_no_change_says_nothing():
    state = {}
    hg.one_pass(state, {"a": lambda: {"x": "1"}})
    assert hg.one_pass(state, {"a": lambda: {"x": "1"}}) == []


def test_new_gone_changed_are_all_reported():
    assert hg.diff({"a": "1", "b": "1"}, {"b": "2", "c": "1"}) == [
        "NEW c = 1", "GONE a (was 1)", "CHANGED b: 1 -> 2"]


def test_failure_to_look_is_blind_and_never_gone():
    state = {}
    hg.one_pass(state, {"a": lambda: {"x": "1"}})
    ev = hg.one_pass(state, {"a": boom})
    assert len(ev) == 1 and ev[0][1].startswith("BLIND")
    assert state["snapshots"]["a"] == {"x": "1"}
    assert hg.one_pass(state, {"a": boom}) == []  # said once, not every pass


def test_change_made_while_blind_is_caught_afterwards():
    state = {}
    hg.one_pass(state, {"a": lambda: {"x": "1"}})
    hg.one_pass(state, {"a": boom})
    lines = [e[1] for e in hg.one_pass(state, {"a": lambda: {"x": "1", "intruder": "1"}})]
    assert lines == ["SIGHT BACK", "NEW intruder = 1"]


def test_windows_list_cut_short_is_an_error_not_an_empty_house():
    with pytest.raises(RuntimeError):
        hg.parse_windows_ports("80 caddy\n")
    assert hg.parse_windows_ports("80 caddy\n50123 spoolsv\nEND\n") == {
        "caddy:80": "listening", "spoolsv:ephemeral": "listening"}


def test_loopback_listeners_are_ignored():
    out = ("LISTEN 0 1 127.0.0.1:99 0.0.0.0:*\nLISTEN 0 1 0.0.0.0:8220 0.0.0.0:*\n"
           "LISTEN 0 1 [::1]:7 [::]:*\nLISTEN 0 1 *:443 *:*\n")
    assert hg.parse_ss(out) == {"0.0.0.0:8220": "listening", "*:443": "listening"}


def test_refused_requests_are_counted_once_and_a_missing_log_raises(tmp_path, monkeypatch):
    log = tmp_path / "access.log"
    line = json.dumps({"status": 401, "request": {"host": "h"}}) + "\n"
    log.write_text(line * hg.BURST + "not json\n")
    monkeypatch.setattr(hg, "CADDY_LOG", log)
    state = {}
    assert len(hg.read_visitors(state)) == 1
    assert hg.read_visitors(state) == []
    log.unlink()
    with pytest.raises(OSError):
        hg.read_visitors(state)
