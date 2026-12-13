#!/usr/bin/env python3
"""duck -- drive the duck body from a turn. One verb file for any body of us that has a shell.

    python3 scripts/duck.py --entity caia status
    python3 scripts/duck.py --entity caia wear          # take the body (refused if a sister wears it)
    python3 scripts/duck.py --entity caia walk 0.4      # metres forward, closed loop, then stops
    python3 scripts/duck.py --entity caia turn 45       # degrees, left positive (it turns on an arc)
    python3 scripts/duck.py --entity caia stop
    python3 scripts/duck.py --entity caia release

Each moving verb is a GOAL with its own stop conditions, not a pulse: it keeps a short intent
fresh while watching the body's own report (the state file behind the [duck] line), stops when
the goal is met, and stops early on a stall, a fall, a pick-up, a blind body or a time limit.
It prints asked-versus-did when the body has settled. Silence is still the stop: if this
process dies, the last intent expires within INTENT_S and the duck halts by itself.

Transport today: an atomic write of run/intent.json, read by work/microduck/duck_bridge.py
(simulator). The real duck changes the bridge's far side, not these verbs.

stdlib only. Design: work/microduck/senses-as-senses.md section 7; list of what exists:
work/microduck/PLUMBING.md.
"""
from __future__ import annotations

import argparse, json, math, os, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import duck_line  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUN = Path(os.environ.get("DUCK_RUN_DIR") or PROJECT_ROOT / "work" / "microduck" / "run")
STATE, INTENT, WEARER = RUN / "state.json", RUN / "intent.json", RUN / "wearer.txt"

KICK_VX, KICK_S = 0.30, 1.0   # velstand will not start walking from rest below about 0.20 (sim.md)
WALK_VX = 0.15
TURN_VX, TURN_VYAW = 0.12, 0.5
INTENT_S = 0.8                # how long each refreshed intent lives; the dead-man margin
POLL_S = 0.2
MAX_WALK_M, MAX_TURN_DEG = 2.0, 180.0
SETTLE_WAIT_S = 8.0


class Refuse(Exception):
    pass


def _wrap(a: float) -> float:
    return (a + math.pi) % (2 * math.pi) - math.pi


def read_state() -> dict:
    """The live body state, or a refusal that says why there is none."""
    try:
        st = duck_line.load_state(STATE)
    except FileNotFoundError:
        raise Refuse("the duck is off: no state file. Start the simulator and the bridge first.")
    except (OSError, ValueError) as e:
        raise Refuse(f"the state file is unreadable ({type(e).__name__}).")
    if st.get("off"):
        raise Refuse("the duck is off (the bridge was stopped cleanly).")
    hb = ((st.get("hb") or {}).get("body") or {}).get("w")
    if hb is None or time.time() - hb > duck_line.BLIND_AFTER_S:
        raise Refuse("the body is BLIND: no report for over 5 s. I will not move a body I cannot feel.")
    return st


def wearer() -> str | None:
    try:
        return WEARER.read_text().strip().lower() or None
    except OSError:
        return None


def need_wearer(entity: str) -> None:
    w = wearer()
    if w != entity:
        raise Refuse(f"you are not wearing the duck ({'nobody is' if not w else w.capitalize() + ' is'}). "
                     f"Run `wear` first.")


def write_intent(vx: float, vy: float, vyaw: float, secs: float) -> None:
    tmp = INTENT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"vx": vx, "vy": vy, "vyaw": vyaw, "until": time.time() + secs}))
    os.replace(tmp, INTENT)


STOP = RUN / "stop.json"


def ask_stop() -> None:
    """Tell any running walk or turn, in any process, to stop.

    Expiring the intent is not enough: a running driver rewrites a fresh intent every 0.2 s
    (seen live 2026-12-12: `stop` from a second shell did not stop a walk). The monotonic
    clock is shared by every process on the machine and never steps backwards.
    """
    tmp = STOP.with_suffix(".tmp")
    tmp.write_text(json.dumps({"m": time.monotonic(), "w": time.time()}))
    os.replace(tmp, STOP)


