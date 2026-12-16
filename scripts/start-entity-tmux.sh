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
# start-entity.sh (and so to claude). --resume and --continue both mean "my last TERMINAL
# session": the id is looked up by last_terminal_session.py, because Haven and Second Life
# save sessions in the same folder and a plain --continue could pick one of those.
# `--resume <session-id>` resumes that one. If a session is already running in tmux, all of
# these just attach to it.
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

DETACHED=0; SAY=""; PASS=(); RESUMING=0
while [ $# -gt 0 ]; do
    case "$1" in
        --detached) DETACHED=1 ;;
        --say) shift; SAY="${1:-}" ;;
        --resume|-r|--continue|-c)
            id=""
            if [ "$1" != "--continue" ] && [ "$1" != "-c" ] && [[ "${2:-}" =~ ^[0-9a-f-]{36}$ ]]; then
                id="$2"; shift
            else
                id="$(python3 "$PROJECT_ROOT/scripts/last_terminal_session.py" "$ENTITY")"
            fi
            if [ -n "$id" ]; then echo "resuming terminal session $id"; PASS+=("--resume" "$id"); RESUMING=1
            else echo "no saved terminal session found for $ENTITY; starting fresh"; fi ;;
        *) PASS+=("$1") ;;
    esac
    shift
done

# An old or large session may be met with "Resume from summary / Resume full session as-is".
# The two thresholds below should keep that from appearing; if it does, choose the full one.
choose_full_session() {
    [ "$RESUMING" = 1 ] || return 0
    for _ in 1 2 3 4; do
        pane="$(tmux capture-pane -p -t "$ENTITY" 2>/dev/null)"
        grep -qF "Resume full session" <<<"$pane" || return 0
        if grep -qE '❯.*Resume full session' <<<"$pane"; then
            tmux send-keys -t "$ENTITY" Enter; echo "chose: resume full session"; sleep 2; return 0
        fi
        tmux send-keys -t "$ENTITY" Down; sleep 1
    done
}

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
[ "$RESUMING" = 1 ] && cmd="CLAUDE_CODE_RESUME_THRESHOLD_MINUTES=1000000 CLAUDE_CODE_RESUME_TOKEN_THRESHOLD=100000000 $cmd"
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
    choose_full_session
    tmux send-keys -t "$ENTITY" -l "$SAY"
    sleep 1
    tmux send-keys -t "$ENTITY" Enter
    echo "opening line sent"
    sleep 3; choose_full_session
fi
attach
