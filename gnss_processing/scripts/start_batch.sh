#!/usr/bin/env bash
# Start a batch so that it keeps running after you close X2Go or log out (D-117).
#
#     bash scripts/start_batch.sh configs/batches/my_batch.yml [--retry-failed] [--only JOB ...]
#
# With tmux, the batch runs in a tmux session named gnss-<batch file name>.
# You can look at it live later:  tmux attach -t gnss-<name>   (leave with Ctrl+B, then D)
# Without tmux, it runs under nohup and writes its screen output to a file.
#
# The runner keeps its own state, logs and summary.  Read the summary at any time:
#     uv run --frozen python -m batch status configs/batches/my_batch.yml

set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: bash scripts/start_batch.sh <batch file> [runner options]" >&2
    exit 2
fi
BATCH_FILE="$1"; shift
if [[ ! -f "$BATCH_FILE" ]]; then
    echo "Batch file not found: $BATCH_FILE" >&2; exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BATCH_PATH="$(cd "$(dirname "$BATCH_FILE")" && pwd)/$(basename "$BATCH_FILE")"
NAME="gnss-$(basename "$BATCH_FILE" .yml)"
# --frozen: never change the installed packages in the middle of a long run.
CMD=(uv run --frozen python -m batch run "$BATCH_PATH" "$@")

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
