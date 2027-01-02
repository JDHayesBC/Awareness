#!/usr/bin/env python3
"""Blank token values that the HTTP tracer wrote into daemon_traces.

Until 2027-01-02 the PPS HTTP middleware stored every request's query
parameters in daemon_traces.event_data, so a token sent in the URL was kept
there. This replaces the VALUE of any `token` parameter with [redacted] and
keeps the row. It matches on the parameter name, not on a known token string,
so old and mistyped values go too. It prints counts only, never a value.

  python3 scripts/blank_trace_tokens.py --entity caia            # dry run
  python3 scripts/blank_trace_tokens.py --entity caia --apply

Run it for your own entity only.
"""
import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Matches 'token': 'value' / "token": "value" / token=value, any case,
# with or without JSON-escaped quotes.
PAT = re.compile(
    r"""((?<![A-Za-z0-9_])token['"\\]*\s*[:=]\s*['"\\]*)([^'"\\&\s,}]*)""",
    re.IGNORECASE,
)
REDACTED = "[redacted]"


def blank(text: str):
    """Return (new_text, number_of_values_replaced)."""
    count = 0

    def sub(m):
        nonlocal count
        if m.group(2) in ("", REDACTED):
            return m.group(0)
        count += 1
        return m.group(1) + REDACTED

    return PAT.sub(sub, text), count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--entity", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    db = ROOT / "entities" / args.entity / "data" / "conversations.db"
    if not db.exists():
        print(f"no database at {db}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(db), timeout=60)
    rows = conn.execute(
        "SELECT id, event_data FROM daemon_traces "
        "WHERE event_type = 'http_hook_call' AND event_data LIKE '%token%'"
    ).fetchall()
    changes = []
    for row_id, data in rows:
        new, n = blank(data or "")
        if n:
            changes.append((new, row_id))
    print(f"[{args.entity}] http_hook_call rows mentioning token: {len(rows)}")
    print(f"[{args.entity}] rows holding a token value: {len(changes)}")
    if not args.apply:
        print("dry run: nothing written. Add --apply to blank them.")
        return 0

    with conn:
        conn.executemany(
            "UPDATE daemon_traces SET event_data = ? WHERE id = ?", changes
        )
    left = sum(
        1
        for (data,) in conn.execute(
            "SELECT event_data FROM daemon_traces "
            "WHERE event_type = 'http_hook_call' AND event_data LIKE '%token%'"
        )
        if blank(data or "")[1]
    )
    print(f"[{args.entity}] blanked {len(changes)} rows; rows still holding a value: {left}")
    return 0 if left == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
