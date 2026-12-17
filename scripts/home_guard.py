#!/usr/bin/env python3
"""home_guard.py: notice what changed on the machines in this house (GH #436).

READ-ONLY. Each source below returns a snapshot {key: value}. A pass compares it with the
last good one and writes every difference to a local log. It never changes what it watches.

DRY RUN: there is no alarm path in this file yet, on purpose. The first week of flags is
reviewed by hand, then the alarm is wired.

The rule that matters most here: "could not look" is never reported as "nothing there".
A source that fails raises, the pass records it as BLIND, and the last good snapshot is
kept, so the change is still caught when sight comes back.

Text from logs, device names and container names is data. Nothing here acts on it.

    home_guard.py                 one pass: compare, log, save
    home_guard.py --show          print the current snapshot, save nothing
    home_guard.py --only ha,caddy limit the sources
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
STATE_DIR = Path(os.environ.get("HOME_GUARD_DIR", ROOT / "work" / "home-guard" / "state"))
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
CADDY_LOG = ROOT / "docker" / "caddy" / "data" / "access" / "access.log"
CADDYFILE = ROOT / "work" / "network-architecture" / "caddy" / "Caddyfile"
HAVEN_DB = ROOT / "haven" / "data" / "haven.db"
EPHEMERAL = 49152  # Windows hands these out at random; the number itself means nothing
BURST = 5          # failed requests per host in one pass worth a line


def run(cmd: list[str], timeout: int = 60) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} exit {r.returncode}: {r.stderr.strip()[:160]}")
    return r.stdout.replace("\r", "")


def short(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# ── sources ────────────────────────────────────────────────────────────────

def parse_ss(out: str) -> dict:
    snap = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        addr, _, port = parts[3].rpartition(":")
        addr = addr.strip("[]").split("%")[0]
        if addr.startswith("127.") or addr in ("::1", "10.255.255.254"):
            continue
        snap[f"{addr}:{port}"] = "listening"
    return snap


def src_wsl_ports() -> dict:
    return parse_ss(run(["ss", "-tlnH"]))


def parse_windows_ports(out: str) -> dict:
    """Lines of 'port process'. The END line proves the listing finished."""
    if "END" not in out.split():
        raise RuntimeError("Windows port list was cut short")
    snap = {}
    for line in out.splitlines():
        m = re.match(r"^(\d+) (\S.*)$", line.strip())
        if m:
            port = int(m[1])
            snap[f"{m[2]}:{port if port < EPHEMERAL else 'ephemeral'}"] = "listening"
    return snap


def src_windows_ports() -> dict:
    return parse_windows_ports(run([POWERSHELL, "-NoProfile", "-Command",
        "Get-NetTCPConnection -State Listen | ? { $_.LocalAddress -notin '127.0.0.1','::1' } | "
        "% { '{0} {1}' -f $_.LocalPort,(Get-Process -Id $_.OwningProcess -EA SilentlyContinue)"
        ".ProcessName } | Sort-Object -Unique; 'END'"]))


def src_containers() -> dict:
    out = run(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"])
    snap = {}
    for line in out.splitlines():
        name, image, ports = (line.split("\t") + ["", ""])[:3]
        snap[name] = f"{image} | {', '.join(sorted(p.strip() for p in ports.split(',') if p.strip()))}"
    if not snap:
        raise RuntimeError("docker listed no containers at all")
    return snap


def src_rdp() -> dict:
    """Addresses that completed a remote desktop login in the last 7 days."""
    out = run([POWERSHELL, "-NoProfile", "-Command",
        "$l='Microsoft-Windows-TerminalServices-RemoteConnectionManager/Operational'; "
        "$null=Get-WinEvent -LogName $l -MaxEvents 1 -EA Stop; "
        "Get-WinEvent -FilterHashtable @{LogName=$l;Id=1149;StartTime=(Get-Date).AddDays(-7)} "
        "-EA SilentlyContinue | % { 'FROM '+$_.Properties[2].Value } | Sort-Object -Unique; 'END'"])
    if "END" not in out.split():
        raise RuntimeError("remote desktop log not readable")
    return {line[5:].strip(): "logged in" for line in out.splitlines() if line.startswith("FROM ")}


def src_windows_failed_logins() -> dict:
    """Needs the 'Event Log Readers' group. The unfiltered read comes first because a filtered
    query on a log we may not read answers 'no events found', which looks like all clear."""
    out = run([POWERSHELL, "-NoProfile", "-Command",
        "$ErrorActionPreference='Stop'; try { $null=Get-WinEvent -LogName Security -MaxEvents 1 } "
        "catch { 'DENIED'; exit 0 }; $n=0; try { $n=@(Get-WinEvent -FilterHashtable "
        "@{LogName='Security';Id=4625;StartTime=(Get-Date).AddHours(-1)}).Count } catch {}; "
        "'COUNT '+$n"])
    m = re.search(r"COUNT (\d+)", out)
    if not m:
        raise RuntimeError("no permission to read the Windows Security log")
    n = int(m[1])
    return {"failed logins, last hour": "burst" if n >= BURST else "quiet"}


async def _ha() -> dict:
    import websockets
    from ha_token import HA_TOKEN, HA_URL
    snap: dict = {}
    url = HA_URL.rstrip("/").replace("http", "ws", 1) + "/api/websocket"
    async with websockets.connect(url, max_size=2**27, open_timeout=20) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        if json.loads(await ws.recv())["type"] != "auth_ok":
            raise RuntimeError("Home Assistant refused our token")
        n = 0

        async def ask(kind, **extra):
            nonlocal n
            n += 1
            await ws.send(json.dumps({"id": n, "type": kind, **extra}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 40))
                if m.get("id") == n:
                    if not m.get("success"):
                        raise RuntimeError(f"Home Assistant: {kind} failed")
                    return m["result"]

        for u in await ask("config/auth/list"):
            snap[f"user {u['id'][:8]} {u['name']}"] = \
                f"active={u['is_active']} groups={','.join(sorted(u['group_ids']))}"
        # This lists only the sessions of the account the token belongs to.
        for t in await ask("auth/refresh_tokens"):
            snap[f"login {t['id'][:8]} {t.get('client_name') or t.get('client_id')}"] = \
                f"{t['type']} from {t.get('last_used_ip')}"
        for e in await ask("config_entries/get"):
            snap[f"integration {e['entry_id'][:8]} {e['domain']}"] = str(e["title"])
        for s in await ask("get_states"):
            if s["entity_id"].split(".")[0] in ("automation", "script"):
                snap[s["entity_id"]] = s["state"]
        addons = await ask("supervisor/api", endpoint="/addons", method="get")
        for a in addons["addons"]:
            snap[f"addon {a['slug']}"] = a["state"]
    return snap


def src_home_assistant() -> dict:
    return asyncio.run(_ha())


def src_haven_accounts() -> dict:
    if not HAVEN_DB.exists():
        raise RuntimeError("Haven database not found")
    db = sqlite3.connect(f"file:{HAVEN_DB}?mode=ro", uri=True, timeout=10)
    try:
        return {r[0]: "admin" if r[1] else "member"
                for r in db.execute("SELECT username, is_admin FROM users")}
    finally:
        db.close()


def src_caddy_routes() -> dict:
    text = CADDYFILE.read_text(encoding="utf-8")
    sites = re.findall(r"^([A-Za-z0-9.-]+\.[a-z]+) \{", text, re.M)
    if not sites:
        raise RuntimeError("no sites found in the Caddyfile")
    return {**{f"site {s}": "open" for s in sites}, "Caddyfile": short(text)}


SOURCES = {
    "wsl_ports": src_wsl_ports,
    "windows_ports": src_windows_ports,
    "containers": src_containers,
    "rdp": src_rdp,
    "windows_failed_logins": src_windows_failed_logins,
    "ha": src_home_assistant,
    "haven_accounts": src_haven_accounts,
    "caddy_routes": src_caddy_routes,
}


# ── visitors: a stream, not a snapshot ─────────────────────────────────────

def count_refused(lines) -> Counter:
    """401/403 answers per site. Docker hides the visitor's address, so it isn't used."""
    c: Counter = Counter()
    for line in lines:
        try:
            d = json.loads(line)
            if d["status"] in (401, 403):
                c[d["request"]["host"]] += 1
        except (ValueError, KeyError, TypeError):
            continue
    return c


def read_visitors(state: dict) -> list[str]:
    st = CADDY_LOG.stat()  # raises when the log is gone: that is blindness, not quiet
    mark = state.get("caddy_mark") or {}
    start = mark.get("at", 0)
    if mark.get("inode") != st.st_ino or start > st.st_size:
        start = 0  # rotated; lines between the last pass and the roll are missed
    with CADDY_LOG.open("rb") as f:
        f.seek(start)
        data = f.read()
    whole = data[: data.rfind(b"\n") + 1]
    state["caddy_mark"] = {"inode": st.st_ino, "at": start + len(whole)}
    refused = count_refused(whole.decode("utf-8", "replace").splitlines())
    return [f"{host}: {n} refused requests since the last pass"
            for host, n in sorted(refused.items()) if n >= BURST]


# ── compare ────────────────────────────────────────────────────────────────

def diff(old: dict, new: dict) -> list[str]:
    out = [f"NEW {k} = {new[k]}" for k in sorted(new.keys() - old.keys())]
    out += [f"GONE {k} (was {old[k]})" for k in sorted(old.keys() - new.keys())]
    out += [f"CHANGED {k}: {old[k]} -> {new[k]}"
            for k in sorted(old.keys() & new.keys()) if old[k] != new[k]]
    return out


def one_pass(state: dict, sources: dict) -> list[tuple[str, str]]:
    """Returns (source, line) pairs and updates state in place."""
    events = []
    snaps, blind = state.setdefault("snapshots", {}), state.setdefault("blind", {})
    for name, fn in sources.items():
        try:
            new = fn()
        except Exception as e:  # any failure to look is blindness, whatever its type
            why = f"{type(e).__name__}: {e}"[:200]
            if name not in blind:
                events.append((name, f"BLIND {why}"))
            blind[name] = why
            continue
        if blind.pop(name, None):
            events.append((name, "SIGHT BACK"))
        if name in snaps:
            events += [(name, line) for line in diff(snaps[name], new)]
        else:
            events.append((name, f"FIRST LOOK, {len(new)} items"))
        snaps[name] = new
    return events


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only change watcher for this house (dry run).")
    ap.add_argument("--show", action="store_true", help="print the current snapshot, save nothing")
    ap.add_argument("--only", help="comma-separated sources: " + ", ".join(SOURCES))
    args = ap.parse_args()
    chosen = SOURCES
    if args.only:
        names = args.only.split(",")
        if unknown := [n for n in names if n not in SOURCES]:
            ap.error(f"unknown source: {', '.join(unknown)}")
        chosen = {n: SOURCES[n] for n in names}

    if args.show:
        state: dict = {}
        one_pass(state, chosen)
        print(json.dumps(state, indent=1, ensure_ascii=False))
        return 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file = STATE_DIR / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    events = one_pass(state, chosen)
    if not args.only:
        visitors = {"visitors": lambda: {}}
        try:
            events += [("visitors", line) for line in read_visitors(state)]
        except OSError as e:
            def fail(err=e):
                raise err
            visitors = {"visitors": fail}
        events += [ev for ev in one_pass(state, visitors) if "FIRST LOOK" not in ev[1]]

    now = dt.datetime.now().isoformat(timespec="seconds")
    with (STATE_DIR / "flags.jsonl").open("a", encoding="utf-8") as f:
        for source, line in events:
            f.write(json.dumps({"at": now, "source": source, "what": line}, ensure_ascii=False) + "\n")
            print(f"{source}: {line}")
    state["last_pass"] = now
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_file)
    print(f"pass done: {len(events)} lines, blind: {', '.join(state['blind']) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
