#!/usr/bin/env bash
# Start a batch so that it keeps running after you close X2Go or log out (D-117).
#
#     bash scripts/start_batch.sh configs/batches/my_batch.yml [--tracking-processes N] #         [--retry-failed] [--only JOB ...]
#
# Tracking processes (D-120): notebook 01 splits the satellites of one task over
# N worker processes.  The script shows the cores and the load of this computer
# and asks for N (Enter: the default).  --tracking-processes N skips the question.
# With no terminal to ask (for example from cron) it uses the default.
#
# With tmux, the batch runs in a tmux session named gnss-<batch file name>.
# You can look at it live later:  tmux attach -t gnss-<name>   (leave with Ctrl+B, then D)
# Without tmux, it runs under nohup and writes its screen output to a file.
#
# The runner keeps its own state, logs and summary.  Read the summary at any time:
#     uv run --frozen python -m batch status configs/batches/my_batch.yml

set -euo pipefail

# Tunable value: change it here or set it in the shell before the run.
DEFAULT_TRACKING_PROCESSES="${DEFAULT_TRACKING_PROCESSES:-8}"

if [[ $# -lt 1 ]]; then
    echo "Usage: bash scripts/start_batch.sh <batch file> [runner options]" >&2
    exit 2
fi
BATCH_FILE="$1"; shift

# Take --tracking-processes out of the arguments; pass the rest to the runner.
TRACKING_PROCESSES=""
RUNNER_ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --tracking-processes) TRACKING_PROCESSES="${2:-}"; shift 2 ;;
        --tracking-processes=*) TRACKING_PROCESSES="${1#*=}"; shift ;;
        *) RUNNER_ARGS+=("$1"); shift ;;
    esac
done
if [[ ! -f "$BATCH_FILE" ]]; then
    echo "Batch file not found: $BATCH_FILE" >&2; exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BATCH_PATH="$(cd "$(dirname "$BATCH_FILE")" && pwd)/$(basename "$BATCH_FILE")"
NAME="gnss-$(basename "$BATCH_FILE" .yml)"
# --frozen: never change the installed packages in the middle of a long run.

if [[ -z "$TRACKING_PROCESSES" ]]; then
    if [[ -t 0 ]]; then
        # Show what is free now, so the choice fits the load of the shared server.
        CORES="$(nproc 2>/dev/null || echo '?')"
        LOAD="$(cut -d' ' -f1 /proc/loadavg 2>/dev/null || echo '?')"
        echo "This computer: $CORES cores, load average (1 min) $LOAD."
        echo "Each tracking process uses about 1 core and 0.5 GB of memory."
        read -r -p "Tracking processes per task [$DEFAULT_TRACKING_PROCESSES]: " TRACKING_PROCESSES
    fi
    TRACKING_PROCESSES="${TRACKING_PROCESSES:-$DEFAULT_TRACKING_PROCESSES}"
fi
if ! [[ "$TRACKING_PROCESSES" =~ ^[1-9][0-9]*$ ]]; then
    echo "Tracking processes must be a whole number of 1 or more, got '$TRACKING_PROCESSES'." >&2
    exit 2
fi
echo "Tracking processes per task: $TRACKING_PROCESSES"

# env: the runner gives its environment to each task, and notebook 01 reads
# GNSS_TRACKING_PROCESSES (utils/tracking_runner.py).
CMD=(env "GNSS_TRACKING_PROCESSES=$TRACKING_PROCESSES" uv run --frozen python -m batch run "$BATCH_PATH"
     ${RUNNER_ARGS[@]+"${RUNNER_ARGS[@]}"})

cd "$REPO_ROOT"
# Check the batch file first, so a typing error shows here and not in a hidden session.
uv run --frozen python -m batch plan "$BATCH_PATH" >/dev/null

if command -v tmux >/dev/null; then
    if tmux has-session -t "$NAME" 2>/dev/null; then
        echo "A tmux session '$NAME' exists already. Look at it: tmux attach -t $NAME" >&2
        exit 1
    fi
    # The shell stays open at the end, so you can read the last lines.
    tmux new-session -d -s "$NAME" -c "$REPO_ROOT" \
        "$(printf '%q ' "${CMD[@]}"); echo; echo 'Batch runner ended. Press Enter to close.'; read"
    echo "Started in tmux session '$NAME'."
    echo "  Look at it:  tmux attach -t $NAME     (leave it running: Ctrl+B, then D)"
else
    OUT="$REPO_ROOT/local-data/$NAME.nohup.log"
    mkdir -p "$(dirname "$OUT")"
    nohup "${CMD[@]}" >>"$OUT" 2>&1 &
    echo "Started with nohup (PID $!). Screen output: $OUT"
    echo "  Follow it:  tail -f $OUT"
fi
echo "  Status:     uv run --frozen python -m batch status $BATCH_PATH"
