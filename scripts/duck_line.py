#!/usr/bin/env python3
"""duck_line -- the standing [duck] line for the ambient front-block.

Turns the duck body's state file (written by work/microduck/duck_state.py) into one line of
at most 350 characters. Design: work/microduck/senses-as-senses.md, section 3.

Three outcomes, kept apart on purpose (a quiet room and a dead sense must never look alike):
  * no state file, or the file says off  -> "" (the duck is not awake; no line)
  * the body's heartbeat is older than BLIND_AFTER_S -> "[duck] BLIND: ..." and nothing else
  * otherwise -> the self half of the line: posture, moving or still and for how long,
    and the last walk as asked-versus-did in numbers

The world half (what is ahead, who is near) is not built yet; this prints only an eyes stamp.

    python3 scripts/duck_line.py            # print the line for $ENTITY_NAME (default caia)
    python3 scripts/duck_line.py --off      # mark the duck off (after a crash left it BLIND)

stdlib only. format_duck_line never raises.
"""
from __future__ import annotations

import json, math, os, sys, time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE = PROJECT_ROOT / "work" / "microduck" / "run" / "state.json"
BLIND_AFTER_S = 5.0
SENSE_STALE_S = 5.0
MAX_CHARS = 350
CREPT_SAY_M, CREPT_SAY_RAD = 0.03, 0.09   # 3 cm or about 5 degrees from where still began


def state_path() -> Path:
    return Path(os.environ.get("DUCK_STATE_FILE") or DEFAULT_STATE)


def load_state(path: Path, tries: int = 4, wait_s: float = 0.03) -> dict:
    """Read the state file, retrying a few times.

    The writer replaces the file five times a second, and on this box the run directory is on
    the Windows drive, where a replace is NOT atomic to a reader: for an instant the file is
    missing or half there (seen live 2026-12-12: a walk stopped itself on "no state file").
    So one missing or torn read proves nothing; only several in a row do.
    """
    err: Exception | None = None
    for i in range(tries):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError) as e:
            err = e
            if i + 1 < tries:
                time.sleep(wait_s)
    raise err  # type: ignore[misc]


def _dur(s: float) -> str:
    s = max(0.0, float(s))
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h"


def _side(v: float, pos: str = "left", neg: str = "right") -> str:
    return pos if v > 0 else neg


def _move(d: dict, verb_turn: str) -> str:
    """'0.38 m fwd, 0.09 m right, turned 8° right' from {fwd_m, left_m, turn_deg}; drops near-zero parts."""
    parts = []
    f, l, t = d.get("fwd_m", 0.0), d.get("left_m", 0.0), d.get("turn_deg", 0.0)
    if abs(f) >= 0.01 or (abs(l) < 0.01 and abs(t) < 1):
        parts.append(f"{abs(f):.2f} m {'fwd' if f >= 0 else 'back'}")
    elif abs(l) < 0.01 and verb_turn == "turned ":
        parts.append("no ground")   # what the body did: say it plainly when it turned without travelling
    if abs(l) >= 0.01:
        parts.append(f"{abs(l):.2f} m {_side(l)}")
    if abs(t) >= 1:
        parts.append(f"{verb_turn}{abs(t):.0f}° {_side(t)}")
    return ", ".join(parts)


def _wearer(st: dict, entity: str) -> str:
    w = (st.get("wearer") or "").lower()
    if not w:
        return "no wearer"
    return "mine" if w == entity.lower() else f"worn by {w.capitalize()}"


def format_duck_line(entity: str = "caia", now: float | None = None, path: Path | None = None) -> str:
    try:
        return _format(entity, time.time() if now is None else now, path or state_path())
    except Exception as e:  # a broken formatter must show itself, not vanish
        return f"[duck] LINE BROKEN: {type(e).__name__}: {str(e)[:80]}"


