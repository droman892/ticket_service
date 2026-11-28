#!/bin/sh
# Shared by the hooks in this folder: runs scripts/repo_checks.py with the
# project's .venv Python. Enable the hooks once per clone with:
#
#   git config core.hooksPath .githooks
#
# Every gate also runs in CI, so `git commit --no-verify` or
# `git push --no-verify` only moves a failure from here to GitHub.
set -eu

root="$(git rev-parse --show-toplevel)"

if [ -x "$root/.venv/Scripts/python.exe" ]; then
    python="$root/.venv/Scripts/python.exe"
elif [ -x "$root/.venv/bin/python" ]; then
    python="$root/.venv/bin/python"
else
    echo "hook: no .venv found in $root. Create it and install the dev dependencies (see README Setup)." >&2
    exit 1
fi

cd "$root"
exec "$python" scripts/repo_checks.py "$@"
