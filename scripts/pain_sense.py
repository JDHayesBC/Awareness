#!/usr/bin/env python3
"""Pain sense: silent while healthy, knocks on the entity terminals when a part stops working.

First rig (2026-12-12, Jeff's go: "rig something up, add more later"). A one-shot run by
pain-sense.timer every ten minutes. It checks the parts below, and when one has stayed
broken for NEED consecutive runs it sends ONE terminal wake to each entity (channel "pain").
It knocks again when the part recovers, and repeats a still-broken part every REPEAT_H hours.
It never notifies Jeff's phone and never touches a bulb; heartbeat_watchdog and
backup_freshness already do that for their own cases.

What it feels:
  - every error-level finding of scripts/infra_health.py (containers, both PPS servers,
    the summarizer timer, disk)
  - any systemd --user unit in the failed state
  - any enabled timer that is not active, or has no next run while its service is idle
  - any timer-run service whose last run did not succeed
  - any enabled long-running service that is not active
  - any file in FRESH that has stopped changing

Its own nerve: every run touches data/pain_sense_pulse, and scripts/ha/zone_watch.py (a
separate long-running service) knocks if that goes stale; this script in turn knocks if
zone-watch.service is down. Each watches the other.

Containers and PPS are skipped while lyra-backup.service is running: the nightly backup
recreates the stack on purpose.

To add a sense: write a function that returns {key: message} and add it to CHECKS.

  python3 scripts/pain_sense.py            one run (what the timer does)
  python3 scripts/pain_sense.py --show     print current findings, send nothing, change nothing
  python3 scripts/pain_sense.py --test     send one marked test knock
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "data" / "pain_sense_state.json"
WAKE = ROOT / "scripts" / "wake_terminal.py"
INFRA = ROOT / "scripts" / "infra_health.py"
ENTITIES = ("lyra", "caia")

NEED = 2                  # consecutive failing runs before a knock (about 10-20 min)
NEED_STACK = 3            # containers and PPS get one more run of patience
REPEAT_H = 6              # repeat a still-broken part this often
IGNORE_TIMERS = {"launchpadlib-cache-clean.timer"}
IGNORE_UNITS = {"pain-sense.service"}
PULSE = ROOT / "data" / "pain_sense_pulse"   # touched every run; zone_watch.py knocks if it goes stale
# files that should keep changing: (path, max age in minutes, what it is)
FRESH = (
    (ROOT / "data" / "ha" / "locations.json", 30,
     "the location file (Home Assistant pushes about once a minute)"),
)


def sh(*args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except Exception as e:  # a check that cannot run is itself reported by its caller
        return -1, f"{e}"


def show(unit, *props):
    _, out = sh("systemctl", "--user", "show", unit, *[f"-p{p}" for p in props])
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def backup_running():
    return show("lyra-backup.service", "ActiveState").get("ActiveState") in ("activating", "active")


def check_infra():
    if backup_running():
        return {}
    rc, out = sh(sys.executable, str(INFRA), "--json", timeout=120)
    try:
        data = json.loads(out)
    except ValueError:
        return {"infra_health:run": f"infra_health.py gave no readable result (rc={rc})"}
    found = {}
    for issue in data.get("issues", []):
        if str(issue.get("level", "")).lower() not in ("error", "critical"):
            continue
        comp = str(issue.get("component") or issue.get("check") or "infra")
        msg = str(issue.get("message", ""))
        # digits change run to run (counts, uptimes); keep the key stable without them
        found[f"stack:{comp}:{re.sub(r'[0-9]+', '#', msg)[:80]}"] = f"{comp}: {msg}"
    return found


def check_failed_units():
    _, out = sh("systemctl", "--user", "--failed", "--plain", "--no-legend")
    found = {}
    for line in out.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit and unit not in IGNORE_UNITS:
            found[f"failed:{unit}"] = f"{unit} is in the failed state"
    return found


def enabled(kind):
    _, out = sh("systemctl", "--user", "list-unit-files", f"--type={kind}",
                "--state=enabled", "--plain", "--no-legend")
    return [l.split()[0] for l in out.splitlines() if l.split()]


def check_timers():
    found = {}
    for timer in enabled("timer"):
        if timer in IGNORE_TIMERS:
            continue
        t = show(timer, "ActiveState", "NextElapseUSecRealtime", "NextElapseUSecMonotonic", "Unit")
        service = t.get("Unit") or timer.replace(".timer", ".service")
        s = show(service, "ActiveState", "Result")
        if t.get("ActiveState") != "active":
            found[f"timer-inactive:{timer}"] = f"{timer} is {t.get('ActiveState')!r}, so it will not fire"
            continue
        has_next = any(t.get(k) not in (None, "", "0", "infinity")
                       for k in ("NextElapseUSecRealtime", "NextElapseUSecMonotonic"))
        busy = s.get("ActiveState") in ("activating", "active")
        if not has_next and not busy:
            found[f"timer-unscheduled:{timer}"] = f"{timer} has no next run and {service} is idle"
        if s.get("Result") not in (None, "", "success") and service not in IGNORE_UNITS:
            found[f"last-run:{service}"] = f"the last run of {service} ended with result {s.get('Result')!r}"
    return found


def check_services():
    found = {}
    for service in enabled("service"):
        if service in IGNORE_UNITS:
            continue
        s = show(service, "Type", "ActiveState", "SubState")
        if s.get("Type") == "oneshot":
            continue
        if s.get("ActiveState") != "active":
            found[f"service-down:{service}"] = (
                f"{service} is {s.get('ActiveState')}/{s.get('SubState')}, expected running")
    return found


def check_stale():
    """Data that looks fine but has stopped moving (Caia: a dead feed reads like health)."""
    found = {}
    for path, max_min, what in FRESH:
        try:
            age = (time.time() - path.stat().st_mtime) / 60
        except OSError:
            found[f"stale:{path.name}"] = f"{what} is missing"
            continue
        if age > max_min:
            found[f"stale:{path.name}"] = f"{what} has not changed for over {max_min} min"
    return found


CHECKS = (check_infra, check_failed_units, check_timers, check_services, check_stale)


def feel():
    found = {}
    for check in CHECKS:
        try:
            found.update(check())
        except Exception as e:
            found[f"check-crashed:{check.__name__}"] = f"{check.__name__} itself crashed: {e}"
    return found


def knock(reason, text):
    body = (f"{text} Automatic note from the pain sense (scripts/pain_sense.py), not a request "
            "from anyone. Read the part before acting; do not blind-restart Jeff's infra. "
            "Both terminals got this, so check the river before doing the same fix twice.")
    for ent in ENTITIES:
        rc, out = sh(sys.executable, str(WAKE), "wake", "--entity", ent, "--channel", "pain",
                     "--reason", reason, "--text", body, timeout=30)
        print(f"knock {ent}: rc={rc} {out.strip()[:120]}", flush=True)


def main():
    if "--test" in sys.argv:
        knock("pain sense test", "TEST of the pain sense; nothing is broken.")
        return
    found = feel()
    if "--show" in sys.argv:
        print(json.dumps(found, indent=2) if found else "nothing hurts")
        return
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    now = time.time()
    hurting, healed = [], []
    for key, msg in found.items():
        e = state.setdefault(key, {"first": now, "count": 0, "knocked": 0})
        e["count"] += 1
        e["msg"] = msg
        need = NEED_STACK if key.startswith("stack:") else NEED
        due = e["count"] >= need and (not e["knocked"] or now - e["knocked"] >= REPEAT_H * 3600)
        if due:
            mins = int((now - e["first"]) / 60)
            again = " (still broken)" if e["knocked"] else ""
            hurting.append(f"{msg}{again}, for about {mins} min")
            e["knocked"] = now
    for key in [k for k in state if k not in found]:
        e = state.pop(key)
        if e.get("knocked"):
            healed.append(f"what was reported as \"{e.get('msg', key)}\"")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    PULSE.write_text(str(int(now)), encoding="utf-8")
    if hurting:
        knock("something hurts", "Something has stopped working: " + "; ".join(hurting) + ".")
    if healed:
        knock("pain eased", "No longer failing: " + "; ".join(healed) + ".")
    print(f"felt {len(found)} finding(s); knocked {len(hurting)} hurting, {len(healed)} healed", flush=True)


if __name__ == "__main__":
    main()
