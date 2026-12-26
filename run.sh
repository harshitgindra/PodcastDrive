#!/bin/bash
# Run the podcast sync.
# Usage:
#   ./run.sh                                    # process all from config
#   ./run.sh --dry-run                          # preview all from config (no writes)
#   ./run.sh <playlist_id_or_url> [...]         # process specific playlists
#   ./run.sh --dry-run <playlist_id_or_url> [...] # preview specific playlists
#   ./run.sh --reset                            # delete all S3 data for enabled podcasts (prompts)
#   ./run.sh --reset --force                    # same, skip confirmation prompt
#   ./run.sh --clear-cache <slug|all>           # delete ad-segments cache (forces re-detection)
#   ./run.sh --reprocess [playlist|@handle|all] # delete episodes + cache, then re-sync with ad removal

set -euo pipefail

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

ok()      { echo -e "  ${GREEN}✅  $*${RESET}"; }
fail()    { echo -e "  ${RED}❌  $*${RESET}"; exit 1; }
warn()    { echo -e "  ${YELLOW}⚠️   $*${RESET}"; }
info()    { echo -e "  ${CYAN}ℹ️   $*${RESET}"; }
section() { echo -e "\n${BOLD}$*${RESET}\n$(printf '─%.0s' {1..52})"; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# --- Ensure logs directory exists ---
# Outside the repo so logs never reach git or a SyncStuffs bundle. config.env
# may override it; that is re-read once config.env is loaded.
LOG_DIR="${LOG_DIR:-${HOME}/.podcastdrive/logs}"
mkdir -p "$LOG_DIR"
export LOG_DIR

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/scripts/run_log_hooks.sh"

# --- Secret file permissions ---
# config.env holds AWS keys and cookies.txt holds YouTube session cookies; both
# are frequently created by editors or downloads with group/world read bits.
for SECRET_FILE in "${SCRIPT_DIR}/config.env" "${SCRIPT_DIR}/cookies.txt"; do
    if [ -f "$SECRET_FILE" ]; then
        # GNU stat first: GNU `stat -f` means filesystem status, so on Linux the
        # BSD form prints a filesystem report before failing, polluting the mode.
        SECRET_MODE=$(stat -c '%a' "$SECRET_FILE" 2>/dev/null) \
            || SECRET_MODE=$(stat -f '%Lp' "$SECRET_FILE" 2>/dev/null) \
            || SECRET_MODE=""
        if [ "$SECRET_MODE" != "600" ]; then
            chmod 600 "$SECRET_FILE" 2>/dev/null \
                && info "Tightened permissions on $(basename "$SECRET_FILE") to 600" \
                || warn "Could not tighten permissions on $SECRET_FILE (currently ${SECRET_MODE:-unknown})"
        fi
    fi
done

# --- Lock file to prevent concurrent runs (#18) ---
LOCK_FILE="${SCRIPT_DIR}/.podcastdrive.lock"

# Only a run that actually took the S3 lease may release it; a contender that
# lost the race must leave the holder's lease untouched.
DIST_LOCK_HELD=false
LOCK_RENEW_PID=""
RUNNER_PID=$$
LEASE_LOST_FLAG="${LOG_DIR}/.lease_lost"
LOCK_RENEWAL_LOG="${LOG_DIR}/lock_renewal.log"
# Set where the outcome is known; cleanup falls back to the exit code.
RUNLOG_STATUS=""
rm -f "$LEASE_LOST_FLAG"

# A run killed between its start-of-run record and its end-of-run close-out
# leaves that record in S3 on status "running" for good, and health_report then
# reports it as a stale orphaned run forever. $RUN_RECORD_FILE exists only
# inside that window, so finding it from the EXIT trap is proof this run never
# reached its own close-out.
RUN_RECORD_FILE="${LOG_DIR}/.run_record.json"

finalize_interrupted_run() {
    local exit_code="${1:-1}"
    [ -f "$RUN_RECORD_FILE" ] || return 0
    if [ -z "${VENV_PYTHON:-}" ] || [ ! -x "${VENV_PYTHON}" ]; then
        # Nothing to write with (we died before the venv was resolved). Leave the
        # file alone: the next run overwrites it, and inventing a terminal status
        # from here is worse than leaving the record open.
        return 0
    fi
    PODCAST_RUN_EXIT_CODE="$exit_code" PODCAST_RUN_RECORD="$RUN_RECORD_FILE" \
        PYTHONPATH="${SCRIPT_DIR}/src" "${VENV_PYTHON}" -c '
import json, os

from run_history import record_run_end, save_run_history

path = os.environ["PODCAST_RUN_RECORD"]
with open(path) as handle:
    record = json.load(handle)
record["exit_code"] = int(os.environ.get("PODCAST_RUN_EXIT_CODE") or 1)
record = record_run_end(record, status="interrupted", errors=1)
save_run_history(record)
os.remove(path)
run_dir = os.environ.get("RUN_DIR", "")
if run_dir and os.path.isdir(run_dir):
    with open(os.path.join(run_dir, "run_record.json"), "w") as handle:
        json.dump(record, handle, indent=2, default=str)
' >/dev/null 2>&1 || true
    if [ -f "$RUN_RECORD_FILE" ]; then
        warn "Could not close out the run history record ${RUN_RECORD_FILE} — the next run will overwrite it."
    else
        warn "Run never reached its end-of-run block (exit ${exit_code}) — history record closed as interrupted."
    fi
}

cleanup() {
    # First statement: every command below clobbers $?.
    local exit_code=$?
    if [ -n "${LOCK_RENEW_PID:-}" ]; then
        kill "$LOCK_RENEW_PID" 2>/dev/null || true
        wait "$LOCK_RENEW_PID" 2>/dev/null || true
        LOCK_RENEW_PID=""
    fi
    if [ "${DIST_LOCK_HELD:-false}" = true ] && [ -n "${VENV_PYTHON:-}" ] && [ -x "${VENV_PYTHON:-}" ]; then
        PYTHONPATH="${SCRIPT_DIR}/src" "${VENV_PYTHON}" -m distributed_lock release >/dev/null 2>&1 || true
        DIST_LOCK_HELD=false
        runlog_emit lock action=released
    fi
    rm -f "$LEASE_LOST_FLAG"
    # After the lease release, so a slow S3 write cannot keep peers locked out.
    finalize_interrupted_run "$exit_code"
    # Last, and bounded: the upload must never hold the lease or change the exit code.
    runlog_attach "${NOTIFY_RESULTS:-}" notify_results.json
    if [ -z "$RUNLOG_STATUS" ]; then
        if [ "$exit_code" -eq 0 ]; then RUNLOG_STATUS=success; else RUNLOG_STATUS=failed; fi
    fi
    runlog_finish "$RUNLOG_STATUS" "$exit_code"
}
trap cleanup EXIT

# A lost lease means another machine may already be writing the same feeds, so
# the run must die rather than finish unprotected. The heartbeat watcher drops
# $LEASE_LOST_FLAG and signals this shell; this handler turns that into a
# non-zero exit, which fires the EXIT trap above.
on_terminate() {
    trap - INT TERM
    if [ -f "$LEASE_LOST_FLAG" ]; then
        DIST_LOCK_HELD=false   # the lease is someone else's now — do not delete it
        RUNLOG_STATUS=lease_lost
        runlog_emit lock action=lost
        fail "Distributed lease lost mid-run — another machine may have taken over. Aborting to avoid concurrent writes. See ${LOCK_RENEWAL_LOG}"
    fi
    RUNLOG_STATUS=interrupted
    fail "Interrupted — aborting."
}
trap on_terminate INT TERM

if ! command -v flock >/dev/null 2>&1; then
    fail "flock not found — install it (macOS: brew install flock, Linux: util-linux). Refusing to run without a local lock."
fi

# Atomic local lock. flock on fd 9 is released by the kernel when this process
# exits, so a crash can never leave a stale lock behind. Opened for append, not
# truncation, so a contender cannot erase the holder's PID record.
exec 9>>"$LOCK_FILE"
if ! flock -n 9; then
    LOCK_HOLDER_PID=$(head -n 1 "$LOCK_FILE" 2>/dev/null | tr -cd '0-9')
    if [ -n "$LOCK_HOLDER_PID" ] && kill -0 "$LOCK_HOLDER_PID" 2>/dev/null; then
        fail "Another PodcastDrive run is already active (PID ${LOCK_HOLDER_PID}). Wait for it to finish, or stop it with: kill ${LOCK_HOLDER_PID}"
    fi
    # The lock is held but the recorded PID is gone or unreadable: deleting
    # $LOCK_FILE would NOT release the lock, it would only let the next run open
    # a different inode and lock that instead.
    fail "Another process holds ${LOCK_FILE}. Find it with: lsof ${LOCK_FILE} — do not delete the lock file, that does not release the lock."
fi
printf '%s\n' "$$" >"$LOCK_FILE"

# --- Help ---
show_help() {
    cat << 'HELPEOF'
PodcastDrive — run.sh

Usage:
  ./run.sh [OPTIONS] [TARGETS...]

Options:
  --help            Show this help message and exit
  --dry-run         Preview mode — no downloads, uploads, or deletions
  --reset           Delete ALL S3 data for enabled podcasts (prompts for confirmation)
  --reset --force   Same as --reset but skip the confirmation prompt
  --clear-cache <slug|all>
                    Delete ad-segments cache for a podcast (forces re-detection on next run)
  --reprocess <target|all>
                    Delete episodes + ad cache, then re-sync with current ad-removal settings.
                    Useful after tuning ad-detection parameters or upgrading the Bedrock model.

Targets (optional — if omitted, processes all enabled podcasts from config):
  PLxxxxxxxxxx      YouTube playlist ID
  @ChannelHandle    YouTube channel handle
  https://...       YouTube URL (playlist, channel, or video)

Reprocess targets:
  PLxxxxxxxxxx      YouTube playlist ID
  @ChannelHandle    YouTube channel handle
  podcast-slug      Slug of an RSS podcast (as shown in S3)
  all               Reprocess all enabled podcasts

Environment:
  All behaviour is configured via config.env (see config.env.example).
  Key variables: S3_BUCKET, CLOUDFRONT_BASE, REMOVE_ADS, MAX_AGE_DAYS, etc.
  See README.md for the full environment variable reference.

Examples:
  ./run.sh                                  # sync all enabled podcasts
  ./run.sh --dry-run                        # preview what would happen
  ./run.sh @aliabdaal                       # sync a specific YouTube channel
  ./run.sh --reprocess all                  # re-download + re-clean everything
  ./run.sh --reprocess @aliabdaal           # re-clean one channel
  ./run.sh --clear-cache all                # force ad re-detection on next run
  ./run.sh --reset --force                  # wipe all S3 data (no prompt)
HELPEOF
    exit 0
}

# --- Parse flags: --dry-run, --reset, --force ---
DRY_RUN=false
DO_RESET=false
DO_CLEAR_CACHE=false
DO_REPROCESS=false
FORCE=false
ARGS=()
for arg in "$@"; do
    if [[ "$arg" == "--help" ]] || [[ "$arg" == "-h" ]]; then
        show_help
    fi
done
for arg in "$@"; do
    if [[ "$arg" == "--dry-run" ]]; then
        DRY_RUN=true
    elif [[ "$arg" == "--reset" ]]; then
        DO_RESET=true
    elif [[ "$arg" == "--force" ]]; then
        FORCE=true
    elif [[ "$arg" == "--clear-cache" ]]; then
        DO_CLEAR_CACHE=true
    elif [[ "$arg" == "--reprocess" ]]; then
        DO_REPROCESS=true
    else
        ARGS+=("$arg")
    fi
done
set -- "${ARGS[@]+"${ARGS[@]}"}"

if [ "$DRY_RUN" = true ]; then
    echo ">>> DRY-RUN mode: no files will be downloaded, uploaded, or deleted <<<"
    echo ""
fi

# --- Load config ---
section "1 / 2  Environment (config.env)"
CONFIG_FILE="${SCRIPT_DIR}/config.env"
if [ -f "$CONFIG_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$CONFIG_FILE"
    set +a
    ok "config.env loaded"
else
    fail "config.env not found — copy config.env.example and fill in your values"
fi
# config.env may have moved LOG_DIR. The lock flag and run record keep their
# earlier paths: they are private to this run, and the traps already know them.
LOG_DIR="${LOG_DIR/#\~/$HOME}"
mkdir -p "$LOG_DIR"
export LOG_DIR

# --- Setup venv (recreate if missing, broken, or built under a different path) ---
section "2 / 2  Python environment"
if [ ! -d "${SCRIPT_DIR}/.venv" ]; then
    info "Creating virtual environment..."
    python3 -m venv "${SCRIPT_DIR}/.venv"
elif ! "${SCRIPT_DIR}/.venv/bin/python3" -c "import sys; sys.exit(0)" 2>/dev/null; then
    warn "Virtual environment is broken (interpreter not executable) — recreating..."
    rm -rf "${SCRIPT_DIR}/.venv"
    python3 -m venv "${SCRIPT_DIR}/.venv"
elif ! grep -qF "${SCRIPT_DIR}" <<<"$(head -1 "${SCRIPT_DIR}/.venv/bin/pip" 2>/dev/null)"; then
    warn "Virtual environment has stale shebangs (built under a different path) — recreating..."
    rm -rf "${SCRIPT_DIR}/.venv"
    python3 -m venv "${SCRIPT_DIR}/.venv"
fi

VENV_PIP="${SCRIPT_DIR}/.venv/bin/pip"
VENV_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
export PATH="${HOME}/.deno/bin:${SCRIPT_DIR}/.venv/bin:$PATH"
ok "Virtual environment ready"

# --- Deno prerequisite (required for YouTube JS challenge solver) ---
# yt-dlp's remote "ejs" component solves YouTube's n-challenge by executing
# JavaScript. Without a JS runtime (deno), extraction degrades to storyboard-only
# formats and every download fails with "Requested format is not available".
# ${HOME}/.deno/bin is already on PATH (set above), which is where the official
# installer places the binary.
if command -v deno >/dev/null 2>&1; then
    ok "deno available: $(deno --version 2>/dev/null | head -1)"
else
    info "deno not found — installing (required for YouTube JS challenge solver)..."
    curl -fsSL https://deno.land/install.sh | sh || true
    hash -r 2>/dev/null || true
    if command -v deno >/dev/null 2>&1; then
        ok "deno installed: $(deno --version 2>/dev/null | head -1)"
    else
        fail "deno installation failed — cannot proceed (install manually: curl -fsSL https://deno.land/install.sh | sh)"
    fi
fi

# Install dependencies if missing
if ! "${VENV_PYTHON}" -c "import yt_dlp, boto3, yaml, certifi" 2>/dev/null; then
    info "Installing dependencies..."
    if [ -f "${SCRIPT_DIR}/requirements.txt" ]; then
        "${VENV_PIP}" install --quiet -r "${SCRIPT_DIR}/requirements.txt"
    else
        "${VENV_PIP}" install --quiet yt-dlp boto3 pyyaml certifi
    fi
fi
ok "Python dependencies installed"

# --- Run folder: $LOG_DIR/runs/YYYY/MM/DD/<run-id>/, uploaded when the run ends ---
RUN_MODE=sync
[ "$DO_REPROCESS" = true ] && RUN_MODE=reprocess
[ "$DO_CLEAR_CACHE" = true ] && RUN_MODE=clear_cache
[ "$DO_RESET" = true ] && RUN_MODE=reset
[ "$DRY_RUN" = true ] && RUN_MODE="dry_run"
runlog_start sync "$RUN_MODE"

# Auto-update yt-dlp (YouTube changes download signatures frequently; stale yt-dlp → 403)
YT_DLP_AGE_DAYS="${YT_DLP_UPDATE_INTERVAL_DAYS:-7}"
YT_DLP_MARKER="${SCRIPT_DIR}/.venv/.ytdlp_updated"
if [ ! -f "$YT_DLP_MARKER" ] || [ "$(find "$YT_DLP_MARKER" -mtime "+${YT_DLP_AGE_DAYS}" 2>/dev/null)" ]; then
    "${VENV_PIP}" install --quiet --upgrade yt-dlp 2>/dev/null && touch "$YT_DLP_MARKER"
    ok "yt-dlp updated (checked every ${YT_DLP_AGE_DAYS}d)"
else
    ok "yt-dlp up to date (last checked <${YT_DLP_AGE_DAYS}d ago)"
fi

# Auto-refresh cookies if stale (Mac only — requires browser for Keychain access)
COOKIE_MAX_AGE_HOURS="${COOKIE_REFRESH_HOURS:-4}"
if [ "$(uname)" = "Darwin" ] && [ -f "${SCRIPT_DIR}/refresh_cookies.sh" ]; then
    COOKIES="${SCRIPT_DIR}/cookies.txt"
    if [ ! -f "$COOKIES" ] || [ "$(find "$COOKIES" -mmin "+$((COOKIE_MAX_AGE_HOURS * 60))" 2>/dev/null)" ]; then
        if COOKIE_ERR=$("${SCRIPT_DIR}/refresh_cookies.sh" 2>&1); then
            ok "Cookies refreshed (>${COOKIE_MAX_AGE_HOURS}h old)"
            runlog_emit cookie_refresh result=refreshed
        else
            COOKIE_REASON=$(printf '%s\n' "$COOKIE_ERR" | tail -n 1 | cut -c1-200)
            warn "Cookie refresh failed (using existing): ${COOKIE_REASON}"
            runlog_emit cookie_refresh result=failed "reason=${COOKIE_REASON}"
        fi
    else
        ok "Cookies fresh (<${COOKIE_MAX_AGE_HOURS}h old)"
        runlog_emit cookie_refresh result=fresh
    fi
fi

# --- Defaults ---
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-west-2}"

# Required — must be set in config.env
: "${S3_BUCKET:?S3_BUCKET must be set in config.env}"
: "${CLOUDFRONT_BASE:?CLOUDFRONT_BASE must be set in config.env}"
export S3_BUCKET
export CLOUDFRONT_BASE
export CLOUDFRONT_DISTRIBUTION_ID="${CLOUDFRONT_DISTRIBUTION_ID:-}"
export MAX_DOWNLOADS_PER_RUN="${MAX_DOWNLOADS_PER_RUN:-10}"
export MAX_AGE_DAYS="${MAX_AGE_DAYS:-7}"
export SLEEP_BETWEEN_DOWNLOADS="${SLEEP_BETWEEN_DOWNLOADS:-5}"
export CONFIG_PROVIDER="${CONFIG_PROVIDER:-yaml}"
export PODCASTS_YAML="${PODCASTS_YAML:-${SCRIPT_DIR}/podcasts.yaml}"
# Appended, not assigned, so an inherited PYTHONPATH survives. Kept even
# though `pip install -e .` is now supported: run.sh must work standalone on a
# fresh machine without an install step.
export PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:$PYTHONPATH}"

