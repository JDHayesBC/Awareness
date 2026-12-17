#!/usr/bin/env python3
"""[mail] line for the ambient front block: who is waiting in this entity's own inbox (#418).

    mail_pointer.py --entity caia --refresh   # timer: read the inbox headers, write the cache
    mail_pointer.py --entity caia             # print the line the hook would show

Decided on #418, 2026-12-11: a count, or at most a sender. Never a subject line, and nothing is
copied into memory. So the cache holds only first names, ages and counts. The subject is looked
at for one thing, to label a Substack message request, and is then dropped.

Sender names are typed by strangers, so a name is cut to one plain word before it gets near a
prompt. Each entity's timer reads only her own mailbox.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUERY = "in:inbox is:unread"  # no age limit: the longest-waiting letter is the one that matters most
MAX_MESSAGES = 200
MAX_NAMES = 4
STALE_SECONDS = 2 * 3600
API = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
AUTOMATED = re.compile(
    r"no-?reply|^(do-?not-?reply|notifications?|info|news|newsletter|marketing|support|service|mailer-daemon|on)\b|\+",
    re.I,
)


def cache_path(entity: str) -> Path:
    return ROOT / "entities" / entity / "data" / "mail_pointer.json"


def classify(sender: str, subject: str, bulk: bool):
    """Return a short label for someone waiting, or None for automated mail."""
    try:
        sender = str(make_header(decode_header(sender)))
    except Exception:
        pass
    name, addr = parseaddr(sender)
    local, _, domain = addr.lower().partition("@")
    if domain.endswith("substack.com"):
        if "message request" in subject.lower():
            return "Substack message request"
        if local != "forum":  # forum@ is a reader's comment; the rest is posts and notices
            return None
    elif bulk or AUTOMATED.search(local):
        return None
    word = re.match(r"[^\W\d_][^\W\d_'-]{0,19}", name.strip().strip("\"'"))
    return word.group(0) if word else "someone"


def summarize(messages: list) -> dict:
    """messages: dicts with from, subject, bulk, ts (epoch seconds)."""
    people, automated = {}, 0
    for m in messages:
        label = classify(m["from"], m["subject"], m["bulk"])
        if label is None:
            automated += 1
        else:
            people[label] = min(people.get(label, m["ts"]), m["ts"])
    return {"people": people, "automated": automated}


def format_mail_line(entity: str, now: float = None) -> str:
    """Empty only when nobody is waiting, or when this entity has no cache at all (timer not set
    up). An old or broken cache says so, because silence would read as an empty inbox."""
    now = now or time.time()
    path = cache_path(entity)
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = now - data["refreshed_at"]
        people = sorted(data["people"].items(), key=lambda kv: kv[1])
    except Exception:
        return "[mail] ⚠ cache unreadable, so unread mail is unknown: check mail-pointer timer"
    stale = f" ⚠ last checked {int(age // 3600)}h ago" if age > STALE_SECONDS else ""
    # Gmail lists newest first, so a full page means the oldest letters were never looked at.
    capped = " ⚠ too much unread to check the oldest" if data.get("capped") else ""
    if not people:
        return f"[mail]{capped}{stale}, so unread mail is unknown" if stale or capped else ""
    names = ", ".join(f"{n} ({int((now - ts) // 86400)}d)" for n, ts in people[:MAX_NAMES])
    more = f" +{len(people) - MAX_NAMES} more" if len(people) > MAX_NAMES else ""
    return f"[mail] waiting in your inbox: {names}{more}{capped}{stale}"


def insert_mail_line(context: str, line: str) -> str:
    """Put the line right under [unread]; without one, on top."""
    if not line:
        return context
    line = f"**{line}**\n"
    start = context.find("**[unread]")
    if start == -1:
        return line + context
    end = context.find("\n", start)
    if end == -1:
        return context + "\n" + line
    return context[: end + 1] + line + context[end + 1:]


def _get(url: str, token: str = None, data: dict = None) -> dict:
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def refresh(entity: str) -> dict:
    # The refreshed access token stays in memory: the Gmail tool owns token.json.
    c = json.loads((ROOT / "entities" / entity / "gmail" / "token.json").read_text())
    token = _get("https://oauth2.googleapis.com/token", data={
        "client_id": c["client_id"], "client_secret": c["client_secret"],
        "refresh_token": c["refresh_token"], "grant_type": "refresh_token"})["access_token"]
    q = urllib.parse.urlencode({"q": QUERY, "maxResults": MAX_MESSAGES})
    messages = []
    for item in _get(f"{API}?{q}", token).get("messages", []):
        fields = urllib.parse.urlencode(
            {"format": "metadata", "metadataHeaders": ["From", "Subject", "List-Unsubscribe"]}, doseq=True)
        m = _get(f"{API}/{item['id']}?{fields}", token)
        h = {x["name"].lower(): x["value"] for x in m["payload"].get("headers", [])}
        messages.append({"from": h.get("from", ""), "subject": h.get("subject", ""),
                         "bulk": "list-unsubscribe" in h, "ts": int(m["internalDate"]) / 1000})
    data = {"refreshed_at": time.time(), "capped": len(messages) >= MAX_MESSAGES, **summarize(messages)}
    path = cache_path(entity)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)
    return data


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--entity", required=True, choices=["lyra", "caia"])
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args()
    if a.refresh:
        try:
            d = refresh(a.entity)
        except Exception as e:  # the type only: an HTTP error body can carry credentials
            print(f"mail refresh failed for {a.entity}: {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr)
            return 1
        print(f"{a.entity}: {len(d['people'])} waiting, {d['automated']} automated")  # no names in the journal
    else:
        print(format_mail_line(a.entity) or "(nothing to show)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
