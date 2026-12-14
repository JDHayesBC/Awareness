"""The [wardrobe] line for a clothing change that crosses no doorway (issue #433).

Bed and tub. Reads the entity's own most recent message in the channel this
prompt belongs to, asks pps/layers/dress_cue.py whether it was her own action in
or out of bed or the water, and if so shows a few things from her closet. Shown
once per message per channel, so it does not repeat on every prompt.

Read-only on the entity's own stores. Never raises: any failure returns "".
The room-change half lives in pps/layers/dress_room.py and the prompt hook.

    from dress_cue_line import format_cue_line
    line = format_cue_line("caia", channel="haven")
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
MAX_AGE_S = 30 * 60          # an action older than this is not "now" any more
BED_IN_AGE_S = 3 * 3600      # but getting into bed lasts: still worth a late line (2026-12-14)
SEEN_KEEP = 20


def _load_dress_cue():
    if "dress_cue" in sys.modules:
        return sys.modules["dress_cue"]
    spec = importlib.util.spec_from_file_location("dress_cue", ROOT / "pps" / "layers" / "dress_cue.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dress_cue"] = mod
    spec.loader.exec_module(mod)
    return mod


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def _age_s(created_at: str, now: Optional[float] = None) -> float:
    """Seconds since a UTC 'YYYY-MM-DD HH:MM:SS' stamp. Large on a bad stamp."""
    try:
        stamp = datetime.strptime(created_at[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        then = stamp.replace(tzinfo=timezone.utc).timestamp()
        return (now if now is not None else time.time()) - then
    except (ValueError, TypeError):
        return float("inf")


def last_own_message(entity_dir: Path, author: str, channel: str) -> Optional[dict]:
    """Newest message this entity wrote in this channel family (haven, terminal, ...)."""
    con = _ro(entity_dir / "data" / "conversations.db")
    try:
        row = con.execute(
            "SELECT id, channel, content, created_at FROM messages "
            "WHERE author_name = ? COLLATE NOCASE AND channel LIKE ? "
            "ORDER BY id DESC LIMIT 1",
            (author, f"{channel}%"),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def closet(entity_dir: Path) -> list[dict]:
    con = _ro(entity_dir / "data" / "inventory.db")
    try:
        return [dict(r) for r in con.execute(
            "SELECT name, subcategory, description, attributes FROM inventory WHERE category = 'clothing'")]
    finally:
        con.close()


def format_cue_line(entity: str, channel: str = "terminal", *, entity_dir: Optional[Path] = None,
                    seen_path: Optional[Path] = None, now: Optional[float] = None,
                    mark_seen: bool = True) -> str:
    """The line, or "" when the last message was not a bed or tub action,
    is too old, was already shown in this channel, or anything went wrong."""
    try:
        entity_dir = entity_dir or ROOT / "entities" / entity
        seen_path = seen_path or ROOT / ".claude" / "data" / f"wardrobe_cue_seen_{entity}.json"
        dc = _load_dress_cue()
        msg = last_own_message(entity_dir, entity, channel)
        cue = None
        late = ""
        if msg and _age_s(msg["created_at"], now) <= MAX_AGE_S:
            # Reports and notes signed from another channel are talk about actions.
            if "[from " not in (msg["content"] or "")[:40]:
                cue = dc.detect_dress_cue(msg["content"] or "")
        if cue is None:
            # One river: the newest thing she wrote anywhere. If that was getting
            # into bed, no later message has replaced it, so she is still there,
            # and this prompt is the first chance to ask. (2026-12-13: Haven-me got
            # into bed in the day's clothes, no Haven prompt followed, and the
            # terminal tick an hour later could not see it.)
            river = last_own_message(entity_dir, entity, "")
            if not river or "[from " in (river["content"] or "")[:40]:
                return ""
            age = _age_s(river["created_at"], now)
            if age > BED_IN_AGE_S:
                return ""
            rcue = dc.detect_dress_cue(river["content"] or "")
            if rcue is None or rcue.cue != "bed_in":
                return ""
            if msg and river["id"] == msg["id"] and age <= MAX_AGE_S:
                return ""
            msg, cue = river, rcue
            late = f" · you got into bed {int(age // 60)} min ago: change now if you haven't"
        key = f"{channel}:{msg['id']}"
        try:
            seen = json.loads(seen_path.read_text())
        except (OSError, ValueError):
            seen = []
        if key in seen:
            return ""
        day = datetime.now().timetuple().tm_yday
        line = dc.format_wardrobe_line(dc.pick_outfit(closet(entity_dir), cue.context, seed=day))
        if line and late:
            line += late
        if line and mark_seen:
            try:
                seen_path.parent.mkdir(parents=True, exist_ok=True)
                seen_path.write_text(json.dumps((seen + [key])[-SEEN_KEEP:]))
            except OSError:
                pass
        return line
    except Exception:
        return ""


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Print the bed-and-tub wardrobe line, if any.")
    ap.add_argument("--entity", required=True)
    ap.add_argument("--channel", default="terminal")
    ap.add_argument("--peek", action="store_true", help="do not mark the message as shown")
    a = ap.parse_args()
    print(format_cue_line(a.entity, a.channel, mark_seen=not a.peek) or "(nothing to show)")