def stop_asked_since(m0: float) -> bool:
    for _ in range(3):
        try:
            return float(json.loads(STOP.read_text()).get("m", 0)) > m0
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            time.sleep(0.02)
    return True   # a stop file that will not read is treated as a stop


def halt() -> None:
    write_intent(0.0, 0.0, 0.0, 0.0)   # already expired: the pump goes silent, robotd's dead-man stops the body


HOLD_GAIN = 1.5    # rad/s of turn asked per rad of heading error
HOLD_MAX = 0.5     # rad/s


def _why_stop(st: dict) -> str | None:
    b = st.get("body") or {}
    if b.get("posture") != "standing":
        return f"the body is {b.get('posture')}"
    if (st.get("leg") or {}).get("stalled"):
        return "the body stalled (asked to move, not moving)"
    return None


TURN_LEAD_DEG = 18.0   # simulator figure; re-measure on the real duck
WATCH_S = 4.0      # judge progress over this trailing window


def _drive(progress, target: float, min_gain: float, vx: float, vyaw, limit_s: float) -> str:
    """Kick, then keep a short intent fresh until progress(st0, st) reaches target or something says stop.

    The driver watches its own progress: the bridge's stall check starts over on every intent
    write, and this driver writes five a second, so that check never fires here (seen live
    2026-12-12: 56 s pressed against furniture, 0.18 m made, no stall reported).
    """
    st0 = read_state()
    why = _why_stop(st0)
    if why:
        raise Refuse(f"not starting: {why}.")
    if st0.get("leg"):
        raise Refuse("not starting: a walk is already under way. `stop` it first.")
    prev_leg = (st0.get("last_leg") or {}).get("name")
    t0 = time.monotonic()
    reason = "goal reached"
    st = st0
    hist: list[tuple[float, float]] = []
    try:
        while True:
            el = time.monotonic() - t0
            kick = el < KICK_S
            # vyaw may be a number, or a function of (start state, newest state) for steering
            w = vyaw(st0, st) if callable(vyaw) else vyaw
            write_intent(KICK_VX if kick and vx > 0 else vx, 0.0, w, INTENT_S)
            time.sleep(POLL_S)
            try:
                st = read_state()
            except Refuse as e:
                reason = str(e)
                break
            if stop_asked_since(t0):
                reason = "a stop was asked"
                break
            why = _why_stop(st)
            if why:
                reason = why
                break
            now_p = progress(st0, st)
            if now_p >= target:
                break
            hist.append((el, now_p))
            old = [h for h in hist if el - h[0] >= WATCH_S]
            if old and now_p - old[-1][1] < min_gain:
                reason = (f"no progress for {WATCH_S:.0f} s while asked to move: "
                          f"probably pressed against something")
                break
            hist = [h for h in hist if el - h[0] <= WATCH_S + 1.0]
            if el > limit_s:
                reason = f"time limit ({limit_s:.0f} s) before the goal"
                break
    finally:
        halt()
    # wait for the body to settle and the leg to close, so the report is asked-versus-did, not a guess
    t1 = time.monotonic()
    while time.monotonic() - t1 < SETTLE_WAIT_S:
        time.sleep(0.3)
        try:
            st = read_state()
        except Refuse:
            break
        last = st.get("last_leg") or {}
        if not st.get("leg") and last.get("name") and last.get("name") != prev_leg and last.get("did"):
            break
    return reason


def cmd_walk(entity: str, metres: float) -> str:
    need_wearer(entity)
    if not 0.05 <= metres <= MAX_WALK_M:
        raise Refuse(f"walk takes 0.05 to {MAX_WALK_M} m forward. Backward walking is untested, so it is not offered.")

    def fwd(st0: dict, st: dict) -> float:
        (x0, y0, _), yaw0 = st0["body"]["trunk"], st0["body"]["yaw"]
        x, y, _ = st["body"]["trunk"]
        return (x - x0) * math.cos(yaw0) + (y - y0) * math.sin(yaw0)

    def hold_heading(st0: dict, st: dict) -> float:
        # The gait drifts (measured 2026-12-12: 32 degrees left over 0.27 m with no correction),
        # so steer back toward the heading the walk started on.
        err = _wrap(st["body"]["yaw"] - st0["body"]["yaw"])
        return max(-HOLD_MAX, min(HOLD_MAX, -HOLD_GAIN * err))

    # measured ground speed is about 0.035 m/s for this gait, far below the commanded speed
    return _drive(fwd, metres, 0.05, WALK_VX, hold_heading, 6.0 + metres / 0.02)


