"""Tests for still_since.py — no network, state in tmp_path.  pytest."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

try:
    from haven.anchorage.senses import still_since as ss
except ImportError:  # pragma: no cover
    import still_since as ss  # type: ignore[no-redef]

T0 = datetime(2026, 11, 29, 12, 10, tzinfo=timezone.utc)


def seated(seat=77, label="Sofa"):
    return {"in_world": True, "region": "Haven", "pos": (10.0, 10.0, 20.0),
            "seat": seat, "label": label}


def standing(pos=(10.0, 10.0, 20.0)):
    return {"in_world": True, "region": "Haven", "pos": pos, "seat": 0, "label": ""}


def test_first_observation_is_observed(tmp_path):
    s = ss.record("lyra", seated(), "observed", now=T0, state_dir=tmp_path)
    assert s["source"] == "observed" and s["since"].startswith("2026-11-29T12:10")
    assert (tmp_path / "still-since-lyra.json").exists()


def test_same_seat_keeps_since_and_source(tmp_path):
    ss.record("lyra", seated(), "verb", now=T0, state_dir=tmp_path)
    s = ss.record("lyra", seated(), "observed", now=T0 + timedelta(hours=1), state_dir=tmp_path)
    assert s["source"] == "verb" and s["since"] == T0.isoformat(timespec="seconds")


def test_new_seat_resets(tmp_path):
    ss.record("lyra", seated(77), "verb", now=T0, state_dir=tmp_path)
    s = ss.record("lyra", seated(78), "verb", now=T0 + timedelta(hours=1), state_dir=tmp_path)
    assert s["anchor"]["seat"] == 78 and s["since"].startswith("2026-11-29T13:10")


def test_jitter_does_not_reset_but_a_step_does(tmp_path):
    ss.record("lyra", standing(), "observed", now=T0, state_dir=tmp_path)
    j = ss.record("lyra", standing((10.8, 10.5, 20.0)), "observed",
                  now=T0 + timedelta(minutes=5), state_dir=tmp_path)
    assert j["since"].startswith("2026-11-29T12:10")
    m = ss.record("lyra", standing((14.0, 10.0, 20.0)), "observed",
                  now=T0 + timedelta(minutes=9), state_dir=tmp_path)
    assert m["since"].startswith("2026-11-29T12:19")


def test_stand_after_seat_resets(tmp_path):
    ss.record("lyra", seated(), "observed", now=T0, state_dir=tmp_path)
    s = ss.record("lyra", standing(), "verb", now=T0 + timedelta(minutes=30), state_dir=tmp_path)
    assert s["anchor"]["kind"] == "pos" and s["source"] == "verb"


def test_region_change_resets(tmp_path):
    ss.record("lyra", standing(), "observed", now=T0, state_dir=tmp_path)
    other = dict(standing(), region="Elsewhere")
    s = ss.record("lyra", other, "verb", now=T0 + timedelta(minutes=1), state_dir=tmp_path)
    assert s["anchor"]["region"] == "Elsewhere"


def test_per_entity_files(tmp_path):
    ss.record("lyra", seated(), "verb", now=T0, state_dir=tmp_path)
    assert ss.load("caia", tmp_path) is None
    assert ss.state_path("caia", tmp_path).name == "still-since-caia.json"


def test_bad_entity_rejected(tmp_path):
    for bad in ("../x", "a/b", ""):
        try:
            ss.state_path(bad, tmp_path)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_describe_verb_exact(tmp_path):
    s = ss.record("lyra", seated(label="Velvet Sofa"), "verb", now=T0, state_dir=tmp_path)
    line = ss.describe(s, now=T0 + timedelta(hours=1, minutes=20))
    assert line == "seated on Velvet Sofa since 12:10 (1h 20m)"


def test_describe_observed_is_at_least(tmp_path):
    s = ss.record("lyra", seated(), "observed", now=T0, state_dir=tmp_path)
    line = ss.describe(s, now=T0 + timedelta(minutes=40))
    assert "at least 40m" in line and "first seen 12:10" in line and "since" not in line


def test_describe_standing(tmp_path):
    s = ss.record("lyra", standing(), "verb", now=T0, state_dir=tmp_path)
    assert ss.describe(s, now=T0 + timedelta(minutes=3)).startswith("standing in Haven at <10, 10, 20> since")


def test_logout_verb_and_describe(tmp_path):
    ss.record("lyra", seated(), "verb", now=T0, state_dir=tmp_path)
    s = ss.mark_logout("lyra", now=T0 + timedelta(hours=2), state_dir=tmp_path)
    line = ss.describe(s, now=T0 + timedelta(hours=3))
    assert line == "not in world (logged out 14:10, 1h 0m ago)"
    # a later out-of-world observation must not erase the exact logout time
    s2 = ss.record("lyra", {"in_world": False}, "observed", now=T0 + timedelta(hours=3), state_dir=tmp_path)
    assert s2["logged_out_at"] is not None


def test_not_in_world_without_logout_record(tmp_path):
    s = ss.record("lyra", {"in_world": False}, "observed", now=T0, state_dir=tmp_path)
    assert "logout time not recorded" in ss.describe(s, now=T0)


def test_login_after_logout_starts_new_stillness(tmp_path):
    ss.mark_logout("lyra", now=T0, state_dir=tmp_path)
    s = ss.record("lyra", standing(), "verb", now=T0 + timedelta(hours=1), state_dir=tmp_path)
    assert s["in_world"] and s["logged_out_at"] is None


def test_corrupt_file_degrades(tmp_path):
    ss.state_path("lyra", tmp_path).write_text("{not json")
    assert ss.load("lyra", tmp_path) is None
    s = ss.record("lyra", seated(), "observed", now=T0, state_dir=tmp_path)
    assert s["in_world"]
    assert json.loads(ss.state_path("lyra", tmp_path).read_text())["anchor"]["seat"] == 77


def test_describe_never_raises():
    assert ss.describe(None) == "still-since: unknown"
    assert ss.describe({"since": "garbage"}) == "still-since: unknown"


def test_elapsed_formats_and_negative_clock():
    assert ss._fmt_elapsed(30) == "under a minute"
    assert ss._fmt_elapsed(-500) == "under a minute"
    assert ss._fmt_elapsed(3 * 86400 + 5 * 3600) == "3d 5h"
