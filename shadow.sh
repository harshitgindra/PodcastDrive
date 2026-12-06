#!/usr/bin/env bash
# Replay captured Bedrock ad detections through LM Studio and refresh the report.
#
# Separate from run.sh on purpose: it holds no distributed lock, writes nothing
# to S3 and never touches a feed, so a slow or broken local model cannot delay
# or break the production run. Captures exist only when config.env sets
# LLM_SHADOW_ENABLED=true. See src/llm_shadow.py.
#
#   ./shadow.sh            replay pending captures, then write shadow/report.md
#   ./shadow.sh report     rebuild the report only (add --days N to narrow it)
#   ./shadow.sh status     count pending / processed captures
set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -f "${SCRIPT_DIR}/config.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/config.env"
    set +a
fi

VENV_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
if [ ! -x "$VENV_PYTHON" ]; then
    echo "shadow.sh: ${VENV_PYTHON} missing — run ./run.sh once to create the venv" >&2
    exit 1
fi

export PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p "${SCRIPT_DIR}/logs"
exec "$VENV_PYTHON" -m llm_shadow "${@:-replay}"
