#!/usr/bin/env python3
"""DRAFT, not wired in. The NAS half of a power cut: ask it to shut down, and check on it.

  nas_power.py status      is the NAS answering, and will it come back unaided?
  nas_power.py shutdown    ask DSM for a clean shutdown (returns at once; DSM takes minutes)

Dry run unless --go is given. Standard library only, so it runs from the Windows
scheduled task's bare WSL environment the same way ups_power.py does.

Waking the NAS is NOT here. A wake packet from WSL may never reach the LAN, so that is
scripts/ups_windows/wake-nas.ps1, sent from Windows.

Never tested for real: `shutdown --go` has not been run. See work/ups-shutdown/nas-step.md.
"""
import argparse
import json
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / "secrets" / "nas.env"
MARKER = ROOT / "work" / "ups-shutdown" / "nas_down_by_us.json"   # read by wake-nas.ps1
CTX = ssl._create_unverified_context()    # DSM's self-signed certificate, on our own LAN
SESSION = "ups-power"


def settings():
    """Everything in secrets/nas.env. Never printed."""
    d = {}
    for line in ENV.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            d[k] = v.strip().strip('"').strip("'")
    return d


CFG = settings() if ENV.exists() else {}
HOST, PORT = CFG.get("NAS_HOST", ""), int(CFG.get("NAS_PORT", 5001))   # address is by DHCP today
BASE = f"https://{HOST}:{PORT}/webapi/entry.cgi"


def login_pair(who):
    return CFG[f"NAS_{who}_USER"], CFG[f"NAS_{who}_PASSWORD"]


def call(params, limit, sid=None):
    if sid:
        params = dict(params, _sid=sid)
    req = urllib.request.Request(BASE, data=urllib.parse.urlencode(params).encode())
    with urllib.request.urlopen(req, context=CTX, timeout=limit) as r:
        return json.loads(r.read())


def answering(limit=3):
    """True if DSM's port accepts a connection. Says nothing about the disks."""
    try:
        with socket.create_connection((HOST, PORT), timeout=limit):
            return True
    except OSError:
        return False


def session(who, limit):
    user, password = login_pair(who)
    r = call({"api": "SYNO.API.Auth", "version": 6, "method": "login", "account": user,
              "passwd": password, "session": SESSION, "format": "sid"}, limit)
    if not r.get("success"):
        raise RuntimeError(f"login refused: {r.get('error')}")
    return r["data"]["sid"]


def status(a):
    if not answering():
        print(f"NAS not answering on {HOST}:{PORT}")
        return 1
    sid = session(a.who, a.limit)
    try:
        r = call({"api": "SYNO.Core.Hardware.PowerRecovery", "version": 1, "method": "get"}, a.limit, sid)
    finally:
        call({"api": "SYNO.API.Auth", "version": 6, "method": "logout", "session": SESSION}, a.limit, sid)
    d = r.get("data", {})
    print(f"NAS answering. restart after power loss: {d.get('rc_power_config')}   "
          f"wake on LAN: {d.get('wol1')} / {d.get('wol2')}")
    return 0 if r.get("success") else 1


def shutdown(a):
    if not a.go:
        print(f"  would ask DSM at {HOST} to shut down (max {a.limit}s), as NAS_{a.who}_USER")
        return 0
    if not answering():
        # Off, a changed address and a dead switch all look like this, so it is a failure.
        print(f"NAS not answering on {HOST}:{PORT}; could not ask it to shut down")
        return 1
    sid = session(a.who, a.limit)
    # No logout afterwards: DSM is going down and the session dies with it.
    try:
        MARKER.write_text(json.dumps({"asked_at": time.strftime("%Y-%m-%dT%H:%M:%S")}))
    except OSError:
        pass                           # without it the NAS is not woken at boot; logged by the caller
    try:
        r = call({"api": "SYNO.Core.System", "version": 1, "method": "shutdown"}, a.limit, sid)
    except OSError as e:
        # DSM may hang up before it answers. Asked, but not confirmed.
        print(f"DSM shutdown asked; the connection ended before an answer ({type(e).__name__})")
        return 0
    print(f"DSM shutdown asked: {'accepted' if r.get('success') else 'REFUSED ' + json.dumps(r.get('error'))}")
    return 0 if r.get("success") else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["status", "shutdown"])
    p.add_argument("--go", action="store_true", help="really do it (default: dry run)")
    p.add_argument("--who", default="CAIA", help="which NAS_<WHO>_* login in secrets/nas.env")
    p.add_argument("--limit", type=int, default=5,
                   help="seconds allowed per network call (3 s probe + two calls must fit NAS_S)")
    a = p.parse_args(argv)
    if not HOST:
        print(f"NAS step failed: no NAS_HOST in {ENV}")
        return 1
    try:
        return {"status": status, "shutdown": shutdown}[a.command](a)
    except Exception as e:             # a failure here must never stop the NUC's own shutdown
        print(f"NAS step failed: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
