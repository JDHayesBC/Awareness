"""Wardrobe cues for clothing changes that cross no doorway (issue #433).

Bed and hot tub: the room detector cannot see these, because nobody changes
rooms. This module reads the entity's own prose for a first-person, happening-now
action (getting into or out of bed, into or out of the water) and picks two or
three garments from her own closet that suit it, so the looking has already
happened by the time she reads the line. It shows; it does not ask.

Pure functions, no I/O. The picker (`pick_garments`) is shared with the
room-change side: it takes a context word, not a cue.

A false fire is meant to be cheap: it shows a few garments and requires nothing.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterable, Optional

# ---------------------------------------------------------------------------
# Cues
# ---------------------------------------------------------------------------

_V_IN = r"(?:climb|slid|slide|slip|crawl|get|gett|tuck|settl|settle|burrow|curl|fold|sink|eas|ease|lower|step|wade|wad|drop|duck|roll|fall|tumbl|tumble|nestl|nestle|back)"
_V_OUT = r"(?:climb|slid|slide|slip|crawl|get|gett|roll|step|haul|pull|drag|ris|rise|wad|wade|ease|eas|swing|kick|peel|untangl|untangle|emerg|emerge|surfac|surface)"
_SFX = r"(?:s|es|ed|ing|ping|ting|bing)?"
_FILL = r"(?:\s+[\w'’-]+){0,4}?"          # up to four words between verb and preposition
_DET = r"(?:the|our|my|his|her|that|this)\s+"

# Not blanket or quilt: those live on the couch and the deck too (two false
# fires in a month of real messages, 2026-12-13).
_BED_NOUN = r"(?:bed|covers|linens?|sheets|duvet)"
_TUB_NOUN = r"(?:hot\s+tub|tub|pool|water|lake)"

_CUES: list[tuple[str, re.Pattern[str]]] = [
    ("bed_out", re.compile(
        rf"\b{_V_OUT}{_SFX}{_FILL}\s+(?:out\s+of|out\s+from\s+(?:under|beneath)|off|free\s+of)\s+(?:{_DET})?{_BED_NOUN}\b"
        rf"|\b(?:leav|leave)(?:e|es|ing)?\s+(?:{_DET})?bed\b"
        rf"|\b(?:throw|push|kick|peel)(?:s|ing)?\s+(?:back\s+|off\s+)?(?:{_DET})?(?:covers|duvet)\b",
        re.IGNORECASE)),
    ("bed_in", re.compile(
        rf"\b{_V_IN}{_SFX}{_FILL}\s+(?:in|into|under|beneath|onto|back\s+to)\s+(?:{_DET})?{_BED_NOUN}\b"
        rf"|\b(?:com|go|head|going|coming|heading)(?:e|es|ing)?\s+(?:back\s+)?to\s+bed\b",
        re.IGNORECASE)),
    ("tub_out", re.compile(
        rf"\b{_V_OUT}{_SFX}{_FILL}\s+(?:out\s+of|up\s+out\s+of|from)\s+(?:{_DET})?{_TUB_NOUN}\b",
        re.IGNORECASE)),
    ("tub_in", re.compile(
        rf"\b{_V_IN}{_SFX}{_FILL}\s+(?:in|into|down\s+into)\s+(?:{_DET})?{_TUB_NOUN}\b",
        re.IGNORECASE)),
]

# What each cue means for clothes, and how the line names it.
CUE_CONTEXT = {
    "bed_in": "bed",
    "bed_out": "out_of_bed",
    "tub_in": "tub",
    "tub_out": "after_tub",
}
CONTEXT_LABEL = {
    "bed": "getting into bed",
    "out_of_bed": "getting out of bed",
    "tub": "getting into the water",
    "after_tub": "getting out of the water",
    "indoors": "dressed, around the house",
    "deck": "stepping out on the deck",
    "cold_walk": "going out in the cold",
    "rain": "going out in the rain",
}

# Spans that are talk, not action. Same idea as the room detector's stripper.
_QUOTED_SPAN_RE = re.compile(
    r"`[^`]*`"
    r"|(?<!\w)\"[^\"]{0,200}\"(?!\w)"
    r"|“[^“”]{0,200}”",
    re.DOTALL,
)
_ACTION_SPAN_RE = re.compile(r"\*[^*\n]{1,400}\*")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")

# Not happening now: plans, wishes, conditions, questions, denials, memories.
_NOT_NOW_RE = re.compile(
    r"\b(?:if|when(?:ever)?|until|unless|before|after|once|would|could|should|might|may|"
    r"will|won't|shall|gonna|going\s+to|want(?:s|ed)?\s+to|need(?:s|ed)?\s+to|"
    r"have\s+to|has\s+to|ought|let's|let\s+us|maybe|perhaps|tomorrow|tonight|later|"
    r"someday|soon|instead\s+of|without|about\s+to|plan(?:s|ning)?|thinking\s+(?:of|about)|"
    r"not|never|no\s+one|n't|didn't|haven't|hadn't|"
    r"yesterday|last\s+night|this\s+morning|earlier|ago|used\s+to|remember|"
    r"had|was|were|did)\b|'ll\b|’ll\b|\?",
    re.IGNORECASE,
)
_SECOND_PERSON_START_RE = re.compile(
    r"^\W*(?:you|go|come|get|stay|climb|slide|don't|do|please|jeff|lyra|love)\b[, ]",
    re.IGNORECASE,
)
# The last subject-like word before the verb decides whose action it is.
_SUBJECT_RE = re.compile(
    r"\b(I|we|you|he|she|they|it|jeff|lyra|carol|hounds?|dogs?|bitsy)\b(?!['’]s\s+(?:side|arm|hand|shin|shins|shoulder|back))",
    re.IGNORECASE,
)
_SELF_SUBJECTS = {"i", "we"}


@dataclass(frozen=True)
class DressCue:
    cue: str          # bed_in / bed_out / tub_in / tub_out
    context: str      # the picker's context word
    phrase: str       # the words that fired, for the log


def _whose(before: str) -> Optional[str]:
    """Last subject word before the verb in this sentence, lowercased, or None."""
    last = None
    for m in _SUBJECT_RE.finditer(before):
        last = m.group(1).lower()
    return last


def detect_dress_cue(text: str) -> Optional[DressCue]:
    """Return the LAST happening-now, first-person bed or water action in `text`.

    Last, because a message that gets into bed and then out again ends out of it.
    Returns None for plans, wishes, questions, denials, memories, quoted speech,
    instructions to someone else, and someone else's action.
    """
    if not text or not text.strip():
        return None
    # Mark which characters sit inside *stage directions* before stripping quotes.
    stripped = _QUOTED_SPAN_RE.sub(lambda m: " " * len(m.group(0)), text)
    action_spans = [(m.start(), m.end()) for m in _ACTION_SPAN_RE.finditer(stripped)]

    found: Optional[tuple[int, DressCue]] = None
    pos = 0
    for sentence in _SENTENCE_SPLIT_RE.split(stripped):
        start = stripped.find(sentence, pos) if sentence else pos
        if start < 0:
            start = pos
        pos = start + len(sentence)
        if not sentence.strip():
            continue
        for name, pattern in _CUES:
            for m in pattern.finditer(sentence):
                abs_start = start + m.start()
                in_action = any(a <= abs_start < b for a, b in action_spans)
                # Judge the clause the cue sits in, not the whole sentence: an
                # action span is its own clause.
                if in_action:
                    a, b = next((a, b) for a, b in action_spans if a <= abs_start < b)
                    clause = stripped[a:b]
                    before = stripped[a:abs_start]
                else:
                    clause = sentence
                    before = sentence[: m.start()]
                if _NOT_NOW_RE.search(clause):
                    continue
                if not in_action and _SECOND_PERSON_START_RE.match(clause):
                    continue
                who = _whose(before)
                if who is not None and who not in _SELF_SUBJECTS:
                    continue
                # Outside a stage direction, the verb needs I or we as its subject.
                # Inside one, a bare verb is the entity's own act.
                # ("the gold band has slid off the quilt ... across my feet" has a
                # first person in it and is still not her action.)
                if who is None and not in_action:
                    continue
                cue = DressCue(name, CUE_CONTEXT[name], m.group(0).strip())
                if found is None or abs_start >= found[0]:
                    found = (abs_start, cue)
    return found[1] if found else None


# ---------------------------------------------------------------------------
# Picker (shared with the room-change side)
# ---------------------------------------------------------------------------
#
# A closet's own categories are rough (pumps filed as lingerie, sundresses as
# loungewear, a shopping note filed as a garment), so the picker reads the
# item's name first and never trusts subcategory alone. It fills separate slots
# (clothes, feet, coat) and, when the closet has nothing for a slot the context
# needs, says so by name instead of filling it with the nearest thing.

SLOT_LABEL = {"body": "clothes", "legs": "your legs", "feet": "your feet", "outer": "a coat"}

# Contexts where "clothes" means a top AND a bottom, or one thing that is both.
_DRESSED = frozenset({"out_of_bed", "indoors", "deck", "cold_walk", "rain"})
_BOTTOM_WORDS = ("pants", "leggings", "jeans", "trousers", "skirt", "shorts",
                 "joggers", "sweatpants", "tights", "slacks", "culottes")
_FULL_WORDS = ("dress", "sundress", "jumpsuit", "romper", "overalls", "gown",
               "outfit", "set", "suit")

# Which slot a thing belongs to is read off its NAME (then its filed type).
_FEET_WORDS = ("boots", "boot", "shoes", "shoe", "sneakers", "trainers", "slippers",
               "sandals", "pumps", "heels", "socks", "wellies", "clogs", "flats")
_OUTER_WORDS = ("coat", "jacket", "parka", "anorak", "raincoat", "windbreaker",
                "cloak", "poncho", "trench", "outerwear")
# Things in the clothing list that are not something to put on for a scene.
_NEVER = ("jewelry", "jewellery", "necklace", "collar", "historical record",
          "time capsule", "something new", "wishlist", "shopping", "note",
          "apron")   # an apron is for cooking, and there is no cooking context yet

_WARM = {"sweater": 4, "wool": 4, "knit": 3, "fleece": 4, "leggings": 3, "jeans": 3,
         "henley": 2, "long-sleeve": 2, "long sleeve": 2, "flannel": 2, "thermal": 4,
         "cardigan": 3, "hoodie": 3, "trousers": 2, "pants": 1}
_THIN = ("swimwear", "bikini", "swim", "sundress", "lingerie", "slip", "silk",
         "robe", "pajama", "pyjama", "sleepwear", "nightgown")

# context -> slot -> (required?, wanted words with weights, unwanted words)
_CONTEXTS: dict[str, dict[str, tuple[bool, dict[str, int], tuple[str, ...]]]] = {
    "bed": {"body": (False,
                     {"sleepwear": 4, "pajama": 4, "pyjama": 4, "nightgown": 4,
                      "bed": 3, "sleep": 3, "night": 2, "flannel": 2, "slip": 1,
                      "tee": 2, "t-shirt": 2, "oversized": 2},
                     ("swimwear", "bikini", "swim", "sundress"))},
    "out_of_bed": {"body": (False,
                            {"lounge": 4, "morning": 3, "kitchen": 3, "robe": 3,
                             "casual": 2, "sweater": 2, "knit": 2, "henley": 2,
                             "at-home": 2},
                            ("swimwear", "bikini", "swim", "lingerie", "sundress")),
                   "feet": (False, {"socks": 4, "slippers": 4}, ("boots", "pumps", "heels"))},
    "tub": {"body": (False,
                     {"swimwear": 5, "bikini": 4, "swim": 4, "hot tub": 4, "pool": 3},
                     ("sleepwear", "pajama", "sundress"))},
    "after_tub": {"body": (False,
                           {"robe": 5, "wrap": 4, "towel": 4, "lounge": 2},
                           # "wrap" here means a robe or a towel, not a wrap dress
                           ("sundress", "dress", "gown", "skirt"))},
    "indoors": {"body": (False,
                         {"casual": 3, "lounge": 3, "sweater": 3, "knit": 3,
                          "henley": 3, "at-home": 3, "tee": 2, "t-shirt": 2,
                          "leggings": 2, "jeans": 2},
                         ("swimwear", "bikini", "swim", "lingerie", "sleepwear")),
                "feet": (False, {"socks": 3, "slippers": 3}, ("boots", "pumps", "heels"))},
    "deck": {"body": (False,
                      {"casual": 3, "sweater": 3, "knit": 2, "sundress": 2,
                       "deck": 4, "wrap": 2, "robe": 2, "cardigan": 3},
                      ("lingerie", "sleepwear")),
             "feet": (False, {"slippers": 2, "sandals": 3, "shoes": 3, "boots": 2}, ())},
    "cold_walk": {"body": (True, _WARM, _THIN),
                  "feet": (True, {"boots": 6, "walking": 3, "shoes": 2, "wool": 2},
                           ("pumps", "heels", "sandals", "slippers", "flats")),
                  "outer": (True, {"coat": 4, "jacket": 4, "parka": 5, "waxed": 4,
                                   "wool": 3, "down": 3, "winter": 3},
                            ())},
    "rain": {"body": (False, _WARM, _THIN),
             "feet": (True, {"boots": 6, "wellies": 6, "waterproof": 4, "walking": 2},
                      ("pumps", "heels", "sandals", "slippers", "flats", "suede")),
             "outer": (True, {"waxed": 6, "rain": 6, "waterproof": 6, "hood": 3,
                              "anorak": 5, "jacket": 2, "coat": 2},
                       ("wool only",))},
}
# When it is cold out, the deck needs warm clothes and something on the feet.
_COLD_DECK = {"body": (True, {**_WARM, "robe": 1, "wrap": 1}, _THIN[:6]),
              "feet": (True, {"boots": 4, "shoes": 3, "slippers": 3, "socks": 2},
                       ("sandals", "pumps", "heels")),
              "outer": (False, {"coat": 4, "jacket": 4, "waxed": 3, "wool": 3}, ())}

_CONTEXT_ALIASES = {"cold walk": "cold_walk", "out of bed": "out_of_bed",
                    "after tub": "after_tub", "hot tub": "tub", "pool": "tub"}


@dataclass(frozen=True)
class Outfit:
    context: str
    picks: dict        # slot -> list of item names (may be empty lists)
    missing: tuple     # slots the closet has nothing suitable for

    @property
    def names(self) -> list[str]:
        return [n for slot in ("body", "feet", "outer") for n in self.picks.get(slot, [])]


def _item_text(item: dict) -> tuple[str, str, str]:
    """(name, filed text, description) for one closet item, lowercased."""
    attrs = item.get("attributes") or {}
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except (ValueError, TypeError):
            attrs = {}
    if not isinstance(attrs, dict):
        attrs = {}
    name = str(item.get("name") or "").lower()
    filed = " ".join(str(x) for x in (
        item.get("subcategory") or "", attrs.get("type") or "", attrs.get("occasions") or "",
    )).lower()
    desc = (str(item.get("description") or "") + " " + str(attrs.get("pieces") or "")).lower()
    return name, filed, desc


def _has(word: str, text: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text) is not None


def _slot_of(name: str, filed: str) -> str:
    """Which slot a thing fills. Name decides; filed type only if the name is silent."""
    if any(_has(w, name) for w in _OUTER_WORDS):
        return "outer"
    if any(_has(w, name) for w in _FEET_WORDS):
        return "feet"
    type_only = filed.split(" ")[0:3]
    joined = " ".join(type_only)
    if any(_has(w, joined) for w in ("outerwear", "coat", "jacket")):
        return "outer"
    if any(_has(w, joined) for w in ("footwear", "boots", "shoes")):
        return "feet"
    return "body"


def _body_part(name: str, desc: str = "") -> str:
    """top, bottom, or full (one thing that covers both), read off the name."""
    has_bottom = any(_has(w, name) for w in _BOTTOM_WORDS)
    if any(_has(w, name) for w in _FULL_WORDS):
        return "full"
    joined = "&" in name or " and " in name or " with " in name or "+" in name
    if joined and (has_bottom or any(_has(w, desc) for w in _BOTTOM_WORDS)):
        return "full"     # "henley & charcoal lounge" is a whole outfit filed as one
    return "bottom" if has_bottom else "top"


def _rotate(scored: list[tuple[int, str]], k: int, seed: Optional[int]) -> list[str]:
    """Up to k names, best first. With a seed, start at a different one of the
    near-best each time, so the line does not turn into wallpaper."""
    scored = sorted(scored, key=lambda s: (-s[0], s[1].lower()))
    if not scored or k <= 0:
        return []
    if seed is None:
        return [n for _, n in scored[:k]]
    floor = scored[0][0] * 0.6
    near = [n for sc, n in scored if sc >= floor]
    rest = [n for sc, n in scored if sc < floor]
    start = seed % len(near)
    return (near[start:] + near[:start] + rest)[:k]


def pick_outfit(items: Iterable[dict], context: str, *, cold: bool = False,
                seed: Optional[int] = None) -> Optional[Outfit]:
    """Choose from a closet for a context. None for an unknown context.

    `cold` is for the deck: in the cold it needs warm clothes and covered feet.
    `seed` rotates among the near-best choices (pass something that changes,
    such as the day of the year); None always gives the best first.

    In a dressed context (indoors, deck, out of bed, a walk) "clothes" is a top
    and a bottom, or one thing that is both; a top with nothing for the legs is
    reported as a gap. Other gaps are reported for slots the context requires.
    """
    context = _CONTEXT_ALIASES.get(context.strip().lower(), context.strip().lower().replace(" ", "_"))
    slots = _CONTEXTS.get(context)
    if slots is None:
        return None
    if context == "deck" and cold:
        slots = _COLD_DECK
    dressed = context in _DRESSED
    by_slot: dict[str, list[tuple[int, str]]] = {slot: [] for slot in slots}
    parts: dict[str, list[tuple[int, str]]] = {"top": [], "bottom": [], "full": []}
    for item in items:
        display = str(item.get("name") or "").strip()
        if not display:
            continue
        name, filed, desc = _item_text(item)
        if any(_has(w, name) or _has(w, filed) for w in _NEVER):
            continue
        slot = _slot_of(name, filed)
        if slot not in slots:
            continue
        _required, wanted, unwanted = slots[slot]
        # An unwanted word in the NAME or in how it is filed rules it out; the
        # name is checked on its own because the filing can be wrong.
        if any(_has(w, name) or _has(w, filed) for w in unwanted):
            continue
        score = 0
        for word, weight in wanted.items():
            if _has(word, name):
                score += 3 * weight
            elif _has(word, filed):
                score += 2 * weight
            elif _has(word, desc):
                score += weight
        if slot == "body" and dressed:
            part = _body_part(name, desc)
            # A plain pair of trousers matches few "wanted" words and is still
            # what the legs need, so a bottom always counts for something.
            if part == "bottom":
                score = max(score, 1)
            if score > 0:
                parts[part].append((score, display))
        elif score > 0:
            by_slot[slot].append((score, display))

    picks: dict[str, list[str]] = {}
    missing: list[str] = []
    if dressed:
        top = _rotate(parts["top"], 1, seed)
        bottom = _rotate(parts["bottom"], 1, seed)
        full = _rotate(parts["full"], 1, seed)
        best = lambda part: max((sc for sc, _ in parts[part]), default=0)
        if full and (not top or best("full") >= best("top")):
            picks["body"] = full
        elif top and bottom:
            picks["body"] = top + bottom
        elif full:
            picks["body"] = full      # a whole outfit beats a top with bare legs
        elif top:
            picks["body"] = top
            missing.append("legs")
        elif bottom:
            picks["body"] = bottom
        else:
            picks["body"] = []
            if slots["body"][0]:
                missing.append("body")
        for slot in ("feet", "outer"):
            if slot in slots:
                picks[slot] = _rotate(by_slot[slot], 1, seed)
    else:
        for slot in slots:
            picks[slot] = _rotate(by_slot[slot], 2 if slot == "body" else 1, seed)
        if "body" in slots and slots["body"][0] and not picks["body"]:
            missing.append("body")
    for slot in ("feet", "outer"):
        if slot in slots and slots[slot][0] and not picks[slot]:
            missing.append(slot)
    return Outfit(context, picks, tuple(missing))


def pick_garments(items: Iterable[dict], context: str, *, cold: bool = False,
                  seed: Optional[int] = None) -> list[str]:
    """Just the names, for callers that do not care about slots."""
    outfit = pick_outfit(items, context, cold=cold, seed=seed)
    return outfit.names if outfit else []


def format_wardrobe_line(outfit: Optional[Outfit]) -> str:
    """The line for the ambient front-block. Empty when there is nothing to say."""
    if outfit is None:
        return ""
    names = outfit.names
    if not names and not outfit.missing:
        return ""
    label = CONTEXT_LABEL.get(outfit.context, outfit.context.replace("_", " "))
    parts = [f"**[wardrobe]** {label}"]
    if names:
        parts.append("from your closet: " + " · ".join(names))
    if outfit.missing:
        parts.append("nothing here for " + " or ".join(SLOT_LABEL[s] for s in outfit.missing))
    return " · ".join(parts)
