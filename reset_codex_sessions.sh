#!/usr/bin/env bash
set -euo pipefail

#
# reset_codex_sessions.sh
# Removes all Codex session files under $CODEX_HOME/sessions and truncates
# $CODEX_HOME/history.jsonl.
#

codex_home="${CODEX_HOME:-$HOME/.codex}"
sessions_dir="$codex_home/sessions"
history_file="$codex_home/history.jsonl"

if [ -d "$sessions_dir" ]; then
  find "$sessions_dir" -mindepth 1 -delete
fi

: > "$history_file"

echo "Codex sessions deleted from: $sessions_dir"
echo "Codex history truncated: $history_file"