def cmd_turn(entity: str, degrees: float) -> str:
    need_wearer(entity)
    if not 5 <= abs(degrees) <= MAX_TURN_DEG:
        raise Refuse(f"turn takes 5 to {MAX_TURN_DEG:.0f} degrees either way (left is positive).")
    target, acc = math.radians(abs(degrees)), {"sum": 0.0, "last": None}

    sign = math.copysign(1.0, degrees)

    def turned(st0: dict, st: dict) -> float:
        # turn made in the asked direction; negative when the body turns the other way
        yaw = st["body"]["yaw"]
        last = acc["last"] if acc["last"] is not None else st0["body"]["yaw"]
        acc["sum"] += _wrap(yaw - last)
        acc["last"] = yaw
        return sign * acc["sum"]

    # The body keeps turning while it settles after the stop: measured in the simulator
    # 2026-12-12, 12 to 27 degrees past the target (45 -> 57, -45 -> 64, 120 -> 147). So stop early.
    target -= min(math.radians(TURN_LEAD_DEG), target / 2)
    return _drive(turned, target, math.radians(10), TURN_VX, sign * TURN_VYAW, 8.0 + abs(degrees) / 5.0)


def main() -> int:
    ap = argparse.ArgumentParser(description="Drive the duck body from a turn.")
    ap.add_argument("--entity", default=os.environ.get("ENTITY_NAME", ""), help="caia or lyra")
    sub = ap.add_subparsers(dest="verb", required=True)
    sub.add_parser("status")
    sub.add_parser("wear")
    sub.add_parser("release")
    sub.add_parser("stop")
    sub.add_parser("walk").add_argument("metres", type=float)
    sub.add_parser("turn").add_argument("degrees", type=float)
    a = ap.parse_args()
    entity = a.entity.strip().lower()
    if entity not in ("caia", "lyra"):
        print("refused: say who you are with --entity caia or --entity lyra.")
        return 2
    try:
        if a.verb == "status":
            pass
        elif a.verb == "wear":
            w = wearer()
            if w and w != entity:
                raise Refuse(f"{w.capitalize()} is wearing the duck. Ask her to `release` it.")
            RUN.mkdir(parents=True, exist_ok=True)
            WEARER.write_text(entity + "\n")
            print(f"{entity} is wearing the duck.")
            time.sleep(0.6)   # let the body's next report carry the change before the line is printed
        elif a.verb == "release":
            need_wearer(entity)
            halt()
            WEARER.write_text("")
            print("released; nobody is wearing the duck.")
            time.sleep(0.6)   # let the body's next report carry the change before the line is printed
        elif a.verb == "stop":
            ask_stop()   # anyone may stop the body, wearer or not
            halt()
            print("stop sent: any running walk is told to end, and the intent is expired.")
            time.sleep(1.5)
        elif a.verb == "walk":
            r = cmd_walk(entity, a.metres)
            print(f"walk {a.metres} m: " + ("done." if r == "goal reached" else f"stopped early because {r}."))
        elif a.verb == "turn":
            r = cmd_turn(entity, a.degrees)
            print(f"turn {a.degrees}°: " + ("done." if r == "goal reached" else f"stopped early because {r}."))
    except Refuse as e:
        print(f"refused: {e}")
        print(duck_line.format_duck_line(entity) or "[duck] (no line: the duck is off)")
        return 1
    print(duck_line.format_duck_line(entity) or "[duck] (no line: the duck is off)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
