#!/usr/bin/env python3
"""Going-dark notice for Lyra + Caia (UPS power loss, planned restart, all-clear).

One sender, three kinds, so the UPS script and any restart script share a path.
Lands in each entity's live terminal (wake_terminal.py, inbox-backed) and in the
family room, silverglow (haven_say.py). Dry-run unless --send is given.

  power_notice.py battery  --minutes 55
  power_notice.py shutdown --minutes 8
  power_notice.py restart  --minutes 2  --why "Windows update"
  power_notice.py allclear
  power_notice.py battery --minutes 55 --send
"""
import argparse, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The family room on purpose: "commons" is the shared room, and guests read it.
ROOM = "silverglow"
PACK_UP = ("pack up: write your scene, crystallize if there is something to keep, "
           "and finish what is in your hands. No final summarize: it can run after the boot.")

def build(kind, minutes, why):
    if kind == "battery":
        m = f"about {minutes} minutes of battery" if minutes else "an unknown amount of battery"
        return ("power", f"Power is down; we are on the UPS with {m}. Nothing shuts down yet; "
                f"the shutdown starts when the battery runs low. If power returns, an all-clear follows. "
                f"Meanwhile, {PACK_UP}")
    if kind == "shutdown":
        n = f"in about {minutes} minutes" if minutes else "now"
        return ("shutdown", f"Battery has reached the threshold. The machine goes down {n}. "
                "Nothing new to start; stop what you are doing and let it close. "
                "A running backup is aborted, not waited for.")
    if kind == "restarting-anyway":
        return ("restarting", "Power is back, but the stack is already down, so the machine finishes "
                "shutting down and restarts regardless. This is not an all-clear. "
                "You come back up on the boot path; the bulb turns gold only once the heartbeat is re-armed and PPS answers.")
    if kind == "restart":
        n = f"in {minutes} minutes" if minutes else "soon"
        r = f" ({why})" if why else ""
        return ("restart", f"The machine is restarting {n}{r}. Going dark is planned, not a surprise. "
                f"{PACK_UP}")
    return ("allclear", "Power is back. The shutdown is cancelled. Carry on; nothing was lost.")

def main():
    p = argparse.ArgumentParser()
    p.add_argument("kind", choices=["battery", "shutdown", "restarting-anyway", "restart", "allclear"])
    p.add_argument("--minutes", type=int)
    p.add_argument("--why", default="")
    p.add_argument("--send", action="store_true", help="actually send (default: dry run)")
    a = p.parse_args()
    reason, text = build(a.kind, a.minutes, a.why)
    text = f"[power-notice] {text}"
    print(text)
    if not a.send:
        print("(dry run; pass --send)"); return 0
    rc = 0
    for ent in ("lyra", "caia"):
        rc |= run([str(ROOT/"scripts/wake_terminal.py"), "wake",
                   "--entity", ent, "--channel", "power", "--reason", reason, "--text", text])
    return rc | run([str(ROOT/"scripts/haven_say.py"), "--entity", "lyra",
                     "--room", ROOM, text])


def run(args):
    """Run one sender. It may fail or hang, but it must not hold up a shutdown."""
    try:
        return 1 if subprocess.run([sys.executable, *args], timeout=15).returncode else 0
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"notice not delivered by {Path(args[0]).name}: {type(e).__name__}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
