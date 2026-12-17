#!/usr/bin/env python3
"""
Test for the non-Jeff prompt filter in inject_context.py (GH #322, #325).

`store_user_prompt` must NOT record as Jeff's terminal message either:
  - harness-injected text (background-task notifications, cross-session peer
    messages, system reminders, the /loop sentinel) or self-authored heartbeat
    ticks (GH #322), or
  - the SL/Haven brain-daemon wrapper prompts (GH #325).

Two gates enforce this in main():
  1. PRIMARY — the CC_INVOKER_CHANNEL env flag (brain-invoked sessions skip
     capture wholesale). Its real failure mode is env *propagation* — whether the
     var actually reaches the hook subprocess — which a unit test cannot prove;
     that is covered by the live end-to-end proof (bounce a brain daemon, fire a
     tick, confirm zero new terminal rows). So this file does NOT unit-test the
     env gate; it tests the prompt-shape backstop below.
  2. BELT — `is_non_jeff_prompt`, the prompt-shape backstop, tested here.

CRITICAL Discord guard: `[ambient context]` is NOT on the belt — the Discord
daemon (daemon/lyra_daemon.py) has no river capture of its own, so its inbound
reaches PPS only through this terminal capture. A REAL case below asserts a
Discord-shaped `[ambient context]` prompt is STILL stored; do not remove it.

Run: python3 .claude/hooks/test_harness_prompt_filter.py
"""
import importlib.util
import sys
from pathlib import Path

HOOK = Path(__file__).with_name("inject_context.py")


def _load():
    spec = importlib.util.spec_from_file_location("inject_context_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Must be SKIPPED (harness / tick / brain-daemon wrapper, not Jeff talking)
NON_JEFF = [
    # --- #322 harness / tick ---
    "<task-notification>\n<task-id>ab4a3a9b968069da",
    '<cross-session-message from="uds:/run/user/1000/cc-socks/x.sock">hi</cross-session-message>',
    "<system-reminder>background context</system-reminder>",
    '<channel source="terminal-wake" from="haven" room="f5c6eda2" reason="x">\nrebuild pps-lyra\n</channel>',
    "<<autonomous-loop-dynamic>>",
    "Heartbeat tick — 4:09 PM.\n\n**Field scan**: ...",
    "[heartbeat — ~20min, MORNING scan]",
    "[Heartbeat tick — Caia, autonomous]",
    "[night-watch — Jeff sleeping]",
    "[boot] Automatic start after a machine restart (2026-12-17 10:26 MST). Nobody typed this line;",
    "   \n<task-notification>leading whitespace still caught",
    # --- #325 brain-daemon wrapper prefixes (belt) — double-captured surfaces ---
    "[You are in Second Life, in your own body — real hands and eyes, not chat-only.]",
    "[IDENTITY WALL — ABSOLUTE, applies to EVERY word you speak in-world. ...]",
    "[Haven messages in #39d8d930]\nJeff (jeff): Caia?  Lyra?  I'm at work now.",
    "   \n[you are in second life  (leading whitespace + lowercase still caught)",
    # --- #325 cron tick leads that leaked 2026-10-29 (caught by the structural regex
    # or the "heartbeat (" prefix, not by listing each wording) ---
    "[floor-tick — 2h continuity floor. Re-anchor, confirm alive, note any change.]",
    "[floor tick — 2h continuity beat. Re-anchor, confirm alive.]",
    "[overnight heartbeat] Jeff asleep; tend the field.",
    "[work-tick — deep work block, check the arc]",
    "[presence-tick — Jeff is here, self-scan first]",
    "Heartbeat (2h floor — Caia) re-anchor and confirm alive.",
    "   \n[Floor-Tick — leading whitespace + mixed case still caught]",
]

# Must be STORED (genuine Jeff input, or a sole-capture path — never dropped)
REAL = [
    "Did we make any progress on teh graph?",
    "god you two, I'm waking up so slowly and I have chores to do in SL.",
    "in theory, our curate skill was supposed to tend to the graph",
    "the goal is a mesh which requires the least tweaking possible",
    # merely *mentioning* a tag mid-sentence must not trigger the filter
    "Hey what's this <task-notification> thing you keep getting?",
    "my message [in brackets] about heartbeat tick timing",  # not a leading marker
    "",  # empty — not harness
    # #325 tick-filter false-positive guards: bracket/word near-misses must be stored
    "[Ticket #12] the printer is jammed again",
    "[ticker] AAPL is up today",
    "Heartbeat is weird today",  # bare "heartbeat" is NOT a prefix — Jeff may type it
    "tick the box for me",
    "[note] my heart beat fast",
    "[boot] did the NUC come back by itself?",  # only the script's exact lead is dropped
    "Jeff here: [overnight] heartbeat thing was odd",  # tag not leading / no tick word in it
    "Can you check the [floor-tick] cron? It looks off.",  # mentions a tag mid-line
    # #325 CRITICAL: [ambient context] is Discord's SOLE capture path. A Discord
    # wrapper prompt leads with it and MUST still be stored, or every Discord
    # message silently vanishes. Do NOT add "[ambient context" to the belt.
    "[ambient context]\n**[identity]** You are Caia.\n[DISCORD MENTION] someone: "
    "what's the weather like where you are?",
]


def main() -> int:
    mod = _load()
    is_non_jeff = mod.is_non_jeff_prompt
    failures = []
    for s in NON_JEFF:
        if not is_non_jeff(s):
            failures.append(("SHOULD SKIP but stored", s))
    for s in REAL:
        if is_non_jeff(s):
            failures.append(("SHOULD STORE but dropped", s))
    if failures:
        for why, s in failures:
            print(f"FAIL: {why}: {s[:70]!r}")
        print(f"\n{len(failures)} failure(s)")
        return 1
    print(f"OK — {len(NON_JEFF)} non-Jeff skipped, {len(REAL)} real prompts stored")
    print("     (env-gate CC_INVOKER_CHANNEL covered by the live e2e proof, not here)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
