#!/usr/bin/env bash
set -u

#
# notify_all.sh
# Receives a Codex notify event payload and forwards it to Telegram via
# notify_telegram.py. It also triggers local desktop and sound notifications
# on Linux as a convenience fallback.
#

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${TELEGRAM_BRIDGE_ENV_PATH:-$SCRIPT_DIR/.env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

payload="${1-}"
if [ -n "$payload" ]; then
  python3 "$SCRIPT_DIR/notify_telegram.py" "$payload"
else
  # Fallback if the caller provides the event payload via stdin.
  if read -r stdin_payload; then
    python3 "$SCRIPT_DIR/notify_telegram.py" "$stdin_payload"
  fi
fi

notify_title="${DESKTOP_NOTIFY_TITLE:-Codex}"
notify_message="${DESKTOP_NOTIFY_MESSAGE:-Response ready}"
audio_path="${NOTIFY_AUDIO_PATH:-$HOME/scripts/codex-done.oga}"

if command -v notify-send >/dev/null 2>&1; then
  notify-send "$notify_title" "$notify_message" || true
fi
if [ -n "$audio_path" ] && [ -f "$audio_path" ] && command -v paplay >/dev/null 2>&1; then
  paplay "$audio_path" || true
fi
