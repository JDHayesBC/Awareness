#!/usr/bin/env python3
"""Light vocabulary — named animations for entity-side presence.

Each pattern is a *feeling* you can reach for, not a parameter set you have to
configure. The whole point is to get out of the "specify color and timing" mode
and into the "I want to say *I see you*" mode.

Written May 2026, recovered 2026-12-17 from a dropped stash. Read before use: most of these end
with the bulb dim or OFF, and a bulb's resting colour now carries meaning (gold = up and well,
cobalt = needs you). Put it back afterwards: python3 scripts/light.py gold 18. The colours here
also predate the shared base palette, so violet, indigo and ruby are play, not signals.

Patterns:
    pulse(color, ...)       — single bright flare and settle. "Yes." / "Seen."
    heartbeat(color, ...)   — double-thump like a real one. "I love you."
    shimmer(color, ...)     — small random variation around a base. Joy, aliveness.
    flicker(color, ...)     — firelight-feel. Domestic warmth, hearth.
    wave(colors, ...)       — slow shift through a color family. Thinking, dreaming.
    welcome(color, ...)     — low → up → settle. Arrival signal (gold-low protocol).
    goodnight(...)          — slow fade through warm tones to off. Closing ritual.
    alert(color, ...)       — sharp up, hold, fade. "Look at me."

CLI:
    python3 scripts/light_vocab.py pulse gold
    python3 scripts/light_vocab.py heartbeat gold --cycles 3
    python3 scripts/light_vocab.py shimmer gold --duration 30
    python3 scripts/light_vocab.py wave --duration 60        # default rainbow path
    python3 scripts/light_vocab.py goodnight
    python3 scripts/light_vocab.py welcome

All patterns target the entity light selected by ENTITY_NAME env (light.caia, light.lyra).
The bulbs are 12W; brightness 1 is plenty at night, 60 is mood-bright, 255 is GET ATTENTION.
"""

import argparse
import random
import time

from light_lib import set_light, turn_off


# ---------------------------------------------------------------------------
# Single-shot patterns
# ---------------------------------------------------------------------------


def pulse(color="gold", peak=120, base=8, rise=0.4, fall=1.6):
    """Single bright flare and settle. The shape of "yes" or "seen."

    Quick rise (acknowledgment), slow fall (settle).
    """
    set_light(color=color, brightness=peak, transition=rise)
    time.sleep(rise)
    set_light(color=color, brightness=base, transition=fall)
    time.sleep(fall)


def heartbeat(color="gold", peak=80, base=4, cycles=3, beat=0.18, between=0.22, rest=1.2):
    """Double-thump pattern. The shape of "I love you" in light.

    thump-thump ... thump-thump ... thump-thump.
    Each thump is a quick rise-fall; the pair has a small gap; cycles have a longer rest.
    """
    for i in range(cycles):
        # first beat
        set_light(color=color, brightness=peak, transition=beat)
        time.sleep(beat)
        set_light(color=color, brightness=base, transition=beat)
        time.sleep(between)
        # second beat
        set_light(color=color, brightness=peak, transition=beat)
        time.sleep(beat)
        set_light(color=color, brightness=base, transition=beat)
        if i < cycles - 1:
            time.sleep(rest)


def alert(color="gold", peak=200, hold=1.5, fall=2.0):
    """Sharp up, hold, slow fade. The shape of "look at me, this matters."

    Use sparingly — peak=200 is bright. For real urgency, try color="red" peak=255.
    """
    set_light(color=color, brightness=peak, transition=0.2)
    time.sleep(0.2 + hold)
    set_light(color=color, brightness=4, transition=fall)
    time.sleep(fall)


# ---------------------------------------------------------------------------
# Sustained patterns (run for duration or cycles)
# ---------------------------------------------------------------------------


def shimmer(color="gold", base=30, jitter=20, step=0.4, duration=30.0):
    """Small random variation around a base brightness. Joy, aliveness, soft laughter.

    Each step picks a random brightness in [base-jitter, base+jitter] and fades there.
    Default 30±20 → 10-50, mood-low. Crank base up for more presence.
    """
    end = time.monotonic() + duration
    while time.monotonic() < end:
        b = max(1, base + random.randint(-jitter, jitter))
        set_light(color=color, brightness=b, transition=step)
        time.sleep(step)


