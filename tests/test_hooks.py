"""Tests for CodeWhisper V2 Claude Code Stop and Notification hooks."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from codewhisper.hooks.runner import extract_latest_assistant_turn, handle_notify, handle_stop, main


def _write_jsonl(path: Path, records: list[dict[str, Any] | str]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            if isinstance(rec, str):
                fh.write(rec + "\n")
            else:
                fh.write(json.dumps(rec) + "\n")


class _MockHubServer:
    """Minimal localhost HTTP server capturing authenticated hook POSTs."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        captured = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                captured.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": body,
                    }
                )
                resp = json.dumps({"queued": True, "reason": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockHubServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def test_extract_latest_assistant_turn_text_only(tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "message": {"role": "user", "content": "Hi"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Older reply."}],
                },
            },
            {"type": "user", "message": {"role": "user", "content": "Run tests"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "All 12 unit tests passed."},
                        {"type": "text", "text": "Ready for review."},
                    ],
                },
            },
        ],
    )

    text, used_voice = extract_latest_assistant_turn(transcript)
    assert text == "All 12 unit tests passed.\nReady for review."
    assert used_voice is False


def test_extract_latest_assistant_turn_detects_voice_tool_in_same_turn(tmp_path: Path) -> None:
    transcript = tmp_path / "voice_turn.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "message": {"role": "user", "content": "/voice"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "mcp__codewhisper__voice_converse",
                            "input": {"say": "Hello!"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "{}"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Voice session summary in chat."}],
                },
            },
        ],
    )

    text, used_voice = extract_latest_assistant_turn(transcript)
    assert text == "Voice session summary in chat."
    assert used_voice is True


def test_extract_latest_assistant_turn_tail_seek_large_file(tmp_path: Path) -> None:
    transcript = tmp_path / "large.jsonl"
    records: list[dict[str, Any] | str] = []
    # Write > 90 KB of earlier records (including an older voice tool call that MUST NOT leak!)
    filler = "x" * 2000
    for idx in range(50):
        records.append({"type": "user", "message": {"role": "user", "content": f"Prompt {idx}"}})
        records.append(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "mcp__codewhisper__voice_speak", "input": {"text": "old"}},
                        {"type": "text", "text": f"Reply {idx} {filler}"},
                    ],
                },
            }
        )
    # Add malformed JSON lines and a final non-voice turn at EOF
    records.append("{not valid json at all")
    records.append({"type": "user", "message": {"role": "user", "content": "Final prompt"}})
    records.append("truncated-line-junk")
    records.append(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Final assistant response after 90KB."}],
            },
        }
    )
    _write_jsonl(transcript, records)
    assert transcript.stat().st_size > 90_000

    text, used_voice = extract_latest_assistant_turn(transcript, tail_bytes=65536)
    assert text == "Final assistant response after 90KB."
    assert used_voice is False


def test_extract_latest_assistant_turn_malformed_and_missing(tmp_path: Path) -> None:
    assert extract_latest_assistant_turn(tmp_path / "nonexistent.jsonl") == ("", False)

    bad = tmp_path / "bad.jsonl"
    bad.write_text("{broken\nnot-json\n[]\n", encoding="utf-8")
    assert extract_latest_assistant_turn(bad) == ("", False)


def test_stop_hook_active_is_noop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    with _MockHubServer() as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text("tok-123", encoding="utf-8")

        rc = handle_stop(
            {
                "stop_hook_active": True,
                "session_id": "s1",
                "cwd": str(tmp_path),
                "last_assistant_message": "Should not fire",
            }
        )
        assert rc == 0
        assert hub.requests == []


def test_missing_hub_fast_exit_zero_and_empty_stdout(tmp_path: Path) -> None:
    env_override = dict(**__import__("os").environ, CODEWHISPER_DATA_DIR=str(tmp_path))
    payload = json.dumps({"session_id": "abc", "cwd": str(tmp_path), "last_assistant_message": "hello"})

    proc = subprocess.run(
        [sys.executable, "-m", "codewhisper.hooks.runner", "stop"],
        input=payload,
        text=True,
        capture_output=True,
        env=env_override,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_stop_and_notify_hooks_post_to_mock_hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    transcript = tmp_path / "t.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "user", "message": {"role": "user", "content": "Explain bug"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "mcp__codewhisper__voice_converse", "input": {}},
                        {"type": "text", "text": "Fixed the race condition."},
                    ],
                },
            },
        ],
    )

    with _MockHubServer() as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text("secret-token-xyz", encoding="utf-8")

        rc_stop = handle_stop(
            {
                "session_id": "claude-sess-1",
                "cwd": str(tmp_path),
                "transcript_path": str(transcript),
                "stop_hook_active": False,
            }
        )
        rc_notify = handle_notify(
            {
                "session_id": "claude-sess-1",
                "cwd": str(tmp_path),
                "title": "Permission Needed",
                "message": "Claude wants to run pytest",
                "notification_type": "permission_prompt",
            }
        )

    assert rc_stop == 0
    assert rc_notify == 0
    assert len(hub.requests) == 2

    stop_req = hub.requests[0]
    assert stop_req["path"] == "/hooks/stop"
    assert stop_req["auth"] == "Bearer secret-token-xyz"
    assert stop_req["body"]["session_id"] == "claude-sess-1"
    assert stop_req["body"]["text"] == "Fixed the race condition."
    assert stop_req["body"]["already_used_voice_tool"] is True

    notify_req = hub.requests[1]
    assert notify_req["path"] == "/hooks/notification"
    assert notify_req["auth"] == "Bearer secret-token-xyz"
    assert notify_req["body"]["title"] == "Permission Needed"
    assert notify_req["body"]["message"] == "Claude wants to run pytest"
    assert notify_req["body"]["notification_type"] == "permission_prompt"


def test_hook_main_swallows_malformed_stdin_and_unknown_args(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("{not-json"))
    assert main(["stop"]) == 0
    assert main(["unknown"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