def _format(entity: str, now: float, path: Path) -> str:
    try:
        st = load_state(path)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as e:
        return f"[duck] BLIND: state file unreadable ({type(e).__name__})"
    if st.get("off"):
        return ""
    src = st.get("source", "?")
    head = f"[duck] {_wearer(st, entity)} ({src})"
    hb = st.get("hb") or {}
    body_hb = (hb.get("body") or {}).get("w")
    if st.get("error"):
        return f"{head} · BLIND: state writer error: {st['error'][:120]}"
    if body_hb is None:
        return f"{head} · BLIND: the body has never reported"
    age = now - body_hb
    if age > BLIND_AFTER_S:
        return f"{head} · BLIND: no body report for {_dur(age)}"
    age = max(0.0, age)

    b = st.get("body") or {}
    parts = [head]
    posture = b.get("posture", "unknown")
    leg = st.get("leg")
    if leg:
        asked = []
        if leg.get("vx"):
            asked.append(f"{abs(leg['vx']):.2f} m/s {'fwd' if leg['vx'] > 0 else 'back'}")
        if leg.get("vy"):
            asked.append(f"{abs(leg['vy']):.2f} m/s {_side(leg['vy'])}")
        if leg.get("vyaw"):
            asked.append(f"turn {_side(leg['vyaw'])}")
        left = leg.get("left_s", 0)
        if posture == "standing" and b.get("moving"):
            posture = "walking"
        if left > 0:
            s = f"{posture}, {_dur(leg.get('t_rel', 0))} into a walk: asked {', '.join(asked) or 'nothing'}, {_dur(left)} left"
            if b.get("moving") is False:
                s += f", but still for {_dur(b.get('for_s', 0) + age)}"
        else:
            s = f"{posture}, walk over, settling"
        if leg.get("stalled"):
            s += " · STALLED"
        parts.append(s)
    else:
        mv = b.get("moving")
        state = "moving" if mv else ("still" if mv is False else "motion unknown")
        if mv is False:  # "still" is the feet; the head idles on its own and the camera moves with it
            state = "feet still"
        s = f"{posture}, {state} {_dur(b.get('for_s', 0) + age)}" if mv is not None else f"{posture}, {state}"
        if mv is False:
            # "Still" is a one-second test, and a slow slide passes it (14 cm in five minutes on 12-12).
            # The state file carries how far the trunk has come since still began; say it once it matters.
            crept = []
            cm, cr = b.get("crept_m"), b.get("crept_rad")
            if isinstance(cm, (int, float)) and cm >= CREPT_SAY_M:
                crept.append(f"{cm * 100:.0f} cm")
            if isinstance(cr, (int, float)) and abs(cr) >= CREPT_SAY_RAD:
                crept.append(f"{abs(math.degrees(cr)):.0f}° {_side(cr)}")
            if crept:
                s += f" but crept {', '.join(crept)} since"
        if b.get("head_moving"):
            s += ", head moving"
        elif b.get("head_moving") is False and mv is False:
            s += f", head still {_dur(b.get('head_for_s', 0) + age)}"
        parts.append(s)
    lim = b.get("limited_by")
    if lim and leg:  # at rest robotd always reports "deadman"; a limit only matters while asked to move
        parts.append("limited by " + (", ".join(map(str, lim)) if isinstance(lim, (list, tuple)) else str(lim)))

    last = st.get("last_leg")
    if last and last.get("asked") and not leg:
        ago = last.get("ended_s_ago")
        when = f"ended {_dur(ago + age)} ago" if ago is not None else "before this session"
        s = f"last walk ({when}): asked {_move(last['asked'], 'turn ')}"
        if last.get("did"):
            s += f" → made {_move(last['did'], 'turned ')}"
        else:
            s += " → outcome not recorded"
        if last.get("stalled"):
            s += f", STALLED at {last.get('stall_t_rel')} s"
        parts.append(s)

    eyes = (hb.get("eyes") or {}).get("w")
    if eyes is None:
        parts.append("eyes not wired")
    elif now - eyes > SENSE_STALE_S:
        parts.append(f"eyes stale {_dur(now - eyes)}")

    line = " · ".join(parts)
    return line if len(line) <= MAX_CHARS else line[:MAX_CHARS - 1] + "…"


def main() -> int:
    if "--off" in sys.argv:
        p = state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"off": True, "t": round(time.time(), 3), "by": "duck_line --off"}))
        os.replace(tmp, p)
        print("duck marked off")
        return 0
    line = format_duck_line(os.environ.get("ENTITY_NAME", "caia"))
    print(line or "(no line: the duck is off or has no state file)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