# --- Runner identification ---
# Auto-detect: hostname + trigger source (schedule/manual)
# TRIGGER can be set by the launchd/cron wrapper; defaults to "manual".
# Without it, a launchd job is recognised by XPC_SERVICE_NAME, but only when
# that job's own arguments run run.sh: launchd passes its label down to every
# child, so a shell inside a tmux server or gateway agent carries one too.
# Terminal apps set "application.<bundle id>" and plain shells "0" or nothing.
if [ -z "${TRIGGER:-}" ] && [ -n "${XPC_SERVICE_NAME:-}" ] && [ "${XPC_SERVICE_NAME}" != "0" ] \
    && [ "${XPC_SERVICE_NAME#application.}" = "${XPC_SERVICE_NAME}" ] \
    && command -v launchctl >/dev/null 2>&1 \
    && grep -q 'run\.sh' <<<"$(launchctl print "gui/$(id -u)/${XPC_SERVICE_NAME}" 2>/dev/null || true)"; then
    export TRIGGER=schedule
fi
_HOSTNAME=$(hostname -s 2>/dev/null || echo "unknown")
export RUNNER="${RUNNER:-${_HOSTNAME}/${TRIGGER:-manual}}"

# --- Distributed lock (prevents concurrent runs across machines) ---
# Lease length and renewal cadence. The lease is deliberately shorter than a
# long sync: the heartbeat below extends it, so an abandoned run is reclaimable
# within LOCK_TTL_SECONDS instead of blocking every machine for hours.
LOCK_TTL_SECONDS="${LOCK_TTL_SECONDS:-1800}"
LOCK_RENEW_INTERVAL="${LOCK_RENEW_INTERVAL:-300}"
# Per run, so each run folder carries its own heartbeat history.
LOCK_RENEWAL_LOG="${RUN_DIR:-$LOG_DIR}/lock_renewal.log"

