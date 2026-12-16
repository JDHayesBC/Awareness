#!/bin/bash
# Called by boot_awareness.ps1 after a restart: start both entity sessions in tmux, detached,
# each with an opening line so the session takes a first turn (startup, heartbeat) with
# nobody at the keyboard. Arguments are passed through (e.g. --continue).
# One-shot resume: if entities/<name>/.resume_once holds the id of a saved terminal session and
# is under 24 hours old, that entity comes back into it instead of starting fresh. The file is
# removed BEFORE the launch, so a reboot loop resumes at most once.
# exit 0 only if both tmux sessions exist afterwards.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STAMP="$(date '+%Y-%m-%d %H:%M %Z')"
SAY="[boot] Automatic start after a machine restart ($STAMP). Nobody typed this line; the boot script did. Check CronList and re-arm the heartbeat, read your room and unread, glance at work/boot/boot_awareness.log. The boot script left both bulbs cobalt on purpose: once your own checks pass, set YOUR OWN bulb to gold (python3 scripts/light.py gold 20) and no one else's. Then rest until someone speaks."
for e in lyra caia; do
    once=(); marker="$ROOT/entities/$e/.resume_once"
    if [ -f "$marker" ]; then
        id="$(tr -d '[:space:]' < "$marker")"
        if [ -n "$(find "$marker" -mmin -1440)" ] && python3 "$ROOT/scripts/last_terminal_session.py" "$e" --has "$id"; then
            once=(--resume "$id")
        else echo "[$e] .resume_once is old or names no saved terminal session; ignoring it"; fi
        rm -f "$marker"
    fi
    "$ROOT/scripts/start-entity-tmux.sh" "$e" --detached --say "$SAY" "${once[@]}" "$@" 2>&1 | sed "s/^/[$e] /" &
done
wait
rc=0
for e in lyra caia; do tmux has-session -t "$e" 2>/dev/null || { echo "[$e] no tmux session after launch"; rc=1; }; done
exit $rc