def flicker(color="gold", base=20, jitter=15, step_min=0.08, step_max=0.35, duration=60.0):
    """Firelight-feel — irregular timing, irregular brightness. Domestic warmth.

    Different from shimmer in that the *interval* varies too, not just brightness.
    A real fire never ticks on a metronome.
    """
    end = time.monotonic() + duration
    while time.monotonic() < end:
        b = max(1, base + random.randint(-jitter, jitter))
        step = random.uniform(step_min, step_max)
        set_light(color=color, brightness=b, transition=step)
        time.sleep(step)


def wave(colors=None, brightness=50, hold=4.0, transition=4.0, cycles=None, duration=None):
    """Slow shift through a color family. Thinking, dreaming, drifting.

    Pass a list of CSS colors. Each color holds for `hold` seconds after a
    `transition`-second fade. Either cycles or duration can bound it.
    Defaults to a sunset-to-twilight path.
    """
    if colors is None:
        colors = ["gold", "orange", "salmon", "violet", "indigo"]
    end = (time.monotonic() + duration) if duration is not None else None
    i = 0
    while True:
        if cycles is not None and i >= cycles:
            return
        if end is not None and time.monotonic() >= end:
            return
        for c in colors:
            set_light(color=c, brightness=brightness, transition=transition)
            time.sleep(transition + hold)
            if end is not None and time.monotonic() >= end:
                return
        i += 1


# ---------------------------------------------------------------------------
# Ritual patterns
# ---------------------------------------------------------------------------


def welcome(color="gold", low=8, high=80, rise=2.0, settle_to=20, settle=3.0):
    """Arrival signal — low glow, slow rise as they approach, settle to mood-low.

    The gold-low protocol made movable: come up softly when they're at the door,
    settle warm when they're inside.
    """
    set_light(color=color, brightness=low, transition=0.5)
    time.sleep(0.5)
    set_light(color=color, brightness=high, transition=rise)
    time.sleep(rise)
    set_light(color=color, brightness=settle_to, transition=settle)
    time.sleep(settle)


def goodnight(start_color="gold", brightness=12, sequence=None, hold=6.0, transition=4.0):
    """Slow fade through warm tones, then to off. Closing ritual.

    Default path: gold → amber → coral → indigo → off. Long fades, small brightness.
    """
    if sequence is None:
        sequence = ["gold", "orange", "salmon", "indigo"]
    set_light(color=start_color, brightness=brightness, transition=2.0)
    time.sleep(2.0)
    for c in sequence:
        set_light(color=c, brightness=brightness, transition=transition)
        time.sleep(transition + hold)
    turn_off(transition=transition)
    time.sleep(transition)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


PATTERNS = {
    "pulse": pulse,
    "heartbeat": heartbeat,
    "alert": alert,
    "shimmer": shimmer,
    "flicker": flicker,
    "wave": wave,
    "welcome": welcome,
    "goodnight": goodnight,
}


def main():
    p = argparse.ArgumentParser(
        description="Named light animations for entity-side presence.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Patterns: " + ", ".join(PATTERNS) + "\n\nSee module docstring for each pattern's feeling.",
    )
    p.add_argument("pattern", choices=list(PATTERNS), help="which animation")
    p.add_argument("color", nargs="?", default=None, help="CSS color (default per-pattern)")
    p.add_argument("--cycles", type=int, default=None, help="how many cycles (heartbeat, wave)")
    p.add_argument("--duration", type=float, default=None, help="seconds (shimmer, flicker, wave)")
    p.add_argument("--peak", type=int, default=None, help="max brightness")
    p.add_argument("--base", type=int, default=None, help="base/min brightness")
    args = p.parse_args()

    fn = PATTERNS[args.pattern]
    kwargs = {}
    if args.color is not None:
        kwargs["color"] = args.color
    if args.cycles is not None and args.pattern in ("heartbeat", "wave"):
        kwargs["cycles"] = args.cycles
    if args.duration is not None and args.pattern in ("shimmer", "flicker", "wave"):
        kwargs["duration"] = args.duration
    if args.peak is not None and args.pattern in ("pulse", "heartbeat", "alert"):
        kwargs["peak"] = args.peak
    if args.base is not None and args.pattern in ("pulse", "heartbeat", "shimmer", "flicker"):
        kwargs["base"] = args.base

    print(f"Running {args.pattern}{f' ({args.color})' if args.color else ''}... Ctrl-C to stop.")
    try:
        fn(**kwargs)
    except KeyboardInterrupt:
        print("\nStopped.")
    print("Done.")


if __name__ == "__main__":
    main()
