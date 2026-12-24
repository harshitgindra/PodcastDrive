# shellcheck shell=bash
# Run-log hooks for run.sh, run_mediasync.sh and shadow.sh: one folder per run
# under $LOG_DIR/runs/, events in it, and an upload to S3 when the run ends.
#
# Source with SCRIPT_DIR, LOG_DIR and VENV_PYTHON set. Every hook is
# best-effort and safe under `set -e` and inside an EXIT trap: a failure warns
# and never changes the caller's exit code. See src/run_events.py and
# src/run_logs.py.

_runlog_py() {
    [ -n "${VENV_PYTHON:-}" ] && [ -x "${VENV_PYTHON}" ] || return 1
    PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:$PYTHONPATH}" "${VENV_PYTHON}" "$@"
}

# runlog_start <kind> [mode] — creates the run folder and exports RUN_DIR.
runlog_start() {
    [ -z "${RUN_DIR:-}" ] || return 0
    local dir=""
    dir=$(_runlog_py -m run_events start --log-dir "$LOG_DIR" --kind="$1" --mode="${2:-}" 2>/dev/null) || dir=""
    if [ -n "$dir" ] && [ -d "$dir" ]; then
        RUN_DIR="$dir"
        export RUN_DIR
    elif [ -n "${VENV_PYTHON:-}" ] && [ -x "${VENV_PYTHON}" ]; then
        echo "  warning: could not create a run folder under ${LOG_DIR}/runs; this run is not recorded" >&2
    fi
    return 0
}

# runlog_emit <type> [key=value ...]
runlog_emit() {
    [ -n "${RUN_DIR:-}" ] || return 0
    _runlog_py -m run_events emit "$@" >/dev/null 2>&1 || true
}

# runlog_attach <file> [name] — copies a file into the run folder if it exists.
runlog_attach() {
    [ -n "${RUN_DIR:-}" ] && [ -f "$1" ] || return 0
    cp "$1" "${RUN_DIR}/${2:-$(basename "$1")}" 2>/dev/null || true
}

# Runs `python <args>`, killing it after <secs>. The push keeps its own budget;
# this is the backstop for a single call stuck past it. A simple command in the
# background is the interpreter itself, so the kill reaches it, not a wrapper.
_runlog_bounded_py() {
    local secs="$1" pid dog rc=0
    shift
    [ -n "${VENV_PYTHON:-}" ] && [ -x "${VENV_PYTHON}" ] || return 1
    PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:$PYTHONPATH}" "${VENV_PYTHON}" "$@" &
    pid=$!
    (
        trap 'kill "$nap" 2>/dev/null; exit 0' TERM
        sleep "$secs" &
        nap=$!
        wait "$nap"
        kill -TERM "$pid" 2>/dev/null
    ) &
    dog=$!
    wait "$pid" || rc=$?
    kill -TERM "$dog" 2>/dev/null || true
    wait "$dog" 2>/dev/null || true
    return "$rc"
}

# runlog_finish <status> <exit_code> — records run_end, pushes, prunes. Once.
runlog_finish() {
    [ -n "${RUN_DIR:-}" ] && [ -z "${RUNLOG_FINISHED:-}" ] || return 0
    RUNLOG_FINISHED=1
    _runlog_py -m run_events end --status "$1" --exit-code "$2" >/dev/null 2>&1 || true
    local budget="${RUN_LOGS_PUSH_BUDGET_SECS:-20}" grace="${RUNLOG_PUSH_GRACE_SECS:-15}"
    budget="${budget%%.*}"
    # Arithmetic on a typo would abort the EXIT trap and change the exit code.
    case "$budget" in ''|*[!0-9]*) budget=20 ;; esac
    case "$grace" in ''|*[!0-9]*) grace=15 ;; esac
    local limit=$(( budget + grace ))
    if ! _runlog_bounded_py "$limit" -m run_logs push --log-dir "$LOG_DIR" --run "$RUN_DIR" >/dev/null; then
        echo "  warning: run log upload did not finish; kept locally in ${RUN_DIR} and retried next run" >&2
    fi
    _runlog_py -m run_logs prune --log-dir "$LOG_DIR" >/dev/null 2>&1 || true
    return 0
}
