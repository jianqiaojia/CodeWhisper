"""Claude Code Stop & Notification hook runner for CodeWhisper V2.

CLI entrypoints:
  - `codewhisper-hook stop`
  - `codewhisper-hook notify`

CRITICAL reliability invariants:
  1. Always exit with code 0 and produce ZERO stdout output so normal Claude Code
     sessions are never blocked, slowed, or corrupted.
  2. Fast-path exit (<5ms) when `~/.codewhisper/hub.json` or `~/.codewhisper/hub.token`
     does not exist (Voice Hub not running).
  3. Stop hook checks `stop_hook_active` immediately and exits 0 if truthy.
  4. Never assume `last_assistant_message` exists in the Stop hook payload — fall back
     to tail-reading the last 64 KB of `transcript_path` JSONL backwards.
  5. Ultra-short HTTP timeouts (`connect=0.08s`, `read=0.25s`) and swallow all network
     or parse errors silently.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from codewhisper.config import get_hub_info_path, get_hub_token_path, read_hub_info, read_hub_token
from codewhisper.models import NotificationHookRequest, StopHookRequest

VOICE_TOOL_PREFIX = "mcp__codewhisper__voice_"
DEFAULT_TAIL_BYTES = 65536
HOOK_CONNECT_TIMEOUT_SEC = 0.08
HOOK_READ_TIMEOUT_SEC = 0.25


def _extract_blocks_from_entry(obj: dict[str, Any]) -> tuple[list[str], bool]:
    """Extract text blocks and whether any voice MCP tool was invoked in a JSONL entry."""
    message = obj.get("message")
    if not isinstance(message, dict):
        return [], False

    content = message.get("content")
    texts: list[str] = []
    used_voice_tool = False

    if isinstance(content, str):
        if content.strip():
            texts.append(content.strip())
        return texts, False

    if not isinstance(content, list):
        return [], False

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = block.get("text")
            if isinstance(txt, str) and txt.strip():
                texts.append(txt.strip())
        elif btype == "tool_use":
            name = block.get("name")
            if isinstance(name, str) and name.startswith(VOICE_TOOL_PREFIX):
                used_voice_tool = True

    return texts, used_voice_tool


def _is_assistant_entry(obj: dict[str, Any]) -> bool:
    if obj.get("type") == "assistant":
        return True
    msg = obj.get("message")
    if isinstance(msg, dict) and msg.get("role") == "assistant":
        return True
    return False


def _is_user_turn_boundary(obj: dict[str, Any]) -> bool:
    """Return True if this JSONL entry starts a genuine human user message (not a tool_result)."""
    entry_type = obj.get("type")
    if entry_type not in ("user", "human"):
        msg = obj.get("message")
        if not (isinstance(msg, dict) and msg.get("role") == "user"):
            return False

    msg = obj.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list) and content:
            # Tool result messages are part of the same assistant turn cycle, not a new user prompt
            if all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                return False
    return True


def extract_latest_assistant_turn(
    transcript_path: str | Path,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
) -> tuple[str, bool]:
    """Tail-read a Claude Code JSONL transcript and extract the latest assistant turn.

    Reads at most `tail_bytes` from EOF via `seek` so multi-megabyte transcripts stay <5ms.
    Walks JSONL records backwards across the latest assistant turn (stopping at the previous
    human user prompt boundary) to:
      - Collect the latest assistant text blocks joined by newlines.
      - Detect whether any assistant entry in this turn invoked `mcp__codewhisper__voice_*`.

    Returns:
        `(assistant_text, already_used_voice_tool)`
    """
    if not transcript_path:
        return "", False

    path = Path(transcript_path)
    if not path.is_file():
        return "", False

    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return "", False

        read_offset = max(0, file_size - max(1024, int(tail_bytes)))
        with path.open("rb") as fh:
            if read_offset > 0:
                fh.seek(read_offset)
            raw = fh.read()
    except OSError:
        return "", False

    lines = raw.splitlines()
    # If we sought into the middle of the file, the very first slice is likely a partial line
    if read_offset > 0 and lines:
        lines = lines[1:]

    latest_text_parts: list[str] = []
    used_voice_tool = False
    found_assistant = False

    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        if _is_user_turn_boundary(obj):
            if found_assistant:
                break
            continue

        if not _is_assistant_entry(obj):
            continue

        found_assistant = True
        texts, has_voice = _extract_blocks_from_entry(obj)
        if has_voice:
            used_voice_tool = True
        # Keep text from the most recent assistant entry that actually contains text
        if texts and not latest_text_parts:
            latest_text_parts = texts

    return "\n".join(latest_text_parts).strip(), used_voice_tool


def _read_stdin_json() -> dict[str, Any]:
    """Read and parse JSON from stdin without raising on empty or malformed input."""
    try:
        if sys.stdin is None or sys.stdin.closed:
            return {}
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_running_hub() -> tuple[str, str] | None:
    """Fast-path check (<5ms) for `~/.codewhisper/hub.json` and `~/.codewhisper/hub.token`."""
    info_path = get_hub_info_path()
    token_path = get_hub_token_path()
    if not info_path.is_file() or not token_path.is_file():
        return None

    info = read_hub_info()
    token = read_hub_token()
    if not info or not token:
        return None

    port = info.get("port")
    if not isinstance(port, int) or port <= 0:
        return None

    return f"http://127.0.0.1:{port}", token


def _post_hub_hook(base_url: str, token: str, path: str, payload: dict[str, Any]) -> None:
    """Fire-and-forget short-timeout POST to local Voice Hub; silently swallows all errors."""
    timeout = httpx.Timeout(
        connect=HOOK_CONNECT_TIMEOUT_SEC,
        read=HOOK_READ_TIMEOUT_SEC,
        write=HOOK_READ_TIMEOUT_SEC,
        pool=HOOK_CONNECT_TIMEOUT_SEC,
    )
    try:
        with httpx.Client(timeout=timeout) as client:
            client.post(
                f"{base_url}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception:
        # Never block or emit errors back to Claude Code
        return


def handle_stop(payload: dict[str, Any]) -> int:
    """Process a Claude Code `Stop` hook payload. Always returns 0."""
    if payload.get("stop_hook_active"):
        return 0

    hub = _load_running_hub()
    if hub is None:
        return 0
    base_url, token = hub

    transcript_path = str(payload.get("transcript_path") or "")
    last_msg = payload.get("last_assistant_message")
    text = last_msg.strip() if isinstance(last_msg, str) else ""

    already_used_voice = False
    if transcript_path:
        extracted_text, already_used_voice = extract_latest_assistant_turn(transcript_path)
        if not text:
            text = extracted_text

    if not text and not already_used_voice:
        return 0

    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or os.getcwd())

    req = StopHookRequest(
        session_id=session_id,
        cwd=cwd,
        text=text,
        already_used_voice_tool=already_used_voice,
        transcript_path=transcript_path,
    )
    _post_hub_hook(base_url, token, "/hooks/stop", req.model_dump(mode="json"))
    return 0


def handle_notify(payload: dict[str, Any]) -> int:
    """Process a Claude Code `Notification` hook payload. Always returns 0."""
    hub = _load_running_hub()
    if hub is None:
        return 0
    base_url, token = hub

    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or os.getcwd())
    title = str(payload.get("title") or "")
    message = str(payload.get("message") or "")
    notification_type = str(payload.get("notification_type") or "")

    if not title and not message:
        return 0

    req = NotificationHookRequest(
        session_id=session_id,
        cwd=cwd,
        title=title,
        message=message,
        notification_type=notification_type,
    )
    _post_hub_hook(base_url, token, "/hooks/notification", req.model_dump(mode="json"))
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `codewhisper-hook <stop|notify>`. Always exits 0 with empty stdout."""
    try:
        args = argv if argv is not None else sys.argv[1:]
        mode = args[0].strip().lower() if args else ""
        if mode not in ("stop", "notify"):
            return 0
        payload = _read_stdin_json()
        if mode == "stop":
            return handle_stop(payload)
        return handle_notify(payload)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
