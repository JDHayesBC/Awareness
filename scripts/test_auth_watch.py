"""Bulb and login-status rules of auth_watch, with Home Assistant and the CLI stubbed."""
import types

import auth_watch as a

GOLD = {"state": "on", "xy_color": [0.48, 0.48]}
COB = {"state": "on", "xy_color": [0.139, 0.08]}
OFF = {"state": "off"}
GONE = {"state": "unavailable"}


def _stub(monkeypatch, states):
    calls = []
    monkeypatch.setattr(a, "bulb_snapshot", lambda: dict(states))
    monkeypatch.setattr(a, "_ha", lambda m, p, body=None: calls.append(
        (p.rsplit("/", 1)[-1], body["entity_id"])))
    return calls


def test_unreachable_bulb_is_retried_once_then_left_to_its_owner(monkeypatch):
    states = {"light.lyra": GONE, "light.caia": GOLD}
    calls = _stub(monkeypatch, states)
    before = {}
    a.bulbs_alert(before)
    assert calls == [("turn_on", "light.caia")]
    states.update({"light.lyra": OFF, "light.caia": GOLD})   # Lyra back; Caia recoloured hers
    calls.clear()
    a.bulbs_alert(before)
    assert calls == [("turn_on", "light.lyra")]
    assert before == {"light.caia": GOLD, "light.lyra": OFF}


def test_recovery_never_lights_a_bulb(monkeypatch):
    for was, now, expected in ((GOLD, COB, []), (OFF, COB, [("turn_off", "light.x")]),
                               (OFF, GOLD, [])):
        calls = _stub(monkeypatch, {"light.x": now})
        a.bulbs_recover({"light.x": was})
        assert calls == expected


def test_status_without_loggedin_field_is_not_a_failure(monkeypatch):
    for out, expected in (('{"other": 1}', None), ('{"loggedIn": false}', False),
                          ('{"loggedIn": true}', True), ("not json", None)):
        monkeypatch.setattr(a.subprocess, "run",
                            lambda *_a, **_k: types.SimpleNamespace(stdout=out))
        assert a.cli_logged_in() is expected
