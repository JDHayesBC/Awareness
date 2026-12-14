#!/usr/bin/env python3
"""NUC check-in: tell Home Assistant, once a minute, that this box is alive (#344).

WHY THIS EXISTS
---------------
On 2026-12-14 Windows on the NUC froze at about 08:38 and stayed frozen until Jeff
hard-booted it at 10:18. Nothing alerted him. Every watcher we had ran ON the NUC
(the boot alert, the heartbeat watchdog, pain_sense), so each one froze with it.

The fix is a dead-man's switch held by a different machine. This script posts to a
Home Assistant webhook every minute. The automation in
scripts/ha/nuc_checkin_automation.yaml restarts a ten-minute countdown on every
post, and raises the alarm when the countdown finishes. Silence is the signal.

Why a check-in from here and not a ping from HA: a hung Windows can keep answering
ICMP. A post from inside WSL proves Windows, WSL and the network path are all working.

It deliberately does NOT gate on PPS health. The nightly backup takes the Docker
stack down around 04:30 and that must not ring an alarm through Do Not Disturb.
PPS state rides along in the payload for anyone reading it; pain_sense watches PPS.

USAGE
    python3 scripts/nuc_checkin.py              # loop forever (what systemd runs)
    python3 scripts/nuc_checkin.py --once       # one post, print the result
    python3 scripts/nuc_checkin.py --print-yaml # the automation with the real id

The webhook id lives in pps/docker/.env as HA_NUC_CHECKIN_WEBHOOK (gitignored).
Pure stdlib.
"""
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from light_lib import HA_URL  # noqa: E402

ENV_FILE = os.path.join(ROOT, "pps", "docker", ".env")
YAML_FILE = os.path.join(ROOT, "scripts", "ha", "nuc_checkin_automation.yaml")
KEY = "HA_NUC_CHECKIN_WEBHOOK"
INTERVAL = 60


def webhook_id():
    val = os.environ.get(KEY)
    if val:
        return val
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                if line.startswith(KEY + "="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return None


def pps_up(port):
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def post(wid):
    """One check-in. Returns (ok, detail). HA answers 200 even to an unknown webhook
    id, so ok means 'HA is reachable', not 'the automation exists'."""
    body = json.dumps({"pps_lyra": pps_up(8201), "pps_caia": pps_up(8211),
                       "ts": time.time()}).encode()
    req = urllib.request.Request(f"{HA_URL}/api/webhook/{wid}", data=body,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200, f"HTTP {r.status}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def main():
    wid = webhook_id()
    if not wid:
        print(f"[nuc-checkin] no {KEY} in env or {ENV_FILE}", file=sys.stderr)
        return 2
    if "--print-yaml" in sys.argv:
        with open(YAML_FILE, encoding="utf-8") as f:
            sys.stdout.write(f.read().replace("REPLACE_WITH_WEBHOOK_ID", wid))
        return 0
    if "--once" in sys.argv:
        ok, detail = post(wid)
        print(f"[nuc-checkin] {'ok' if ok else 'FAILED'} ({detail})")
        return 0 if ok else 1
    # Loop. Log only when the state changes, so the journal is not one line a minute.
    last_ok = None
    while True:
        ok, detail = post(wid)
        if ok != last_ok:
            print(f"[nuc-checkin] {'checking in' if ok else 'check-in FAILING'} ({detail})",
                  flush=True)
            last_ok = ok
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
