#!/usr/bin/env bash
# Run logs: upload, audit and summarise the per-run folders run.sh writes.
#
#   ./logs.sh push   [--run DIR] [--budget SECS]     upload finished runs not yet uploaded
#   ./logs.sh pull   [--since 7d] [--to DIR] [--host NAME]
#                                                     download recent runs (default ~/.podcastdrive/audit)
#   ./logs.sh stats  [DIR] [--json]                   summarise a pulled folder (stdlib only, offline)
#   ./logs.sh prune  [--days N]                       delete uploaded runs older than N days
#
# Settings come from config.env (RUN_LOGS_*, LOG_DIR). See README "Run logs".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
    echo "usage: ./logs.sh push|pull|stats|prune [options]" >&2
    sed -n '4,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    exit 2
}

[ $# -gt 0 ] || usage
COMMAND="$1"
shift

if [ -f "${SCRIPT_DIR}/config.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/config.env"
    set +a
fi
export PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:$PYTHONPATH}"

VENV_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
if [ ! -x "$VENV_PYTHON" ]; then
    echo "logs.sh: ${VENV_PYTHON} missing — run ./run.sh once to create the venv" >&2
    exit 1
fi

case "$COMMAND" in
    push|pull|prune) exec "$VENV_PYTHON" -m run_logs "$COMMAND" "$@" ;;
    stats)           exec "$VENV_PYTHON" -m log_stats "$@" ;;
    -h|--help|help)  usage ;;
    *)               echo "logs.sh: unknown command: ${COMMAND}" >&2; usage ;;
esac
