#!/usr/bin/env sh
set -eu

repo_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 -I "$repo_dir/skills/setup-codex-tmux-sessions/scripts/install.py" --install-skill "$@"
