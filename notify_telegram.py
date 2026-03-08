#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "markdown-it-py", "sulguk>=0.11.1"]
# ///
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests
from markdown_it import MarkdownIt
from sulguk import transform_html

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = Path(os.environ.get("TELEGRAM_BRIDGE_ENV_PATH", BASE_DIR / ".env"))
STATE_PATH = Path(os.environ.get("TELEGRAM_BRIDGE_STATE_PATH", BASE_DIR / "state" / "bridge.state.json"))
ERR_PATH = STATE_PATH.parent / "telegram_error.log"
MAX_TELEGRAM_TEXT = 3900

_MD_RENDERER = MarkdownIt("commonmark", {"html": False})
_BULLET_RE = re.compile(r"(?m)^(\s*)•")
_LIST_PARA_RE = re.compile(r"(?s)<li([^>]*)>\s*<p>(.*?)</p>\s*</li>")


def _tighten_list_paragraphs(html: str) -> str:
    return _LIST_PARA_RE.sub(r"<li\1>\2</li>", html)


def load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        env[key] = value
    return env


def get_config_value(env_file: dict[str, str], key: str, *aliases: str) -> str | None:
    candidates = (key, *aliases)
    for name in candidates:
        value = os.environ.get(name)
        if value is not None and value.strip() != "":
            return value.strip()
    for name in candidates:
        value = env_file.get(name)
        if value is not None and value.strip() != "":
            return value.strip()
    return None


def load_notify_config() -> tuple[str, str]:
    env_file = load_dotenv(ENV_PATH)
    bot_token = get_config_value(env_file, "BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
    chat_id = get_config_value(
        env_file,
        "NOTIFY_CHAT_ID",
        "TELEGRAM_NOTIFY_CHAT_ID",
        "TELEGRAM_CHAT_ID",
    )

    if not bot_token:
        raise RuntimeError("Missing bot token: set BOT_TOKEN or TELEGRAM_BOT_TOKEN")
    if not chat_id:
        raise RuntimeError("Missing notify chat id: set NOTIFY_CHAT_ID or TELEGRAM_NOTIFY_CHAT_ID")

    return str(bot_token), str(chat_id)


def read_event_payload() -> dict:
    if len(sys.argv) > 1 and sys.argv[1].strip():
        return json.loads(sys.argv[1])

    stdin_payload = sys.stdin.read().strip()
    if stdin_payload:
        return json.loads(stdin_payload)

    raise RuntimeError("Missing event payload in argv[1] or stdin")


def _load_attached_sessions() -> set[str]:
    if not STATE_PATH.exists():
        return set()
    with STATE_PATH.open("r", encoding="utf-8") as f:
        state = json.load(f)
    chats = state.get("chats") or {}
    sessions: set[str] = set()
    for chat_state in chats.values():
        st = chat_state or {}
        for key in ("session_id", "resume_id"):
            sid = st.get(key)
            if isinstance(sid, str) and sid.strip():
                sessions.add(sid.strip())
    return sessions


def _post_telegram(bot_token: str, payload: dict[str, Any]) -> dict[str, Any]:
    r = requests.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json=payload,
        timeout=15,
    )
    try:
        data = r.json()
    except Exception:
        data = {"ok": False, "description": r.text}
    return {"status": r.status_code, "data": data}


def _split_text_chunks(text: str, max_len: int = MAX_TELEGRAM_TEXT) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, max_len)
        if cut <= 0:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    return chunks


def _send_chunked_plain(bot_token: str, chat_id: str, text: str) -> dict[str, Any]:
    last_result: dict[str, Any] = {"status": 200, "data": {"ok": True}}
    for chunk in _split_text_chunks(text):
        last_result = _post_telegram(
            bot_token,
            {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            },
        )
        if not (last_result["status"] == 200 and last_result["data"].get("ok") is True):
            return last_result
    return last_result


def main() -> None:
    bot_token, chat_id = load_notify_config()
    event = read_event_payload()
    thread_id = event.get("thread-id")
    attached_sessions = _load_attached_sessions()

    # Filter out notifications from unrelated Codex sessions.
    # If no session is attached in state, allow notifications as fallback.
    if not thread_id:
        return
    if attached_sessions and thread_id not in attached_sessions:
        return

    md = event["last-assistant-message"].rstrip()
    if thread_id:
        md += f"\n\n`codex resume {thread_id}`"

    html = _MD_RENDERER.render(md)
    html = _tighten_list_paragraphs(html)
    rendered = transform_html(html)

    text = _BULLET_RE.sub(r"\1-", rendered.text)
    entities = [dict(e) for e in rendered.entities]

    # First try rich entities (best formatting). If Telegram rejects entities
    # or text length, fallback to safe plain chunked messages.
    rich_result = _post_telegram(
        bot_token,
        {
            "chat_id": chat_id,
            "text": text,
            "entities": entities,
            "disable_web_page_preview": True,
        },
    )
    result = rich_result
    if not (rich_result["status"] == 200 and rich_result["data"].get("ok") is True):
        result = _send_chunked_plain(bot_token, chat_id, text)

    if not (result["status"] == 200 and result["data"].get("ok") is True):
        ERR_PATH.parent.mkdir(parents=True, exist_ok=True)
        ERR_PATH.write_text(
            "sendMessage failed\n"
            f"rich_attempt_status={rich_result['status']} rich_description={rich_result['data'].get('description', '')}\n"
            f"final_status={result['status']} final_description={result['data'].get('description', '')}\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        ERR_PATH.parent.mkdir(parents=True, exist_ok=True)
        ERR_PATH.write_text(f"error\n{ex}\n", encoding="utf-8")
        print(ex)
