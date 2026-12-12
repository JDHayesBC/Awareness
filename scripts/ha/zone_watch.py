#!/usr/bin/env python3
"""Zone-change alert: tell the entity terminals when Jeff or Carol changes zone.

Throwaway-grade on purpose (Jeff, 2026-12-12). Reads data/ha/locations.json, the file the
HA location daemon already writes for the ambient [location] line, and sends one short
terminal wake per settled change to each entity via scripts/wake_terminal.py.

A change is announced only after the new zone has held:
  arriving home          HOLD_HOME   (near-instant; a short hold filters a GPS flicker)
  leaving home           HOLD_LEAVE
  any other zone change  HOLD_OTHER  (filters drive-bys)

No phone notification, no light. State is kept in data/ha/zone_watch_state.json so a
restart does not re-announce; the first run seeds silently.

Run:  python3 scripts/ha/zone_watch.py            (loop)
      python3 scripts/ha/zone_watch.py --test     (send one clearly-marked test wake, exit)
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCATIONS = ROOT / "data" / "ha" / "locations.json"
STATE = ROOT / "data" / "ha" / "zone_watch_state.json"
WAKE = ROOT / "scripts" / "wake_terminal.py"
PAIN_PULSE = ROOT / "data" / "pain_sense_pulse"  # touched by scripts/pain_sense.py every 10 min
PAIN_STALE = 35 * 60

PEOPLE = ("jeff", "carol")
ENTITIES = ("lyra", "caia")
POLL = 15
HOLD_HOME = 30
HOLD_LEAVE = 180
HOLD_OTHER = 600
HOME_QUIET = 300  # flap guard: no second "is home" for a person within this many seconds


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def read_states():
    try:
        data = json.loads(LOCATIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log(f"could not read locations: {e}")
        return {}
    out = {}
    for p in PEOPLE:
        s = (data.get(p) or {}).get("state")
        if isinstance(s, str) and s and s not in ("unknown", "unavailable"):
            out[p] = s
    return out


def load_announced():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_announced(d):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def hold_for(old, new):
    if new == "home":
        return HOLD_HOME
    if old == "home":
        return HOLD_LEAVE
    return HOLD_OTHER


def place(s):
    return "out, in no named zone" if s == "not_home" else f"at {s}"


def sentence(person, old, new):
    name = person.capitalize()
    if new == "home":
        return f"{name} is home (was {place(old)})."
    if old == "home":
        return f"{name} left home and is {place(new)}."
    return f"{name} is now {place(new)} (was {place(old)})."


def wake(text):
    body = (
        f"{text} Automatic note from the Home Assistant zone watcher "
        "(scripts/ha/zone_watch.py), not a request: nothing needs doing unless you "
        "want to greet them. Phone location can lag or be wrong."
    )
    for ent in ENTITIES:
        try:
            r = subprocess.run(
                [sys.executable, str(WAKE), "wake", "--entity", ent, "--channel", "ha",
                 "--reason", "zone change", "--text", body],
                capture_output=True, text=True, timeout=30,
            )
            log(f"wake {ent}: rc={r.returncode} {(r.stdout or r.stderr).strip()[:160]}")
        except Exception as e:  # keep the loop alive whatever one send does
            log(f"wake {ent} failed: {e}")


def pain_nerve_dead():
    """True when the pain sense has stopped running (a dead nerve feels like health)."""
    try:
        return time.time() - PAIN_PULSE.stat().st_mtime > PAIN_STALE
    except OSError:
        return False  # never run yet: not this watcher's call


def main():
    if "--test" in sys.argv:
        wake("TEST of the zone-change alert; nobody moved.")
        return
    announced = load_announced()
    pending = {}  # person -> (state, since_monotonic)
    last_home = {}  # person -> monotonic time of the last announced arrival
    log(f"zone watch started; announced={announced}")
    nerve_told = False
    while True:
        now = time.monotonic()
        dead = pain_nerve_dead()
        if dead and not nerve_told:
            log("pain sense pulse is stale")
            wake("The pain sense has not run for over 35 minutes (data/pain_sense_pulse is "
                 "stale), so broken parts would go unfelt. Look at pain-sense.timer.")
        nerve_told = dead
        for person, cur in read_states().items():
            old = announced.get(person)
            if old is None:  # first sight: seed without announcing
                announced[person] = cur
                save_announced(announced)
                continue
            if cur == old:
                pending.pop(person, None)
                continue
            cand = pending.get(person)
            if cand is None or cand[0] != cur:
                pending[person] = (cur, now)
                continue
            if now - cand[1] >= hold_for(old, cur):
                text = sentence(person, old, cur)
                log(text)
                announced[person] = cur
                save_announced(announced)
                pending.pop(person, None)
                if cur == "home":
                    if now - last_home.get(person, -1e9) < HOME_QUIET:
                        log("suppressed: repeat arrival inside the quiet window")
                        continue
                    last_home[person] = now
                wake(text)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
