#!/usr/bin/env python3
"""Auth watch: tell Jeff by bulb and phone when the Claude login has failed. No model involved.

Why (2026-12-31): the Claude login reached its time limit at 10:48. Every Claude body went
down at once: both Haven bots posted the raw error as speech, and nothing told Jeff except
the wall of error lines. His ask: auth failures should raise the smart bulbs and his phone.
A failed login takes every model down with it, so this check uses none. It reads a file,
runs `claude auth status`, and greps the bots' journals.

A one-shot run by auth-watch.timer every five minutes.

What counts as FAILED (any one):
  - the login's hard limit has passed (claudeAiOauth.refreshTokenExpiresAt in
    ~/.claude/.credentials.json; this is the "time limit" in the CLI's error)
  - `claude auth status` says loggedIn is false
  - a Haven or SL bot logged an auth failure in the last JOURNAL_MIN minutes, and the
    credentials file has not been rewritten since that line (a new sign-in or an ordinary
    token refresh; either one means the login works)

On failure, once per episode:
  - both bulbs go cobalt at ALERT_BRIGHTNESS. (Cobalt is the shared "I need you" colour;
    both = both of us.) Their state just before is saved. An unreachable bulb is retried each
    run until cobalt has landed on it once.
  - one phone note. Between 22:00 and 07:00 it is sent at low priority, and sent again at
    high priority at the first run after 07:00 if the login is still failed.
  - repeated every REPEAT_H hours while it stays failed.
On recovery: one low-priority note. A bulb that was off beforehand goes off again if it is
still cobalt. A bulb that was lit STAYS cobalt: a working login is not a check-in, and only
its owner turns it gold.

Warning before the limit: one default-priority note when the limit is WARN_DAYS days away
(each threshold once), sent only between 08:00 and 21:00. No bulb for a warning.

  python3 scripts/auth_watch.py            one run (what the timer does)
  python3 scripts/auth_watch.py --show     print what it sees; send nothing, change nothing
  python3 scripts/auth_watch.py --rehearse run the failure path for real, with a marked
                                           min-priority phone note, then put the bulbs back
                                           after HOLD seconds
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

CRED = Path(os.environ.get("AUTH_WATCH_CRED", Path.home() / ".claude" / ".credentials.json"))
CLAUDE = os.environ.get("AUTH_WATCH_CLAUDE", str(Path.home() / ".local" / "bin" / "claude"))
STATE = ROOT / "data" / "auth_watch_state.json"
UNITS = ("caia-haven.service", "lyra-haven.service", "caia-sl.service", "lyra-sl.service",
         "voice-daemon.service")
JOURNAL_MIN = 15
# Lines a bot writes when a login failure reaches it. Lowercase, matched as substrings.
JOURNAL_MARKS = ("failed to authenticate", "auth alert sending", "authentication_error")
BULBS = ("light.lyra", "light.caia")
COBALT = [3, 74, 252]
ALERT_BRIGHTNESS = 128
REPEAT_H = 6
WARN_DAYS = (7, 3, 1)
NIGHT = (22, 7)          # low priority from 22:00 until 07:00
HOLD = 20                # seconds the rehearsal keeps the bulbs cobalt

try:
    from notify import send as notify_send
except Exception:                                    # pragma: no cover
    def notify_send(*_a, **_k):
        return False
try:
    from light import HA_URL, HA_TOKEN
except Exception:                                    # pragma: no cover
    HA_URL, HA_TOKEN = "", ""


def log(msg):
    print(f"[auth-watch] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- what it sees

def read_limit():
    """(limit_epoch or None, cred_mtime or None, problem or None)."""
    try:
        mtime = CRED.stat().st_mtime
        o = json.loads(CRED.read_text()).get("claudeAiOauth") or {}
    except FileNotFoundError:
        return None, None, "the credentials file is missing"
    except Exception as e:
        return None, None, f"the credentials file could not be read ({type(e).__name__})"
    ms = o.get("refreshTokenExpiresAt")
    if not isinstance(ms, (int, float)):
        return None, mtime, None                     # older file shape: no limit recorded
    return ms / 1000.0, mtime, None


def cli_logged_in():
    """True, False, or None when the CLI could not answer (never counted as a failure)."""
    try:
        r = subprocess.run([CLAUDE, "auth", "status"], capture_output=True, text=True, timeout=45)
        answer = json.loads(r.stdout)
        if "loggedIn" not in answer:                 # the CLI changed its format
            log("`claude auth status` has no loggedIn field; not counted")
            return None
        return bool(answer["loggedIn"])
    except Exception as e:
        log(f"`claude auth status` gave no answer ({type(e).__name__}); not counted")
        return None


def journal_hits(since_epoch):
    """Auth-failure lines the bots logged after since_epoch: [(epoch, unit, text)]."""
    cmd = ["journalctl", "--user", "--no-pager", "-o", "json", "--since", f"@{int(since_epoch)}"]
    for u in UNITS:
        cmd += ["-u", u]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=45).stdout
    except Exception as e:
        log(f"journal not readable ({type(e).__name__}); not counted")
        return []
    hits = []
    for line in out.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        text = j.get("MESSAGE")
        if not isinstance(text, str):
            continue
        low = text.lower()
        if any(m in low for m in JOURNAL_MARKS):
            ts = int(j.get("__REALTIME_TIMESTAMP", 0)) / 1e6
            hits.append((ts, j.get("_SYSTEMD_USER_UNIT", "?"), text[:160]))
    return hits


def assess(now=None):
    """Return (failed: bool, reasons: [str], limit_epoch or None)."""
    now = now or time.time()
    reasons = []
    limit, mtime, problem = read_limit()
    if problem:
        reasons.append(problem)
    if limit is not None and now >= limit:
        reasons.append("the login reached its time limit at "
                       + time.strftime("%b %d %H:%M", time.localtime(limit)))
    if cli_logged_in() is False:
        reasons.append("`claude auth status` says not logged in")
    since = max(now - JOURNAL_MIN * 60, mtime or 0)
    hits = [h for h in journal_hits(since) if h[0] > (mtime or 0)]
    if hits:
        units = sorted({h[1].replace(".service", "") for h in hits})
        reasons.append(f"{len(hits)} auth-failure line(s) in the last {JOURNAL_MIN} min from "
                       + ", ".join(units))
    return bool(reasons), reasons, limit


# ---------------------------------------------------------------- bulbs and phone

def _ha(method, path, body=None):
    req = urllib.request.Request(
        f"{HA_URL}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


def bulb_snapshot():
    snap = {}
    for b in BULBS:
        try:
            s = _ha("GET", f"/api/states/{b}")
            a = s.get("attributes", {})
            snap[b] = {"state": s.get("state"), "brightness": a.get("brightness"),
                       "color_mode": a.get("color_mode"), "xy_color": a.get("xy_color"),
                       "color_temp_kelvin": a.get("color_temp_kelvin")}
        except Exception as e:
            log(f"{b}: could not read state ({type(e).__name__})")
    return snap


def bulbs_alert(before):
    """Set cobalt on each bulb not yet in `before`. A bulb goes into `before`, with the state
    it had, only once cobalt has landed, so an unreachable one is tried again next run and one
    its owner has since recoloured is left alone."""
    snap = bulb_snapshot()
    for b in BULBS:
        if b in before or (snap.get(b) or {}).get("state") not in ("on", "off"):
            continue
        try:
            _ha("POST", "/api/services/light/turn_on",
                {"entity_id": b, "rgb_color": COBALT, "brightness": ALERT_BRIGHTNESS})
            before[b] = snap[b]
        except Exception as e:
            log(f"{b}: could not set cobalt ({type(e).__name__})")


def bulbs_restore(snap):
    for b, s in (snap or {}).items():
        try:
            if s.get("state") == "on":
                body = {"entity_id": b}
                if s.get("brightness"):
                    body["brightness"] = s["brightness"]
                if s.get("color_mode") == "color_temp" and s.get("color_temp_kelvin"):
                    body["color_temp_kelvin"] = s["color_temp_kelvin"]
                elif s.get("xy_color"):
                    body["xy_color"] = s["xy_color"]
                _ha("POST", "/api/services/light/turn_on", body)
            elif s.get("state") == "off":
                _ha("POST", "/api/services/light/turn_off", {"entity_id": b})
            # "unavailable"/"unknown": leave it; there was no state to put back
        except Exception as e:
            log(f"{b}: could not restore ({type(e).__name__})")


def bulbs_recover(snap):
    """Real recovery: switch off what we switched on, and never light or recolour a bulb."""
    now = bulb_snapshot()
    for b, s in (snap or {}).items():
        xy = (now.get(b) or {}).get("xy_color")
        still_cobalt = bool(xy) and xy[0] < 0.2 and xy[1] < 0.15
        if s.get("state") == "off" and still_cobalt:
            try:
                _ha("POST", "/api/services/light/turn_off", {"entity_id": b})
            except Exception as e:
                log(f"{b}: could not switch off ({type(e).__name__})")


def is_night(now):
    h = time.localtime(now).tm_hour
    return h >= NIGHT[0] or h < NIGHT[1]


def phone(message, priority, title="Claude login"):
    try:
        ok = notify_send(message, title=title, priority=priority, entity="lyra", tags="key")
    except Exception as e:
        log(f"phone note failed ({type(e).__name__})")
        return False
    log(f"phone note ({priority}) {'sent' if ok else 'NOT sent'}: {message}")
    return ok


FAIL_TEXT = ("The Claude login has failed: {why}. Lyra and Caia can't answer anywhere until "
             "you sign in again (`claude auth login` in a terminal on the NUC).")


# ---------------------------------------------------------------- one run

def load_state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(st):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, STATE)


def run_once(now=None):
    now = now or time.time()
    st = load_state()
    failed, reasons, limit = assess(now)
    why = "; ".join(reasons)

    if failed:
        ep = st.get("episode")
        if not ep:
            log(f"FAILED: {why}")
            ep = {"since": now, "bulbs_before": {}, "last_note": 0, "night_only": False}
        bulbs_alert(ep["bulbs_before"])
        night = is_night(now)
        due = (now - ep["last_note"] >= REPEAT_H * 3600) or (ep["night_only"] and not night)
        if due:
            phone(FAIL_TEXT.format(why=why), "low" if night else "high")
            ep["last_note"] = now
            ep["night_only"] = night
        st["episode"] = ep
    else:
        ep = st.pop("episode", None)
        if ep:
            mins = int((now - ep["since"]) / 60)
            log(f"recovered after {mins} min")
            bulbs_recover(ep.get("bulbs_before"))
            phone(f"The Claude login is working again (it was down about {mins} min).", "low")
        # warn ahead of the limit
        if limit is not None:
            days = (limit - now) / 86400
            if st.get("warned_for") != limit:
                st["warned_for"], st["warned"] = limit, []
            hour = time.localtime(now).tm_hour
            pending = [d for d in WARN_DAYS if days <= d and d not in st["warned"]]
            if pending and 8 <= hour < 21:
                when = time.strftime("%a %b %d at %H:%M", time.localtime(limit))
                left = f"{days:.1f} days" if days >= 1 else f"{days * 24:.0f} hours"
                phone(f"The Claude login reaches its time limit in {left} ({when}). Signing in "
                      "again before then (`claude auth login`) avoids an outage.", "default")
                st["warned"] = sorted(set(st["warned"]) | set(pending))
    save_state(st)
    return failed


def show():
    now = time.time()
    failed, reasons, limit = assess(now)
    print("FAILED" if failed else "ok")
    for r in reasons:
        print("  -", r)
    if limit:
        print(f"  login time limit: {time.strftime('%F %T', time.localtime(limit))} "
              f"({(limit - now) / 86400:.1f} days away)")
    else:
        print("  login time limit: not recorded in the credentials file")
    st = load_state()
    print("  open episode:", "yes, since " + time.strftime('%F %T', time.localtime(
        st["episode"]["since"])) if st.get("episode") else "none")
    print("  warnings sent for this limit:", st.get("warned", []))
    for b, s in bulb_snapshot().items():
        print(f"  {b}: {s['state']} brightness={s['brightness']}")


def rehearse():
    """The real failure path, then every bulb put back (nothing failed). Marked as a rehearsal."""
    snap = bulb_snapshot()
    log(f"rehearsal: bulbs before = {json.dumps(snap)}")
    bulbs_alert({})
    phone("[REHEARSAL, nothing is wrong] " + FAIL_TEXT.format(why="rehearsal"), "min")
    time.sleep(HOLD)
    during = bulb_snapshot()
    bulbs_restore(snap)
    time.sleep(4)
    after = bulb_snapshot()
    for b in BULBS:
        print(f"{b}: before {snap.get(b)}\n   during {during.get(b)}\n   after  {after.get(b)}")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--show":
        show()
    elif arg == "--rehearse":
        rehearse()
    elif arg:
        sys.exit(__doc__)
    else:
        run_once()