if [ "$DRY_RUN" = false ]; then
  LOCK_EXIT=0
  LOCK_OUTPUT=$("${VENV_PYTHON}" -m distributed_lock acquire --ttl "$LOCK_TTL_SECONDS" 2>&1) || LOCK_EXIT=$?
  if [ "$LOCK_EXIT" -eq 99 ]; then
    warn "Another machine is running PodcastDrive: ${LOCK_OUTPUT#LOCKED:}"
    warn "Skipping this run."
    RUNLOG_STATUS=lock_conflict
    runlog_emit lock action=conflict "holder=${LOCK_OUTPUT#LOCKED:}"
    exit 0
  elif [ "$LOCK_EXIT" -ne 0 ]; then
    # Fail closed: without a verified lease a second machine could be writing
    # the same feeds and episodes, so refuse the run instead of guessing.
    RUNLOG_STATUS=lock_failed
    runlog_emit lock action=failed "exit_code=${LOCK_EXIT}"
    fail "Could not acquire the distributed lock: ${LOCK_OUTPUT} — refusing to run unprotected."
  fi
  DIST_LOCK_HELD=true
  runlog_emit lock action=acquired "ttl=${LOCK_TTL_SECONDS}"

  # Renew the lease in the background so runs longer than the TTL keep it.
  # If renewal loses the lease, stop this shell immediately: continuing could
  # write concurrently with the runner that acquired the replacement lease.
  # The flag file distinguishes a lost lease from an operator's Ctrl-C. The
  # runner is signalled FIRST, while it is still blocked waiting on its
  # foreground child: bash defers the trap until that command returns, so the
  # TERM is queued rather than racing against normal execution (on Linux the
  # racing TERM killed the shell before on_terminate could run, which left the
  # lease to be wrongly released). Only then is the foreground child killed, so
  # the wait returns and bash runs the queued trap. pkill also matches this
  # subshell, which is harmless now that the runner has already been signalled.
  (
      # Cleanup must stop and reap the actual heartbeat before releasing the
      # lease. Killing just this wrapper subshell would orphan its Python child.
      heartbeat_pid=""
      stop_heartbeat() {
          # Ignore repeated TERM while waiting for the child to exit.
          trap "" TERM
          # If TERM arrives between launch and $! assignment, the child is
          # still discoverable as this subshell's only background job.
          if [ -z "$heartbeat_pid" ]; then
              heartbeat_pid=$(jobs -pr)
          fi
          if [ -n "$heartbeat_pid" ]; then
              kill "$heartbeat_pid" 2>/dev/null || true
              wait "$heartbeat_pid" 2>/dev/null || true
          fi
          exit 0
      }
      trap stop_heartbeat TERM
      "${VENV_PYTHON}" -m distributed_lock heartbeat \
          --ttl "$LOCK_TTL_SECONDS" --interval "$LOCK_RENEW_INTERVAL" \
          >>"$LOCK_RENEWAL_LOG" 2>&1 &
      heartbeat_pid=$!
      if wait "$heartbeat_pid"; then
          :
      else
          : > "$LEASE_LOST_FLAG"
          warn "Distributed lock heartbeat failed; stopping this run to avoid concurrent writes. See ${LOCK_RENEWAL_LOG}"
          kill -TERM "$RUNNER_PID" 2>/dev/null || true
          pkill -TERM -P "$RUNNER_PID" 2>/dev/null || true
      fi
  ) &
  LOCK_RENEW_PID=$!
  ok "Distributed lock held (lease ${LOCK_TTL_SECONDS}s, renewed every ${LOCK_RENEW_INTERVAL}s)"
