#!/bin/bash
# Gate for jobs that stop and recreate the Docker stack (the nightly backup).
# A timer with Persistent=true fires its missed run the moment WSL starts, which after a
# reboot is before Docker is ready and while the boot script is still bringing the stack up.
# This waits for the daemon (hard requirement), then for the stack to settle (soft).
#   exit 0 = go ahead, exit 1 = Docker never answered, do not run.
DOCKER_WAIT=${DOCKER_WAIT:-900}   # seconds to wait for the daemon
STACK_WAIT=${STACK_WAIT:-600}     # seconds to wait for PPS to listen, then go anyway
PORT=${STACK_PORT:-8201}

# Never run in the first minutes after boot. Docker answering and the port being open are
# NOT enough: on the 2026-12-11 test boot both were true 30s in (containers auto-restart with
# the daemon), the backup went ahead, and it stopped the stack underneath the boot script.
BOOT_QUIET=${BOOT_QUIET:-1200}    # seconds of uptime before a stack-recreating job may run
up=$(cut -d. -f1 /proc/uptime)
if [ "$up" -lt "$BOOT_QUIET" ]; then
    echo "wait_for_stack: up ${up}s, waiting until ${BOOT_QUIET}s after boot"
    sleep $((BOOT_QUIET - up))
fi

t=0
until docker info >/dev/null 2>&1; do
    [ "$t" -ge "$DOCKER_WAIT" ] && { echo "wait_for_stack: docker not answering after ${DOCKER_WAIT}s, giving up"; exit 1; }
    sleep 10; t=$((t+10))
done
echo "wait_for_stack: docker answering after ${t}s"

t=0
until (exec 3<>/dev/tcp/127.0.0.1/"$PORT") 2>/dev/null; do
    [ "$t" -ge "$STACK_WAIT" ] && { echo "wait_for_stack: port $PORT still closed after ${STACK_WAIT}s, continuing anyway"; exit 0; }
    sleep 10; t=$((t+10))
done
# If we had to wait at all, something else is mid-startup: give it room to finish.
[ "$t" -gt 0 ] && { echo "wait_for_stack: port $PORT opened after ${t}s, settling 120s"; sleep 120; }
echo "wait_for_stack: ok"
exit 0
