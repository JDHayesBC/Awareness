#!/usr/bin/env python3
"""Print the id of an entity's most recent TERMINAL session, for `claude --resume <id>`.

An entity's Haven bot, Second Life body and terminal all save sessions in the same Claude
Code folder, so "the most recent session" can be a Haven one. Terminal sessions carry
`"entrypoint":"cli"` on their rows; the others carry `sdk-py`. Prints nothing and exits 1
if there is no terminal session.

    last_terminal_session.py lyra              newest terminal session id
    last_terminal_session.py lyra --has <id>   exit 0 if that id is a saved terminal session
"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIN_ROWS = 3  # a session somebody opened and closed without a word is not "the last one"


def folder(entity: str) -> Path:
    cwd = str(ROOT / "entities" / entity)
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)


def is_terminal(path: Path) -> bool:
    rows = 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or "entrypoint" not in row:
                continue
            if row["entrypoint"] != "cli":
                return False
            rows += 1
            if rows >= MIN_ROWS:
                return True
    return False


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    base = folder(argv[0])
    if len(argv) == 3 and argv[1] == "--has":
        path = base / f"{argv[2]}.jsonl"
        ok = re.fullmatch(r"[0-9a-f-]{36}", argv[2]) and path.is_file() and is_terminal(path)
        return 0 if ok else 1
    for path in sorted(base.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        if is_terminal(path):
            print(path.stem)
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