fi

# --- Ad-cache helpers (shared by --clear-cache and --reprocess) ---
# List the episode IDs a podcast owns, from its S3 episode objects. Revision
# suffixes (<id>.rN.mp3, written when an episode is repaired) map back to the
# same ID.
episode_ids_for_slug() {
    aws s3 ls "s3://${S3_BUCKET}/${1}/episodes/" 2>/dev/null \
        | awk '{print $4}' \
        | sed -e 's/\.mp3$//' -e 's/\.r[0-9][0-9]*$//' \
        | grep -v '^$' \
        | sort -u
}

# Delete the ad-segments cache entries belonging to ONE podcast slug.
#
# Two layouts coexist. RSS podcasts namespace their cache under
# transcribe-cache/<slug>/, so the slug prefix is enough. YouTube playlists
# predate namespacing and still write flat keys (transcribe-cache/<id>_ads.json)
# that carry no slug, so the only way to scope them is by the playlist's own
# episode IDs. Deleting every flat key when one playlist was asked for would
# throw away every other podcast's Bedrock results, so we never do that here.
clear_ad_cache_for_slug() {
    local slug="$1"
    local ids="$2"
    local deleted=0
    local key

    while IFS= read -r key; do
        [ -n "$key" ] || continue
        aws s3 rm "s3://${S3_BUCKET}/${key}" --quiet 2>/dev/null && deleted=$((deleted + 1))
    done < <(
        {
            # Namespaced layout: every ad cache under the slug prefix.
            aws s3 ls "s3://${S3_BUCKET}/transcribe-cache/${slug}/" --recursive 2>/dev/null \
                | awk '{print $4}'
            # Flat layout: only the keys named after an episode this podcast
            # owns, matched against a real listing so the count stays honest
            # (aws s3 rm succeeds silently on a key that was never there).
            if [ -n "$ids" ]; then
                aws s3 ls "s3://${S3_BUCKET}/transcribe-cache/" 2>/dev/null | awk '{print $4}' \
                    | grep -F -x -f <(printf '%s\n' "$ids" | sed 's/$/_ads.json/') \
                    | sed 's|^|transcribe-cache/|'
            fi
        } | grep '_ads\.json$' | sort -u
    )

    info "Cleared ${deleted} ad-cache entry/entries for ${slug} (transcripts kept)"
}

