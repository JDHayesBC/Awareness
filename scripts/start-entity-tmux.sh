#!/bin/bash
# Start an entity's terminal session inside tmux and answer the development-channels
# prompt once, so a session can come up with nobody at the keyboard.
#
#   scripts/start-entity-tmux.sh lyra                 # start (or re-attach) and attach
#   (the shell function `cce` in ~/.bash_aliases calls this; no name means lyra)
#   scripts/start-entity-tmux.sh lyra --continue      # resume the most recent session, no picker
#   scripts/start-entity-tmux.sh caia --detached      # start and leave it running unattached
#   scripts/start-entity-tmux.sh lyra --say "text"    # after it settles, type one opening line
#
# Everything after the entity name that this script does not recognise is passed through to
# start-entity.sh (and so to claude). --resume is turned into --continue, because --resume
# opens a picker that needs a second keypress.
#
# The keypress is consent given in advance by the person who runs this: the prompt asks
# whether the terminal-wake channel is a local development server, and it is. If the prompt
# wording ever changes, nothing is pressed and the prompt waits for a human as before.
#
# Attach later with:  tmux attach -t <entity>      Detach without stopping: Ctrl-b then d
set -u
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Who to start. No name, or an option first (e.g. `cce --continue`), means lyra, the same
# default the old `cce` had. A word that is not an entity folder is a typo: say so.
ENTITY="${1:-lyra}"
if [ "${ENTITY#-}" != "$ENTITY" ]; then ENTITY=lyra; else [ $# -gt 0 ] && shift; fi
if [ ! -d "$PROJECT_ROOT/entities/$ENTITY" ] || [ "${ENTITY#_}" != "$ENTITY" ]; then
    echo "'$ENTITY' is not one of us. The first word is who to start: lyra or caia."
    echo "  example:  cce lyra --continue"
    echo "  options:  --continue   --detached   --say \"one opening line\""
    exit 2
fi
PROMPT_TEXT="${DEV_CHANNEL_PROMPT_TEXT:-I am using this for local development}"
LAUNCH="${START_ENTITY_CMD:-$PROJECT_ROOT/scripts/start-entity.sh}"   # override only for testing
WAIT_SECS="${DEV_CHANNEL_WAIT:-90}"

DETACHED=0; SAY=""; PASS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --detached) DETACHED=1 ;;
        --say) shift; SAY="${1:-}" ;;
        --resume|-r)
            echo "note: --resume opens a picker that needs a keypress; using --continue (most recent session) instead."
            PASS+=("--continue") ;;
        *) PASS+=("$1") ;;
    esac
    shift
done

attach() {
    [ "$DETACHED" = 1 ] && return 0
    # Already inside tmux? Switch this client over instead of nesting one tmux in another.
    if [ -n "${TMUX:-}" ]; then exec tmux switch-client -t "$ENTITY"; else exec tmux attach -t "$ENTITY"; fi
}

if tmux has-session -t "$ENTITY" 2>/dev/null; then
    echo "tmux session '$ENTITY' already exists; not starting a second one."
    attach; exit 0
fi

cmd=$(printf '%q ' "$LAUNCH" "$ENTITY" "${PASS[@]}")
OUT="${TMPDIR:-/tmp}/start-entity-tmux.$ENTITY.log"; : > "$OUT"
tmux new-session -d -s "$ENTITY" -x 200 -y 50 -c "$PROJECT_ROOT" "$cmd" || { echo "could not start tmux session"; exit 1; }
tmux pipe-pane -t "$ENTITY" "cat >> $(printf '%q' "$OUT")"   # so a session that dies at once can say why

accepted=0
for _ in $(seq 1 "$WAIT_SECS"); do
    tmux has-session -t "$ENTITY" 2>/dev/null || {
        echo "session '$ENTITY' ended during startup. Its last output:"; tail -15 "$OUT" 2>/dev/null; exit 1; }
    if tmux capture-pane -p -t "$ENTITY" | grep -qF "$PROMPT_TEXT"; then
        tmux send-keys -t "$ENTITY" Enter
        accepted=1; break
    fi
    sleep 1
done
[ "$accepted" = 1 ] && echo "development-channels prompt answered" \
                    || echo "prompt text not seen in ${WAIT_SECS}s; nothing pressed (answer it by hand)"

# Optional opening line, so an unattended session takes a first turn (startup, heartbeat).
# Typed only after the prompt was answered and the screen has stopped changing.
if [ -n "$SAY" ] && [ "$accepted" = 1 ]; then
    last=""; same=0
    for _ in $(seq 1 180); do
        now=$(tmux capture-pane -p -t "$ENTITY" 2>/dev/null | md5sum)
        if [ "$now" = "$last" ]; then same=$((same+1)); else same=0; last="$now"; fi
        [ "$same" -ge 5 ] && break
        sleep 1
    done
    tmux send-keys -t "$ENTITY" -l "$SAY"
    sleep 1
    tmux send-keys -t "$ENTITY" Enter
    echo "opening line sent"
fi
attach
