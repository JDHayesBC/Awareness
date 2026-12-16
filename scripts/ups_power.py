#!/usr/bin/env python3
"""What the NUC does when the UPS says something. One command per power event.

  ups_power.py on-battery      power failed: pause LLM work and the nightly backup, tell us
  ups_power.py power-back      power returned: undo that and send the all-clear, or, if the
                               shutdown has already begun, say we restart anyway
  ups_power.py shutdown        last call, stop writers, stop the stack, flush to disk
  ups_power.py bring-back      undo `shutdown` after a rehearsal (a real one ends in a boot)
  ups_power.py status

Dry run unless --go is given. --quiet skips the notices. This never powers the machine
off: on Windows, PowerChute does that when its command-file time runs out, so
`shutdown` has to finish inside that time. Its limits add up to WORST_CASE_S.

Every step has its own time limit and a failure never stops the next step: a hung bot
must not cost Neo4j its clean stop. Order and reasons: work/ups-shutdown/shutdown-order.md.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "work" / "ups-shutdown"
STATE, LOG, LOCK = DIR / "state.json", DIR / "ups.log", DIR / "ups.lock"
COMPOSE = ROOT / "pps" / "docker" / "docker-compose.yml"

# Paused on battery. Enabled units, so a boot starts them again by itself.
TIMERS = ["kg-ingest.timer", "summarize.timer", "lyra-backup.timer"]
LLM_JOBS = ["kg-ingest.service", "summarize.service"]
BACKUP = "lyra-backup.service"
# They write conversations.db through PPS. The two Corrade containers are left running on
# purpose: the boot script does not start them, and Docker only does if nobody stopped them.
BODIES = ["caia-haven.service", "lyra-haven.service", "caia-sl.service",
          "lyra-sl.service", "voice-daemon.service"]

BLIP_S = 15      # power back within this: say nothing at all
NOTICE_S = 50    # power_notice.py makes three sends of at most 15 s each
GRACE_S = 60     # from the last call until the bots stop
JOBS_S, BODIES_S, STACK_S, SYNC_S = 20, 45, 90, 20
WORST_CASE_S = max(NOTICE_S, GRACE_S) + JOBS_S + BODIES_S + STACK_S + SYNC_S


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def get_phase():
    """Phase recorded during THIS boot; anything older is over."""
    try:
        s = json.loads(STATE.read_text())
        return s["phase"] if s["boot"] == boot_id() else "normal"
    except (OSError, ValueError, KeyError, TypeError):
        return "normal"


def set_phase(phase):
    try:
        STATE.write_text(json.dumps({"phase": phase, "boot": boot_id(),
                                     "at": datetime.now().isoformat(timespec="seconds")}))
    except OSError as e:
        log(f"could not write state: {e}")


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def env():
    """A Windows scheduled task gives us almost nothing; systemctl --user needs these."""
    e = dict(os.environ)
    e.setdefault("HOME", str(Path.home()))
    e.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    e.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={e['XDG_RUNTIME_DIR']}/bus")
    e["PATH"] = e.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"
    return e


def run(cmd, limit, go):
    """Run one step. Returns True if it worked; never raises, never outlives `limit`."""
    shown = " ".join(str(c) for c in cmd)
    if not go:
        print(f"  would run (max {limit}s): {shown}")
        return True
    start = time.monotonic()
    try:
        p = subprocess.run(cmd, timeout=limit, capture_output=True, text=True, env=env())
        ok, why = p.returncode == 0, p.stderr.strip()[-300:]
    except subprocess.TimeoutExpired:
        ok, why = False, "time limit reached"
    except OSError as e:
        ok, why = False, str(e)
    log(f"{'ok  ' if ok else 'FAIL'} {time.monotonic() - start:5.1f}s {shown}" + ("" if ok else f" :: {why}"))
    return ok


def units(verb, names, limit, go):
    return run(["systemctl", "--user", verb, *names], limit, go)


def compose(args, limit, go):
    return run(["docker", "compose", "-f", str(COMPOSE), *args], limit, go)


def notice(kind, a, minutes=None):
    if a.quiet:
        return True
    cmd = [sys.executable, str(ROOT / "scripts" / "power_notice.py"), kind, "--send"]
    return run(cmd + (["--minutes", str(minutes)] if minutes else []), NOTICE_S, a.go)


def on_battery(a):
    if get_phase() != "normal":
        log(f"on-battery ignored: already {get_phase()}")
        return 0
    if a.go:
        set_phase("battery")
        log(f"ON BATTERY. Waiting {BLIP_S}s in case it is a blip.")
        time.sleep(BLIP_S)
        if get_phase() != "battery":
            log("power came back or shutdown began; nothing sent")
            return 0
    notice("battery", a, a.minutes)
    units("stop", TIMERS, JOBS_S, a.go)
    units("stop", LLM_JOBS, JOBS_S, a.go)
    if a.go and get_phase() == "normal":      # power returned while we were pausing things
        units("start", TIMERS, JOBS_S, a.go)
        notice("allclear", a)
    return 0


def power_back(a):
    phase = get_phase()
    if phase == "shutdown":
        log("POWER BACK, but the shutdown has begun; it finishes.")
        notice("restarting-anyway", a)
        return 0
    if phase == "normal":
        log("power-back with nothing to undo")
        return 0
    paused_at = STATE.stat().st_mtime
    if a.go:
        set_phase("normal")
        log("POWER BACK")
        if time.time() - paused_at < BLIP_S:
            return 0                           # on-battery is still waiting and will see this
    units("start", TIMERS, JOBS_S, a.go)
    notice("allclear", a)
    return 0


def shutdown(a):
    if get_phase() == "shutdown":
        log("shutdown already began; ignoring the second call")
        return 0
    start = time.monotonic()
    if a.go:
        set_phase("shutdown")
        log(f"SHUTDOWN. Worst case {WORST_CASE_S}s.")
    notice("shutdown", a, round(WORST_CASE_S / 60))
    ok = units("stop", TIMERS, JOBS_S // 2, a.go)
    # A running backup is aborted, never waited for.
    ok &= units("stop", [*LLM_JOBS, BACKUP], JOBS_S // 2, a.go)
    if a.go and not a.quiet:
        time.sleep(max(0.0, GRACE_S - (time.monotonic() - start)))
    ok &= units("stop", BODIES, BODIES_S, a.go)
    ok &= compose(["stop", "-t", "30"], STACK_S, a.go)
    ok &= run(["sync"], SYNC_S, a.go)
    # The backup drive needs no step while Windows owns it: Windows dismounts it on the
    # way down. After the Linux move, unmount it here.
    if a.go:
        log(f"{'DONE' if ok else 'DONE WITH FAILURES'} in {time.monotonic() - start:.0f}s; safe to power off"
            + ("" if ok else " as far as we could get"))
    return 0 if ok else 1


def bring_back(a):
    ok = compose(["up", "-d"], 300, a.go)
    ok &= units("start", BODIES, BODIES_S, a.go)
    ok &= units("start", TIMERS, JOBS_S, a.go)
    if a.go:
        set_phase("normal")
    return 0 if ok else 1


def status(a):
    print(f"phase: {get_phase()}   worst case for shutdown: {WORST_CASE_S}s")
    return 0


COMMANDS = {"on-battery": on_battery, "power-back": power_back, "shutdown": shutdown,
            "bring-back": bring_back, "status": status}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=COMMANDS)
    p.add_argument("--go", action="store_true", help="really do it (default: dry run)")
    p.add_argument("--quiet", action="store_true", help="send no notices")
    p.add_argument("--minutes", type=int, help="battery minutes to quote in the on-battery note")
    a = p.parse_args(argv)
    if a.command != "shutdown" or not a.go:
        return COMMANDS[a.command](a)
    # PowerChute may fire two events that both mean shutdown; only one may run.
    with LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another shutdown is already running")
            return 0
        return shutdown(a)


if __name__ == "__main__":
    sys.exit(main())
