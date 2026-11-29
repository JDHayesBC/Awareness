"""still_since.py — the "still since" sense: how long has my avatar held this seat/spot?

Display only. No nudge, no threshold, no movement. Sibling of ``pose_cache.py`` and
follows its on-disk convention: one small file per entity under
``haven/data/pose-cache/``  ->  ``still-since-<entity>.json`` (haven/data is gitignored).

Honesty about the clock is the whole point. Every record carries a ``source``:

  * ``"verb"``     — the transition was made through an sl.py verb (sit/stand/tp/go/
                     login/logout...), so ``since`` is exact.
  * ``"observed"`` — the state was first *noticed* by a read (``--check``/``still()``).
                     Nothing saw the transition, so ``since`` is only a LOWER BOUND:
                     the avatar has been like this for *at least* that long.

Stillness identity (``anchor``): the seat's LocalID if seated, otherwise region + position.
A standing avatar is "the same spot" while it stays within ``SAME_SPOT_M`` metres of the
anchor it first landed on (compared to the stored anchor, not the previous reading, so
sim jitter never resets it but a real drift away does).

Pure stdlib, no network. Every public function is exception-safe: failure degrades to
"unknown" and never raises into a verb.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_STATE_DIR_DEFAULT = Path(__file__).resolve().parents[2] / "data" / "pose-cache"

# ~2 m: wider than avatar/sim jitter, narrower than a deliberate step.
SAME_SPOT_M = 2.0

_ENTITY_RE = re.compile(r"^[a-z0-9_-]+$")


def _now() -> datetime:
    return datetime.now().astimezone()


def state_path(entity: str, state_dir: str | Path | None = None) -> Path:
    """``still-since-<entity>.json``. Entity is validated so it can't escape the dir."""
    name = (entity or "").strip().lower()
    if not _ENTITY_RE.match(name):
        raise ValueError(f"bad entity name {entity!r}")
    return Path(state_dir or _STATE_DIR_DEFAULT) / f"still-since-{name}.json"


def load(entity: str, state_dir: str | Path | None = None) -> Optional[dict]:
    """Stored state, or ``None`` if absent/unreadable."""
    try:
        data = json.loads(state_path(entity, state_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save(entity: str, state: dict, state_dir: str | Path | None = None) -> None:
    path = state_path(entity, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic: the daemon and a terminal may both write; never leave half a file.
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dist(a, b) -> float:
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def anchor_from_snapshot(snap: dict) -> dict:
    """Stillness identity from a snapshot ``{region, pos, seat, ...}``."""
    seat = snap.get("seat") or 0
    if seat:
        return {"kind": "seat", "region": snap.get("region") or "", "seat": int(seat)}
    pos = snap.get("pos")
    return {"kind": "pos", "region": snap.get("region") or "",
            "pos": [float(c) for c in pos] if pos else None}


def same_spot(a: Optional[dict], b: Optional[dict], tol: float = SAME_SPOT_M) -> bool:
    """Are two anchors the same stillness? Unknown positions never match."""
    if not a or not b or a.get("kind") != b.get("kind"):
        return False
    if (a.get("region") or "") != (b.get("region") or ""):
        return False
    if a["kind"] == "seat":
        return a.get("seat") == b.get("seat")
    if not a.get("pos") or not b.get("pos"):
        return False
    return _dist(a["pos"], b["pos"]) <= tol


def record(entity: str, snap: dict, source: str, *, now: datetime | None = None,
           state_dir: str | Path | None = None) -> dict:
    """Fold one snapshot into the stored state and return the new state.

    ``snap``: ``{in_world, region, pos, seat, label}``. If the spot is unchanged the
    original ``since``/``source`` are KEPT (a later read never upgrades or resets them);
    otherwise a new stillness begins at ``now`` with the given ``source``.
    """
    now = now or _now()
    old = load(entity, state_dir)
    if not snap.get("in_world"):
        if old and old.get("in_world") is False:
            return old                      # already known out; keep its logout record
        state = {"entity": entity, "in_world": False, "anchor": None, "label": "",
                 "since": now.isoformat(timespec="seconds"), "source": source,
                 "logged_out_at": None}
        _save(entity, state, state_dir)
        return state
    anchor = anchor_from_snapshot(snap)
    if old and old.get("in_world") and same_spot(old.get("anchor"), anchor):
        if snap.get("label") and not old.get("label"):
            old["label"] = snap["label"]
            _save(entity, old, state_dir)
        return old
    state = {"entity": entity, "in_world": True, "anchor": anchor,
             "label": snap.get("label") or "",
             "since": now.isoformat(timespec="seconds"), "source": source,
             "logged_out_at": None}
    _save(entity, state, state_dir)
    return state


def mark_logout(entity: str, *, now: datetime | None = None,
                state_dir: str | Path | None = None) -> dict:
    """A logout verb succeeded: exact logout time."""
    now = now or _now()
    stamp = now.isoformat(timespec="seconds")
    state = {"entity": entity, "in_world": False, "anchor": None, "label": "",
             "since": stamp, "source": "verb", "logged_out_at": stamp}
    _save(entity, state, state_dir)
    return state


def _fmt_elapsed(seconds: float) -> str:
    s = max(0, int(seconds))          # a stepped-back clock must not print negatives
    if s < 60:
        return "under a minute"
    m = s // 60
    d, rem = divmod(m, 1440)
    h, mm = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {mm}m"
    return f"{mm}m"


def _hhmm(iso: str, now: datetime) -> str:
    t = datetime.fromisoformat(iso).astimezone(now.tzinfo)
    if t.date() == now.date():
        return t.strftime("%H:%M")
    return t.strftime("%a %d %b %H:%M")


def describe(state: Optional[dict], *, now: datetime | None = None) -> str:
    """One honest display line. Exact for verb transitions, 'at least' for observed."""
    try:
        now = now or _now()
        if not state:
            return "still-since: unknown"
        since = datetime.fromisoformat(state["since"])
        elapsed = _fmt_elapsed((now - since).total_seconds())
        when = _hhmm(state["since"], now)
        exact = state.get("source") == "verb"
        if not state.get("in_world"):
            lo = state.get("logged_out_at")
            if lo:
                return (f"not in world (logged out {_hhmm(lo, now)}, "
                        f"{_fmt_elapsed((now - datetime.fromisoformat(lo)).total_seconds())} ago)")
            return f"not in world (first noticed {when}; logout time not recorded)"
        a = state.get("anchor") or {}
        if a.get("kind") == "seat":
            what = f"seated on {state.get('label') or 'seat #' + str(a.get('seat'))}"
        else:
            p = a.get("pos")
            at = f" at <{p[0]:.0f}, {p[1]:.0f}, {p[2]:.0f}>" if p else ""
            what = f"standing in {a.get('region') or '?'}{at}"
        if exact:
            return f"{what} since {when} ({elapsed})"
        if elapsed == "under a minute":
            return f"{what}: first seen {when}, duration unknown beyond that"
        return f"{what}: still for at least {elapsed} (first seen {when})"
    except Exception:
        return "still-since: unknown"