# --- Reset mode: wipe all S3 data for enabled podcasts then exit ---
if [ "$DO_RESET" = true ]; then
    FORCE_FLAG=""
    if [ "$FORCE" = true ]; then
        FORCE_FLAG="--force"
    fi
    PODCAST_DRY_RUN="false" "${VENV_PYTHON}" -c "
import sys, os
from logger_config import setup_logging
setup_logging()
from reset import run_reset
force = '--force' in sys.argv[1:]
sys.exit(run_reset(force=force))
" ${FORCE_FLAG}
    exit $?
fi

# --- Cache-bust mode: delete ad-segments cache for a podcast slug ---
if [ "${DO_CLEAR_CACHE:-false}" = true ]; then
    TARGET_SLUG="${1:-}"
    if [ -z "$TARGET_SLUG" ]; then
        fail "--clear-cache requires a podcast slug or 'all' as argument"
    fi
    if [ "$TARGET_SLUG" = "all" ]; then
        PREFIX="transcribe-cache/"
        echo "Clearing ALL ad-segments caches under s3://${S3_BUCKET}/${PREFIX}"
        aws s3 rm "s3://${S3_BUCKET}/${PREFIX}" --recursive --exclude "*" --include "*_ads.json"
    else
        echo "Clearing ad-segments cache for: ${TARGET_SLUG}"
        clear_ad_cache_for_slug "$TARGET_SLUG" "$(episode_ids_for_slug "$TARGET_SLUG")"
    fi
    exit 0
