#!/usr/bin/env bash
# Sport Manager: post-start bootstrap for Dispatcharr.
# Runs: Test Startup -> Enable Native Scheduler -> Apply Now
# Run this on the Docker HOST after the container is (re)started,
# e.g. as the last line of your post-backup script.

CONTAINER="${CONTAINER:-dispatcharr}"
PLUGIN_KEY="${PLUGIN_KEY:-sport_manager}"
MAX_WAIT_SECONDS="${MAX_WAIT_SECONDS:-300}"
LOG="${LOG:-/var/log/sport_manager_post_start.log}"

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

# The container must be running before we can exec into it.
log "Waiting for container '$CONTAINER' to be running..."
waited=0
until [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" = "true" ]; do
  sleep 5; waited=$((waited + 5))
  if [ "$waited" -ge "$MAX_WAIT_SECONDS" ]; then
    log "ERROR: container never started after ${MAX_WAIT_SECONDS}s"; exit 1
  fi
done

# Wait until Django, the DB, and the plugin manager are actually usable.
log "Waiting for Dispatcharr plugin manager to be ready..."
until docker exec "$CONTAINER" python manage.py shell -c \
  "from apps.plugins.loader import PluginManager; PluginManager.get()" >/dev/null 2>&1; do
  sleep 10; waited=$((waited + 10))
  if [ "$waited" -ge "$MAX_WAIT_SECONDS" ]; then
    log "ERROR: plugin manager not ready after ${MAX_WAIT_SECONDS}s"; exit 1
  fi
done

# Stop any scheduler daemons left over from earlier runs. Daemons started by this
# script as root cannot be seen or killed from the plugin UI (Operation not
# permitted) and keep running OLD plugin code, so clear them first.
DIR="/data/plugins/${PLUGIN_KEY}"
log "Stopping any old scheduler daemons..."
docker exec -u 0 "$CONTAINER" sh -c "pkill -f -- '--scheduler-daemon' 2>/dev/null; rm -f $DIR/native_scheduler.pid; true"

# Run as the same user Dispatcharr itself runs as, so the plugin UI can see and
# stop the scheduler. Override with APPUSER=name, or APPUSER=root to disable.
if [ -z "${APPUSER:-}" ]; then
  APPUSER="$(docker exec "$CONTAINER" sh -c "ps -eo user=,args= | grep '[u]wsgi --ini' | grep -v 'su -' | head -1 | awk '{print \$1}'" 2>/dev/null)"
fi
USER_ARGS=()
if [ -n "$APPUSER" ] && [ "$APPUSER" != "root" ]; then
  USER_ARGS=(-u "$APPUSER")
  docker exec -u 0 "$CONTAINER" sh -c "chown $APPUSER $DIR/native_scheduler* $DIR/last_result.json 2>/dev/null; true"
  log "Running as container user '$APPUSER'."
else
  log "WARNING: running as root; the plugin UI will not be able to stop/see the scheduler."
fi

log "Running Sport Manager startup sequence..."
docker exec -i "${USER_ARGS[@]}" "$CONTAINER" python manage.py shell <<PYEOF 2>&1 | grep -v -E "^(Celery|Redis|PostgreSQL|Environment|Setting log)" | tee -a "$LOG"
import json, sys
from apps.plugins.loader import PluginManager

pm = PluginManager.get()
KEY = "${PLUGIN_KEY}"

def run(action):
    result = pm.run_action(KEY, action, {})
    print(f"[{action}] -> {json.dumps(result, default=str)[:400]}")
    return result

# 1. Test first. If the daemon can't start, don't pretend it can.
test = run("native_scheduler_test")
if test.get("status") != "ok":
    print("ABORT: Test Startup failed; not enabling scheduler.")
    sys.exit(2)

# 2. Start the detached scheduler process.
enable = run("native_scheduler_enable")
if enable.get("status") != "ok":
    print("ABORT: scheduler failed to start.")
    sys.exit(3)

# 3. Apply once now so channels are correct immediately.
run("apply")
PYEOF
rc=${PIPESTATUS[0]}

if [ "$rc" -ne 0 ]; then
  log "ERROR: startup sequence failed (exit code $rc). See log above."
  exit "$rc"
fi

# The scheduler was started from inside a short-lived 'manage.py shell' session.
# Verify it is still alive a bit later; if not, relaunch it as a properly
# detached 'docker exec -d' process (same daemon, same settings file).
PYBIN="${PYBIN:-/dispatcharrpy/bin/python3}"
sched_alive() {
  docker exec -u 0 "$CONTAINER" sh -c "kill -0 \$(cat $DIR/native_scheduler.pid 2>/dev/null) 2>/dev/null"
}

log "Checking the scheduler is still alive..."
sleep 20
if sched_alive; then
  log "Scheduler is alive."
else
  log "Scheduler is not alive; relaunching it detached via docker exec -d..."
  docker exec -d "${USER_ARGS[@]}" "$CONTAINER" sh -c "echo \$\$ > $DIR/native_scheduler.pid; exec $PYBIN $DIR/plugin.py --scheduler-daemon $DIR/native_scheduler_settings.json >> $DIR/native_scheduler.log 2>&1"
  sleep 20
  if sched_alive; then
    log "Scheduler relaunched and alive (PID $(docker exec "$CONTAINER" cat $DIR/native_scheduler.pid))."
  else
    log "ERROR: scheduler could not be kept alive. Check: docker exec $CONTAINER tail -40 $DIR/native_scheduler.log"
    exit 4
  fi
fi

log "Sport Manager startup sequence completed."
exit 0
