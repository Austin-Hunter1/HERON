#!/usr/bin/env bash
# Set up a standalone clone of gnss_processing on a Linux lab computer (D-117).
#
# Run it from the repository root after each `git clone`, and again when
# pyproject.toml or uv.lock changes:
#     bash scripts/setup_linux.sh
#
# What it does:
#   1. Gets the gnss-tools submodule.
#   2. Installs the Python packages into .venv with uv (uv.lock fixes the versions).
#   3. Registers the Jupyter kernel that executes the notebooks.
#   4. Makes .env from .env.example when .env is not there.
#   5. Runs the fast tests of the batch runner.
# It does not install uv or tmux.  It tells you when one of them is missing.

set -euo pipefail

# Tunable values: change them here or set them in the shell before the run.
KERNEL_NAME="${GNSS_NOTEBOOK_KERNEL:-gnss-processing}"
KERNEL_DISPLAY_NAME="${KERNEL_DISPLAY_NAME:-gnss-processing (uv)}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

step() { printf '\n== %s\n' "$*"; }

step "Check the tools"
if ! command -v git >/dev/null; then
    echo "git is missing. Ask the lab IT staff to install it." >&2; exit 1
fi
if ! command -v uv >/dev/null; then
    cat >&2 <<'EOF'
uv is missing. uv installs into your home folder and needs no admin rights:
    curl -LsSf https://astral.sh/uv/install.sh | sh
or, when curl is missing (as on sense-process1):
    wget -qO- https://astral.sh/uv/install.sh | sh
Then open a new terminal (or run: source ~/.local/bin/env) and run this script again.
EOF
    exit 1
fi
if command -v tmux >/dev/null; then
    echo "tmux: found."
else
    echo "tmux: not found. scripts/start_batch.sh will use nohup instead."
fi

step "Get the gnss-tools submodule"
git submodule update --init --recursive

step "Install the Python packages (uv sync)"
# --frozen: use uv.lock as it is.  The lab computer must get the same versions
# as the development computer, not newer ones.
uv sync --frozen

step "Register the Jupyter kernel '$KERNEL_NAME'"
uv run --frozen python -m ipykernel install --user --name "$KERNEL_NAME" \
    --display-name "$KERNEL_DISPLAY_NAME"

step "Check .env"
if [[ ! -f .env ]]; then
    cp .env.example .env
    sed -i "s|^GNSS_NOTEBOOK_KERNEL=.*|GNSS_NOTEBOOK_KERNEL=$KERNEL_NAME|" .env
    echo "Made .env from .env.example. Edit COLLECTS_PATH, OUTPUTS_PATH and RESOURCES_PATH now:"
    echo "    nano $REPO_ROOT/.env"
else
    for key in COLLECTS_PATH OUTPUTS_PATH GNSS_NOTEBOOK_PYTHON GNSS_NOTEBOOK_KERNEL; do
        grep -q "^$key=" .env || echo "WARNING: .env has no $key (see .env.example)."
    done
fi

step "Run the batch-runner tests"
uv run --frozen pytest -q tests/test_batch.py tests/test_run_notebook.py tests/test_segment_join.py

step "Done"
echo "Next: check a batch file, then start it:"
echo "    uv run --frozen python -m batch plan configs/batches/example.yml"
echo "    bash scripts/start_batch.sh configs/batches/example.yml"