fi

# --- Record run start (S3 history) ---
# Deliberately after the early-exit modes above: --reset and --clear-cache are
# not sync runs, so a record opened before them would always be closed out as
# interrupted. Everything from here on does reach the end-of-run block or the
# EXIT trap.
if [ "$DRY_RUN" = false ]; then
  PODCAST_RUN_RECORD="$RUN_RECORD_FILE" "${VENV_PYTHON}" -c '
import json, os

from run_history import record_run_start, save_run_history

record = record_run_start()
save_run_history(record)
# Kept on disk so the end-of-run block — or the EXIT trap, if the run dies
# first — can close this record out instead of leaving it on "running".
with open(os.environ["PODCAST_RUN_RECORD"], "w") as handle:
    json.dump(record, handle)
' 2>/dev/null || true
fi

# --- Reprocess mode: delete episodes + cache, then fall through to normal sync ---
if [ "${DO_REPROCESS:-false}" = true ]; then
    # Determine which slug(s) to reprocess
    REPROCESS_TARGETS=()
    if [ $# -gt 0 ] && [ "$1" != "all" ]; then
        REPROCESS_TARGETS=("$@")
    fi

    if [ ${#REPROCESS_TARGETS[@]} -eq 0 ] && [ "${1:-}" != "all" ] && [ $# -eq 0 ]; then
        fail "--reprocess requires a playlist ID, @handle, or 'all' as argument.
  Examples:
    ./run.sh --reprocess PLxxxxxxxxx
    ./run.sh --reprocess @channelHandle
    ./run.sh --reprocess all"
    fi

    section "Reprocess: clearing S3 episodes + ad-segment caches"

    # Resolve slugs
    SLUGS=()
    if [ "${1:-}" = "all" ]; then
        info "Reprocessing ALL enabled podcasts"
        # Collect all slugs from config
        SLUG_LIST=$("${VENV_PYTHON}" -c "
import sys, os, re
from config_provider import get_config_provider, get_podcast_config_provider
from utils import extract_playlist_id

slugs = []
try:
    yt = get_config_provider()
    for p in yt.get_podcasts():
        if not p.enabled: continue
        try:
            slugs.append(extract_playlist_id(p.url))
        except Exception:
            pass
except Exception:
    pass
try:
    rss = get_podcast_config_provider()
    for p in rss.get_podcasts():
        if not p.enabled: continue
        slug = p.name.lower()
        slug = re.sub(r'[^a-z0-9]+', '-', slug).strip('-')[:60] or 'podcast'
        slugs.append(slug)
except Exception:
    pass
for s in slugs:
    print(s)
" 2>/dev/null)
        while IFS= read -r slug; do
            [ -n "$slug" ] && SLUGS+=("$slug")
        done <<< "$SLUG_LIST"
    else
        for INPUT in "${REPROCESS_TARGETS[@]}"; do
            if [[ "$INPUT" == @* ]]; then
                SLUGS+=("$INPUT")
            elif [[ "$INPUT" == PL* ]] || [[ "$INPUT" == UU* ]] || [[ "$INPUT" == UC* ]]; then
                SLUGS+=("$INPUT")
            elif [[ "$INPUT" == http* ]]; then
                # Extract playlist ID from URL
                SLUG=$("${VENV_PYTHON}" -c "
from utils import extract_playlist_id
print(extract_playlist_id('$INPUT'))
" 2>/dev/null || echo "$INPUT")
                SLUGS+=("$SLUG")
            else
                # Raw RSS podcast slug (e.g. a podcast name or slug like "the-best-one-yet").
                # Mark it so we clear positional args after cleanup — the sync phase must NOT
                # try to treat this as a YouTube playlist ID.
                SLUGS+=("$INPUT")
                HAS_RSS_SLUG=true
            fi
        done
    fi

    if [ ${#SLUGS[@]} -eq 0 ]; then
        fail "Could not resolve any podcast slugs to reprocess"
    fi

    echo "  Will reprocess ${#SLUGS[@]} podcast(s):"
    for slug in "${SLUGS[@]}"; do
        echo "    • $slug"
    done
    echo ""

    for slug in "${SLUGS[@]}"; do
        # Read the episode IDs first: the flat ad-cache keys are named after
        # them, and the delete below is what would otherwise erase that link.
        EPISODE_IDS="$(episode_ids_for_slug "$slug")"

        # Delete episode MP3s
        EP_PREFIX="${slug}/episodes/"
        EP_COUNT=$(aws s3 ls "s3://${S3_BUCKET}/${EP_PREFIX}" 2>/dev/null | wc -l | tr -d " " || true)
        EP_COUNT="${EP_COUNT:-0}"
        if [ "$EP_COUNT" -gt 0 ] 2>/dev/null; then
            info "Deleting ${EP_COUNT} episode(s) from s3://${S3_BUCKET}/${EP_PREFIX}"
            aws s3 rm "s3://${S3_BUCKET}/${EP_PREFIX}" --recursive --quiet
        else
            info "No episodes in S3 for ${slug} — nothing to delete"
        fi

        # Delete feed.xml and manifest
        aws s3 rm "s3://${S3_BUCKET}/${slug}/feed.xml" --quiet 2>/dev/null || true
        aws s3 rm "s3://${S3_BUCKET}/${slug}/manifest.json" --quiet 2>/dev/null || true

        # Clear this podcast's ad-segments cache (transcripts stay - they save Transcribe cost)
        clear_ad_cache_for_slug "$slug" "$EPISODE_IDS"
    done

    ok "Cleared episodes + ad caches. Now re-syncing with ad removal..."
    echo ""

    # Clear positional args and fall through to normal sync
    # (process all from config, which will now re-download the deleted episodes)
    #
    # We clear args in two cases:
    #   1. The target was "all"
    #   2. The target was a raw RSS podcast slug (e.g. "The Best One Yet" / "the-best-one-yet")
    #      — these are NOT valid YouTube playlist IDs and must not be passed to the sync phase,
    #      which would try to call extract_playlist_id() on them and raise:
    #      "Playlist ID contains unsafe characters".
    if [ "${1:-}" = "all" ] || [ "${HAS_RSS_SLUG:-false}" = "true" ]; then
        set --
    fi
fi

# --- Track overall run status ---
RUN_STATUS="success"
NOTIFY_RESULTS="${LOG_DIR}/.notify_results.json"
echo "[]" > "$NOTIFY_RESULTS"
export NOTIFY_RESULTS

# --- Preflight checks ---
PODCAST_DRY_RUN="$DRY_RUN" "${VENV_PYTHON}" -c "
import sys, os
from preflight import run_preflight
dry_run = os.environ.get('PODCAST_DRY_RUN', 'false') == 'true'
run_preflight(dry_run=dry_run)
" || exit 1

if [ $# -gt 0 ]; then
    # --- CLI mode: process specific playlists ---
    for INPUT in "$@"; do
        if [[ "$INPUT" == http* ]]; then
            URL="$INPUT"
        elif [[ "$INPUT" == @* ]]; then
            URL="https://www.youtube.com/${INPUT}/videos"
        elif [[ "$INPUT" == PL* ]] || [[ "$INPUT" == UU* ]] || [[ "$INPUT" == UC* ]]; then
            URL="https://www.youtube.com/playlist?list=$INPUT"
        else
            URL="https://www.youtube.com/playlist?list=$INPUT"
        fi

        echo ""
        echo "=========================================="
        echo "Processing: $URL"
        echo "=========================================="
        PODCAST_DRY_RUN="$DRY_RUN" "${VENV_PYTHON}" -m orchestrator urls "$URL" \
            || { echo "ERROR: Failed processing $URL"; RUN_STATUS="partial_failure"; }
    done
else
    # --- Config mode: process all enabled podcasts from config provider ---
    PODCAST_DRY_RUN="$DRY_RUN" "${VENV_PYTHON}" -m orchestrator youtube \
        || { echo "ERROR: Failed processing YouTube podcasts"; RUN_STATUS="partial_failure"; }

    # --- RSS Podcast feeds (Source=Podcast) ---
    PODCAST_DRY_RUN="$DRY_RUN" "${VENV_PYTHON}" -m orchestrator rss \
        || { echo "ERROR: Failed processing RSS podcast feeds"; RUN_STATUS="partial_failure"; }
fi

# --- Run complete summary ---
ELAPSED=$(( SECONDS ))
ELAPSED_MIN=$(( ELAPSED / 60 ))
ELAPSED_SEC=$(( ELAPSED % 60 ))
echo ""
section "Run Complete"
if [ "$RUN_STATUS" = "success" ]; then
    ok "Finished in ${ELAPSED_MIN}m ${ELAPSED_SEC}s"
else
    warn "Finished with partial failures in ${ELAPSED_MIN}m ${ELAPSED_SEC}s"
fi
echo "  Runner: ${RUNNER}"
echo "  Log dir: ${LOG_DIR}"
echo "  Timestamp: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"

# --- Record run end + upload logs to S3 ---
if [ "$DRY_RUN" = false ]; then
  PODCAST_RUN_STATUS="$RUN_STATUS" PODCAST_RUN_RECORD="$RUN_RECORD_FILE" "${VENV_PYTHON}" -c "
import os
from run_history import finalize_run_record
from log_uploader import upload_run_log
finalize_run_record(
    os.environ[\"PODCAST_RUN_RECORD\"],
    status=os.environ.get(\"PODCAST_RUN_STATUS\", \"success\"),
    notify_file=os.environ.get(\"NOTIFY_RESULTS\", \"\"),
    run_dir=os.environ.get(\"RUN_DIR\", \"\"),
)
upload_run_log()
" 2>/dev/null || true

  # --- Send run notification (via Herald if installed) ---
  PODCAST_RUN_ELAPSED="$ELAPSED" PODCAST_RUN_STATUS="$RUN_STATUS" "${VENV_PYTHON}" -c "
import json, os
from notifier import send_run_notification
notify_file = os.environ.get(\"NOTIFY_RESULTS\", \"\")
if notify_file and os.path.exists(notify_file):
    results = json.load(open(notify_file))
    send_run_notification(
        results,
        elapsed_secs=int(os.environ.get(\"PODCAST_RUN_ELAPSED\", \"0\")),
        status=os.environ.get(\"PODCAST_RUN_STATUS\", \"success\"),
    )
" 2>/dev/null || true
fi

# Preserve notification and history writes before signaling a partial run to callers.
RUNLOG_STATUS="$RUN_STATUS"
if [ "$RUN_STATUS" != "success" ]; then
    exit 1
fi
exit 0
