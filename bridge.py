#!/usr/bin/env python3
import json
import os
import re
import shlex
import subprocess
import time
import html
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import requests


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = Path(os.environ.get("TELEGRAM_BRIDGE_ENV_PATH", BASE_DIR / ".env"))
STATE_PATH = Path(os.environ.get("TELEGRAM_BRIDGE_STATE_PATH", BASE_DIR / "state" / "bridge.state.json"))
HISTORY_PATH = Path.home() / ".codex" / "history.jsonl"
SESSIONS_DIR = Path.home() / ".codex" / "sessions"
MAX_TELEGRAM_TEXT = 3900
TMP_DIR = BASE_DIR / "tmp"
SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def load_dotenv(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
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


def get_config_value(env_file: Dict[str, str], key: str, *aliases: str) -> Optional[str]:
    candidates = (key, *aliases)
    for name in candidates:
        value = os.environ.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    for name in candidates:
        value = env_file.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return None


def parse_csv_set(raw: Optional[str]) -> Set[str]:
    if not raw:
        return set()
    return {part.strip().lstrip("@").lower() for part in raw.split(",") if part.strip()}


def parse_csv_ids(raw: Optional[str]) -> Set[str]:
    if not raw:
        return set()
    return {part.strip() for part in raw.split(",") if part.strip()}


def parse_bool(raw: Optional[str], default: bool) -> bool:
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_config() -> Dict[str, Any]:
    env_file = load_dotenv(ENV_PATH)
    bot_token = get_config_value(env_file, "BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
    if not bot_token:
        raise RuntimeError("Missing BOT_TOKEN (or TELEGRAM_BOT_TOKEN)")
    allowed_usernames = parse_csv_set(get_config_value(env_file, "ALLOWED_USERNAMES"))
    allowed_user_ids = parse_csv_ids(get_config_value(env_file, "ALLOWED_USER_IDS"))
    if not allowed_usernames and not allowed_user_ids:
        raise RuntimeError("At least one allowed user is required: set ALLOWED_USERNAMES or ALLOWED_USER_IDS")
    return {
        "bot_token": bot_token,
        "allowed_usernames": allowed_usernames,
        "allowed_user_ids": allowed_user_ids,
        "default_cwd": str(Path(get_config_value(env_file, "DEFAULT_CWD") or str(Path.home())).expanduser()),
        "codex_bin": get_config_value(env_file, "CODEX_BIN") or "codex",
        "poll_timeout_seconds": int(get_config_value(env_file, "POLL_TIMEOUT_SECONDS") or 30),
        "poll_sleep_seconds": float(get_config_value(env_file, "POLL_SLEEP_SECONDS") or 1.0),
        "codex_timeout_seconds": int(get_config_value(env_file, "CODEX_TIMEOUT_SECONDS") or 900),
        "skip_git_repo_check": parse_bool(get_config_value(env_file, "SKIP_GIT_REPO_CHECK"), True),
        "log_level": (get_config_value(env_file, "LOG_LEVEL") or "info").strip().lower(),
    }


def log(cfg: Dict[str, Any], level: str, message: str) -> None:
    level = level.lower()
    rank = {"debug": 10, "info": 20, "warn": 30, "error": 40}
    configured = str(cfg.get("log_level", "info")).strip().lower()
    if rank.get(level, 20) < rank.get(configured, 20):
        return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} [{level.upper()}] {message}", flush=True)


def telegram_api(token: str, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    r = requests.post(url, json=payload, timeout=60)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data


def telegram_get_file_url(token: str, file_id: str) -> str:
    data = telegram_api(token, "getFile", {"file_id": file_id})
    file_path = data["result"]["file_path"]
    return f"https://api.telegram.org/file/bot{token}/{file_path}"


def send_message(token: str, chat_id: int, text: str, parse_mode: Optional[str] = None) -> None:
    chunks = [text[i:i + MAX_TELEGRAM_TEXT] for i in range(0, len(text), MAX_TELEGRAM_TEXT)] or [""]
    for chunk in chunks:
        payload = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        telegram_api(token, "sendMessage", payload)


def is_allowed(user: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    user_id = str(user.get("id", "")).strip()
    username = (user.get("username") or "").strip().lower().lstrip("@")
    if cfg["allowed_user_ids"] and user_id in cfg["allowed_user_ids"]:
        return True
    if cfg["allowed_usernames"] and username in cfg["allowed_usernames"]:
        return True
    return False


def run_cmd(cfg: Dict[str, Any], cmd: List[str], timeout: int) -> str:
    safe_cmd = " ".join(shlex.quote(c) for c in cmd)
    log(cfg, "info", f"run_cmd: {safe_cmd}")
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
        check=False,
    )
    out = p.stdout.strip()
    log(cfg, "info", f"run_cmd exit={p.returncode} output_len={len(out)}")
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(cmd)}\n\n{out}")
    return out


def build_codex_exec_cmd(cfg: Dict[str, Any], cwd: str, args: List[str]) -> List[str]:
    cmd = [cfg["codex_bin"], "exec"]
    if cfg.get("skip_git_repo_check"):
        cmd.append("--skip-git-repo-check")
    normalized_cwd = str(Path(cwd).expanduser()) if cwd else ""
    if normalized_cwd:
        cmd.extend(["-C", normalized_cwd])
    cmd.extend(args)
    return cmd


def list_recent_sessions(limit: int = 20) -> List[Dict[str, Any]]:
    latest_by_session: Dict[str, Dict[str, Any]] = {}

    if HISTORY_PATH.exists():
        with HISTORY_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = row.get("session_id")
                ts = int(row.get("ts", 0))
                text = (row.get("text") or "").strip()
                if not sid:
                    continue
                prev = latest_by_session.get(sid)
                if prev is None or ts > prev["ts"]:
                    latest_by_session[sid] = {"session_id": sid, "ts": ts, "text": text}

    for s in list_sessions_from_files(limit=500):
        sid = s["session_id"]
        prev = latest_by_session.get(sid)
        if prev is None or int(s["ts"]) > int(prev["ts"]):
            latest_by_session[sid] = s

    sessions = sorted(latest_by_session.values(), key=lambda x: x["ts"], reverse=True)
    return sessions[:limit]


def list_sessions_from_files(limit: int = 20) -> List[Dict[str, Any]]:
    if not SESSIONS_DIR.exists():
        return []
    latest_by_session: Dict[str, Dict[str, Any]] = {}
    for path in SESSIONS_DIR.rglob("*.jsonl"):
        try:
            with path.open("r", encoding="utf-8") as f:
                first_line = f.readline().strip()
            if not first_line:
                continue
            row = json.loads(first_line)
            if row.get("type") != "session_meta":
                continue
            payload = row.get("payload") or {}
            sid = payload.get("id")
            if not sid:
                continue
            ts = int(path.stat().st_mtime)
            prev = latest_by_session.get(sid)
            if prev is None or ts > prev["ts"]:
                latest_by_session[sid] = {
                    "session_id": sid,
                    "ts": ts,
                    "text": "(session file)",
                }
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            continue
    sessions = sorted(latest_by_session.values(), key=lambda x: x["ts"], reverse=True)
    return sessions[:limit]


def format_int_thousands(value: int) -> str:
    return f"{value:,}".replace(",", ".")


def get_session_total_tokens(session_id: str) -> Optional[int]:
    if not session_id or not SESSIONS_DIR.exists():
        return None

    candidate_paths = list(SESSIONS_DIR.rglob(f"*{session_id}.jsonl"))
    if not candidate_paths:
        # Fallback: some Codex versions may not encode the session id in the filename.
        for path in SESSIONS_DIR.rglob("*.jsonl"):
            try:
                with path.open("r", encoding="utf-8") as f:
                    first_line = f.readline().strip()
            except OSError:
                continue
            if not first_line:
                continue
            try:
                row = json.loads(first_line)
            except json.JSONDecodeError:
                continue
            if row.get("type") != "session_meta":
                continue
            payload = row.get("payload") or {}
            if payload.get("id") == session_id:
                candidate_paths.append(path)

    latest_tokens = None
    latest_ts = ""
    for path in candidate_paths:
        try:
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    payload = row.get("payload") or {}
                    if payload.get("type") != "token_count":
                        continue
                    info = payload.get("info") or {}
                    total_usage = info.get("total_token_usage") or {}
                    total_tokens = total_usage.get("total_tokens")
                    if not isinstance(total_tokens, int):
                        continue
                    ts = str(row.get("timestamp") or "")
                    if latest_tokens is None or ts >= latest_ts:
                        latest_tokens = total_tokens
                        latest_ts = ts
        except OSError:
            continue
    return latest_tokens


def get_session_cwd(session_id: str) -> Optional[str]:
    if not session_id or not SESSIONS_DIR.exists():
        return None
    for path in SESSIONS_DIR.rglob(f"*{session_id}.jsonl"):
        try:
            with path.open("r", encoding="utf-8") as f:
                first_line = f.readline().strip()
        except OSError:
            continue
        if not first_line:
            continue
        try:
            row = json.loads(first_line)
        except json.JSONDecodeError:
            continue
        payload = row.get("payload") or {}
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            return cwd.strip()
    return None


def codex_resume(cfg: Dict[str, Any], cwd: str, session_id: str, prompt: str) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, ["resume", session_id, prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def codex_resume_with_image(cfg: Dict[str, Any], cwd: str, session_id: str, prompt: str, image_path: Path) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, ["resume", "-i", str(image_path), session_id, prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def format_help() -> str:
    return (
        "Codex Telegram Bridge commands:\n"
        "/help - show this help\n"
        "/sessions - list recent sessions and indexes\n"
        "/resume - choose session mode (latest/new/index/id)\n"
        "/resume latest - use latest session (default)\n"
        "/resume new - next message starts a new session (one-shot)\n"
        "/resume <index|session_id> - persistently resume that session\n"
        "/attach <index|session_id> - alias for /resume <index|session_id>\n"
        "/current - show current session mode and cwd\n"
        "/new [path] - next message starts a new session (one-shot)\n"
        "/ask <prompt> - send prompt using current mode\n"
        "Plain text message (without command) works like /ask"
    )


def validate_cwd(cwd: str) -> Optional[str]:
    path = Path(cwd).expanduser()
    if not path.exists():
        return f"cwd does not exist: {path}"
    if not path.is_dir():
        return f"cwd is not a directory: {path}"
    if not os.access(path, os.R_OK | os.X_OK):
        return f"cwd is not accessible (need read+execute): {path}"
    return None


def set_resume_latest(chat_state: Dict[str, Any]) -> None:
    chat_state["new_next"] = False
    chat_state.pop("resume_id", None)
    chat_state.pop("session_id", None)


def set_resume_id(chat_state: Dict[str, Any], session_id: str) -> None:
    chat_state["new_next"] = False
    chat_state["resume_id"] = session_id
    chat_state["session_id"] = session_id


def set_new_next(chat_state: Dict[str, Any]) -> None:
    chat_state["new_next"] = True
    chat_state.pop("resume_id", None)


def get_effective_resume_id(chat_state: Dict[str, Any]) -> Optional[str]:
    sid = chat_state.get("resume_id")
    if isinstance(sid, str) and SESSION_ID_RE.fullmatch(sid.strip()):
        return sid.strip()
    return None


def codex_exec(cfg: Dict[str, Any], cwd: str, prompt: str) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, [prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def codex_exec_with_image(cfg: Dict[str, Any], cwd: str, prompt: str, image_path: Path) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, ["-i", str(image_path), prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def codex_resume_last(cfg: Dict[str, Any], cwd: str, prompt: str) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, ["resume", "--last", prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def codex_resume_last_with_image(cfg: Dict[str, Any], cwd: str, prompt: str, image_path: Path) -> str:
    cmd = build_codex_exec_cmd(cfg, cwd, ["resume", "-i", str(image_path), "--last", prompt])
    return run_cmd(cfg, cmd, timeout=cfg["codex_timeout_seconds"])


def handle_message(cfg: Dict[str, Any], state: Dict[str, Any], msg: Dict[str, Any]) -> None:
    chat = msg.get("chat", {})
    from_user = msg.get("from", {})
    text = (msg.get("text") or "").strip()
    caption = (msg.get("caption") or "").strip()
    prompt_text = text or caption
    chat_id = chat.get("id")
    user_id = from_user.get("id")
    username = from_user.get("username") or ""

    if chat_id is None:
        return

    preview = prompt_text.replace("\n", " ").strip()
    if len(preview) > 140:
        preview = preview[:137] + "..."
    log(
        cfg,
        "info",
        f"Incoming message chat_id={chat_id} user_id={user_id} username={username or '-'} "
        f"text_len={len(prompt_text)} has_photo={bool(msg.get('photo'))} preview={preview!r}",
    )

    if not is_allowed(from_user, cfg):
        log(cfg, "warn", f"Unauthorized user chat_id={chat_id} user_id={user_id} username={username or '-'}")
        send_message(cfg["bot_token"], chat_id, "Unauthorized user.")
        return

    chats = state.setdefault("chats", {})
    chat_key = str(chat_id)
    chat_state = chats.setdefault(chat_key, {})
    # Backward compatibility: old "session_id" becomes persistent "resume_id".
    if "session_id" in chat_state and "resume_id" not in chat_state:
        sid = str(chat_state.get("session_id") or "").strip()
        if SESSION_ID_RE.fullmatch(sid):
            chat_state["resume_id"] = sid
        chat_state.pop("session_id", None)

    try:
        if prompt_text.startswith("/help") or prompt_text.startswith("/start"):
            log(cfg, "debug", f"Command /help or /start chat_id={chat_id}")
            send_message(cfg["bot_token"], chat_id, format_help())
            return

        if prompt_text.startswith("/attach "):
            log(cfg, "debug", f"Command /attach chat_id={chat_id} raw={prompt_text!r}")
            target = prompt_text.split(maxsplit=1)[1].strip()
            sid = target
            if target.isdigit():
                sessions = list_recent_sessions(limit=20)
                idx = int(target)
                if idx < 1 or idx > len(sessions):
                    send_message(cfg["bot_token"], chat_id, f"Invalid session index: {idx}")
                    return
                sid = sessions[idx - 1]["session_id"]
            elif not SESSION_ID_RE.fullmatch(target):
                send_message(cfg["bot_token"], chat_id, "Invalid session_id format. Use /attach <index|session_id>")
                return
            set_resume_id(chat_state, sid)
            save_json(STATE_PATH, state)
            send_message(cfg["bot_token"], chat_id, f"Resume target set:\n{sid}")
            return

        if prompt_text.startswith("/sessions"):
            log(cfg, "debug", f"Command /sessions chat_id={chat_id}")
            sessions = list_recent_sessions(limit=20)
            if not sessions:
                send_message(cfg["bot_token"], chat_id, "No sessions found in ~/.codex/sessions or ~/.codex/history.jsonl")
                return
            lines = ["Recent sessions:"]
            current_sid = get_effective_resume_id(chat_state)
            for i, s in enumerate(sessions, start=1):
                when = datetime.fromtimestamp(s["ts"]).strftime("%Y-%m-%d %H:%M")
                preview = s["text"].replace("\n", " ").strip()
                if len(preview) > 70:
                    preview = preview[:67] + "..."
                suffix = " (attached)" if s["session_id"] == current_sid else ""
                safe_sid = html.escape(s["session_id"])
                safe_when = html.escape(when)
                safe_cwd = html.escape(get_session_cwd(s["session_id"]) or "(cwd unknown)")
                safe_preview = html.escape(preview)
                total_tokens = get_session_total_tokens(s["session_id"])
                tokens_text = (
                    format_int_thousands(total_tokens)
                    if total_tokens is not None
                    else "(unknown)"
                )
                lines.append(f"{i}. <code>{safe_sid}</code>{suffix}")
                lines.append(safe_when)
                lines.append(f"cwd: <code>{safe_cwd}</code>")
                lines.append(f"tokens used: <code>{tokens_text}</code>")
                lines.append(safe_preview)
                lines.append("")
            lines.append("Use: <code>/resume &lt;index&gt;</code> or <code>/resume &lt;session_id&gt;</code>")
            send_message(cfg["bot_token"], chat_id, "\n".join(lines), parse_mode="HTML")
            return

        if prompt_text.startswith("/resume"):
            log(cfg, "debug", f"Command /resume chat_id={chat_id} raw={prompt_text!r}")
            parts = prompt_text.split(maxsplit=1)
            if len(parts) == 1:
                send_message(
                    cfg["bot_token"],
                    chat_id,
                    "Resume options:\n"
                    "/resume latest - continue latest session\n"
                    "/resume new - next message starts a new session\n"
                    "/resume <index> - pick from /sessions\n"
                    "/resume <session_id> - set exact session id",
                )
                return
            target = parts[1].strip()
            low = target.lower()
            if low == "latest":
                set_resume_latest(chat_state)
                save_json(STATE_PATH, state)
                send_message(cfg["bot_token"], chat_id, "Resume mode set to latest session.")
                return
            if low == "new":
                set_new_next(chat_state)
                save_json(STATE_PATH, state)
                send_message(cfg["bot_token"], chat_id, "Next message will start a new session.")
                return
            sid = target
            if target.isdigit():
                sessions = list_recent_sessions(limit=20)
                idx = int(target)
                if idx < 1 or idx > len(sessions):
                    send_message(cfg["bot_token"], chat_id, f"Invalid session index: {idx}")
                    return
                sid = sessions[idx - 1]["session_id"]
            elif not SESSION_ID_RE.fullmatch(target):
                send_message(cfg["bot_token"], chat_id, "Invalid value. Use: latest | new | <index> | <session_id>")
                return
            set_resume_id(chat_state, sid)
            save_json(STATE_PATH, state)
            send_message(cfg["bot_token"], chat_id, f"Resume target set:\n{sid}")
            return

        if prompt_text.startswith("/current"):
            log(cfg, "debug", f"Command /current chat_id={chat_id}")
            cwd = chat_state.get("cwd") or cfg["default_cwd"]
            if chat_state.get("new_next"):
                mode = "new (next message only)"
            else:
                sid = get_effective_resume_id(chat_state)
                mode = f"session_id {sid}" if sid else "latest (--last)"
            send_message(cfg["bot_token"], chat_id, f"Current mode:\n{mode}\n\ncwd:\n{cwd}")
            return

        if prompt_text.startswith("/new"):
            log(cfg, "info", f"Command /new chat_id={chat_id} raw_args={prompt_text[len('/new'):].strip()!r}")
            raw_args = prompt_text[len("/new"):].strip()
            cwd = chat_state.get("cwd") or cfg["default_cwd"]
            if raw_args.startswith("/") or raw_args.startswith("~"):
                cwd = str(Path(raw_args).expanduser())
            elif raw_args:
                send_message(
                    cfg["bot_token"],
                    chat_id,
                    "Note: /new now only marks next message as a new session. To set cwd use /new <path> (supports ~).",
                )
            cwd_error = validate_cwd(cwd)
            if cwd_error:
                send_message(
                    cfg["bot_token"],
                    chat_id,
                    "Invalid cwd.\n"
                    f"{cwd_error}\n\n"
                    "Usage: /new [path] (supports /abs/path, ~, ~/subdir)",
                )
                return
            chat_state["cwd"] = cwd
            set_new_next(chat_state)
            save_json(STATE_PATH, state)
            send_message(
                cfg["bot_token"],
                chat_id,
                f"Next message will start a new session.\n\ncwd:\n{cwd}",
            )
            return

        if prompt_text.startswith("/ask "):
            prompt = prompt_text[len("/ask "):].strip()
            log(cfg, "debug", f"Command /ask chat_id={chat_id} prompt_len={len(prompt)}")
        else:
            prompt = prompt_text
            log(cfg, "debug", f"Plain text message treated as /ask chat_id={chat_id} prompt_len={len(prompt)}")

        photo_items = msg.get("photo") or []
        if not prompt and not photo_items:
            # No text/caption and no image payload.
            return

        cwd = chat_state.get("cwd") or cfg["default_cwd"]
        cwd_error = validate_cwd(cwd)
        if cwd_error:
            log(cfg, "warn", f"Invalid attached cwd chat_id={chat_id} cwd={cwd} reason={cwd_error}")
            send_message(
                cfg["bot_token"],
                chat_id,
                "Configured cwd is invalid.\n"
                f"{cwd_error}\n\n"
                "Use /new <path> (supports /abs/path, ~, ~/subdir) or /current to inspect current mode.",
            )
            return

        use_new_next = bool(chat_state.get("new_next"))
        resume_sid = get_effective_resume_id(chat_state)
        mode = "new" if use_new_next else (f"resume:{resume_sid}" if resume_sid else "resume:--last")
        log(cfg, "info", f"Using mode chat_id={chat_id} mode={mode} cwd={cwd}")

        if photo_items:
            best_photo = photo_items[-1]
            file_id = best_photo.get("file_id")
            if not file_id:
                send_message(cfg["bot_token"], chat_id, "Error: photo without file_id")
                return

            TMP_DIR.mkdir(parents=True, exist_ok=True)
            local_path = TMP_DIR / f"{chat_key}_{int(time.time())}.jpg"
            file_url = telegram_get_file_url(cfg["bot_token"], file_id)
            r = requests.get(file_url, timeout=60)
            r.raise_for_status()
            local_path.write_bytes(r.content)
            try:
                if use_new_next:
                    log(cfg, "info", f"Executing codex exec (new) with image chat_id={chat_id} image={local_path}")
                    _ = codex_exec_with_image(cfg, cwd, prompt or "Analyze this image.", local_path)
                elif resume_sid:
                    log(cfg, "info", f"Executing codex resume with image chat_id={chat_id} session_id={resume_sid} image={local_path}")
                    _ = codex_resume_with_image(cfg, cwd, resume_sid, prompt or "Analyze this image.", local_path)
                else:
                    log(cfg, "info", f"Executing codex resume --last with image chat_id={chat_id} image={local_path}")
                    _ = codex_resume_last_with_image(cfg, cwd, prompt or "Analyze this image.", local_path)
            finally:
                try:
                    local_path.unlink(missing_ok=True)
                except Exception:
                    pass
        else:
            if use_new_next:
                log(cfg, "info", f"Executing codex exec (new) chat_id={chat_id} prompt_len={len(prompt)}")
                _ = codex_exec(cfg, cwd, prompt)
            elif resume_sid:
                log(cfg, "info", f"Executing codex resume chat_id={chat_id} session_id={resume_sid} prompt_len={len(prompt)}")
                _ = codex_resume(cfg, cwd, resume_sid, prompt)
            else:
                log(cfg, "info", f"Executing codex resume --last chat_id={chat_id} prompt_len={len(prompt)}")
                _ = codex_resume_last(cfg, cwd, prompt)

        if use_new_next:
            chat_state["new_next"] = False
            save_json(STATE_PATH, state)

    except Exception as ex:
        log(cfg, "error", f"handle_message exception chat_id={chat_id}: {ex}")
        send_message(cfg["bot_token"], chat_id, f"Error: {ex}")


def poll_loop() -> None:
    cfg = load_config()
    state = load_json(STATE_PATH, {"offset": 0, "chats": {}})
    offset = int(state.get("offset", 0))

    while True:
        try:
            updates = telegram_api(
                cfg["bot_token"],
                "getUpdates",
                {
                    "timeout": cfg["poll_timeout_seconds"],
                    "offset": offset,
                    "allowed_updates": ["message"],
                },
            ).get("result", [])

            for upd in updates:
                offset = max(offset, int(upd["update_id"]) + 1)
                state["offset"] = offset
                msg = upd.get("message")
                if msg:
                    handle_message(cfg, state, msg)
                save_json(STATE_PATH, state)

        except KeyboardInterrupt:
            break
        except Exception as ex:
            log(cfg, "error", f"poll_loop exception: {ex}")
            time.sleep(cfg["poll_sleep_seconds"])


if __name__ == "__main__":
    poll_loop()
