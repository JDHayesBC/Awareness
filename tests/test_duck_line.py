"""The standing [duck] line: off, blind and live must never look alike (scripts/duck_line.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import duck_line  # noqa: E402

NOW = 1_000_000.0


def _state(**over):
    st = {"seq": 5, "t": {"w": NOW - 0.2, "m": 1.0}, "hb": {"body": {"w": NOW - 0.2, "m": 1.0}},
          "source": "sim", "wearer": "caia",
          "body": {"ok": True, "posture": "standing", "moving": False, "for_s": 40.0,
                   "safety": {}, "limited_by": ["deadman"]},
          "leg": None,
          "last_leg": {"name": "leg-1", "ended_s_ago": 12.0, "stalled": False, "stall_t_rel": None,
                       "asked": {"fwd_m": 1.036, "left_m": 0.0, "turn_deg": -11.2, "for_s": 6.0},
                       "did": {"fwd_m": 0.376, "left_m": -0.084, "turn_deg": -7.8}},
          "world": None, "eyes": None}
    st.update(over)
    return st


def _line(tmp_path, st, entity="caia", now=NOW):
    p = tmp_path / "state.json"
    if st is not None:
        p.write_text(st if isinstance(st, str) else json.dumps(st))
    return duck_line.format_duck_line(entity, now, p)


def test_no_file_is_no_line(tmp_path):
    assert _line(tmp_path, None) == ""


def test_off_is_no_line(tmp_path):
    assert _line(tmp_path, {"off": True}) == ""


def test_fresh_state_reports_asked_versus_did(tmp_path):
    line = _line(tmp_path, _state())
    assert line.startswith("[duck] mine (sim) · standing, feet still 40 s")
    assert "asked 1.04 m fwd, turn 11° right → made 0.38 m fwd, 0.08 m right, turned 8° right" in line
    assert "deadman" not in line          # robotd's resting limit is not news
    assert len(line) <= duck_line.MAX_CHARS


def test_stale_body_heartbeat_is_blind_and_says_nothing_else(tmp_path):
    line = _line(tmp_path, _state(), now=NOW + 47)
    assert line == "[duck] mine (sim) · BLIND: no body report for 47 s"


def test_body_that_never_reported_is_blind(tmp_path):
    assert "BLIND" in _line(tmp_path, _state(hb={}))


def test_unreadable_file_is_blind_not_absent(tmp_path):
    assert "BLIND" in _line(tmp_path, "{not json")


def test_writer_error_is_blind(tmp_path):
    assert "BLIND" in _line(tmp_path, {"t": {}, "hb": {}, "source": "sim", "error": "KeyError('x')"})


def test_other_sister_gets_third_person(tmp_path):
    assert _line(tmp_path, _state(), entity="lyra").startswith("[duck] worn by Caia (sim)")


def test_no_wearer(tmp_path):
    assert _line(tmp_path, _state(wearer=None)).startswith("[duck] no wearer (sim)")


def test_walking_and_stalled(tmp_path):
    leg = {"name": "x", "t_rel": 3.0, "left_s": 2.1, "vx": 0.15, "vy": 0, "vyaw": 0, "stalled": False}
    body = dict(_state()["body"], moving=True, for_s=2.5)
    line = _line(tmp_path, _state(leg=leg, body=body))
    assert "walking, 3 s into a walk: asked 0.15 m/s fwd, 2 s left" in line
    assert "limited by deadman" in line   # while asked to move, a limit is news
    assert "last walk" not in line
    stalled = _line(tmp_path, _state(leg=dict(leg, stalled=True), body=dict(body, moving=False, for_s=1.8)))
    assert "but still for 2 s" in stalled and "STALLED" in stalled


def test_settling_after_the_intent_expires(tmp_path):
    leg = {"name": "x", "t_rel": 6.0, "left_s": 0.0, "vx": 0.15, "vy": 0, "vyaw": 0, "stalled": False}
    assert "walk over, settling" in _line(tmp_path, _state(leg=leg))


def test_eyes_absent_stale_and_fresh(tmp_path):
    assert "eyes not wired" in _line(tmp_path, _state())
    hb = {"body": {"w": NOW - 0.2}, "eyes": {"w": NOW - 40}}
    assert "eyes stale 40 s" in _line(tmp_path, _state(hb=hb))
    hb["eyes"] = {"w": NOW - 1}
    assert "eyes" not in _line(tmp_path, _state(hb=hb))


def test_formatter_never_raises(tmp_path):
    line = _line(tmp_path, _state(body="not a dict"))
    assert line.startswith("[duck]")


def test_line_is_capped(tmp_path):
    line = _line(tmp_path, _state(source="x" * 600))
    assert len(line) <= duck_line.MAX_CHARS


def test_slow_creep_is_said_once_it_matters(tmp_path):
    st = _state()
    st["body"].update(crept_m=0.148, crept_rad=0.257, for_s=299.0)   # the 12-12 standing run, replayed
    out = _line(tmp_path, st)
    assert "feet still" in out and "but crept 15 cm, 15° left since" in out


def test_small_or_missing_creep_says_nothing(tmp_path):
    st = _state()
    st["body"].update(crept_m=0.012, crept_rad=-0.02)
    assert "crept" not in _line(tmp_path, st)
    assert "crept" not in _line(tmp_path, _state())          # an older writer without the keys
    st["body"].update(crept_m=None, crept_rad=None)
    assert "crept" not in _line(tmp_path, st)


def test_turn_alone_is_said_with_its_side(tmp_path):
    st = _state()
    st["body"].update(crept_m=0.005, crept_rad=-0.12)
    assert "but crept 7° right since" in _line(tmp_path, st)
