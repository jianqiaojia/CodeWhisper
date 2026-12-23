"""Tests for CodeWhisper V2 FastMCP stdio bridge and tool endpoints."""

from __future__ import annotations

import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from codewhisper.config import CodeWhisperConfig
from codewhisper.mcp_bridge import server as bridge_mod
from codewhisper.mcp_bridge.server import BridgeClient
from codewhisper.speech.audio_io import generate_chime_wav


class _LocalTestHub:
    """In-process localhost HTTP Hub matching the V2 Hub API contract with strict Bearer auth."""

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.sessions: dict[str, dict[str, Any]] = {}
        self.active_session_id: str | None = None
        self.auth_headers_seen: list[str] = []
        self.register_payloads: list[dict[str, Any]] = []
        self.ended_session_ids: list[str] = []
        self.converse_payloads: list[dict[str, Any]] = []
        self.speak_payloads: list[dict[str, Any]] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                parent.auth_headers_seen.append(auth)
                if auth != f"Bearer {parent.expected_token}":
                    self._send_json(401, {"detail": "Unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/health":
                    self._send_json(200, {"status": "ok", "version": "2.0.0"})
                    return
                if not self._check_auth():
                    return
                if self.path == "/status":
                    self._send_json(
                        200,
                        {
                            "version": "2.0.0",
                            "pid": os.getpid(),
                            "port": parent.port,
                            "muted": False,
                            "follow_focus": True,
                            "paused_non_vscode": False,
                            "active_session_id": parent.active_session_id,
                            "pinned_session_id": None,
                            "foreground_title": "CodeWhisper - Visual Studio Code",
                            "foreground_workspace": "CodeWhisper",
                            "azure_ready": True,
                            "azure_region": "eastus2",
                            "sessions": list(parent.sessions.values()),
                            "queue_depth": 0,
                        },
                    )
                    return
                self._send_json(404, {"detail": "Not Found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else {}

                if self.path == "/sessions/register":
                    parent.register_payloads.append(body)
                    sid = body["session_id"]
                    label = body.get("label_hint") or Path(body["cwd"]).name or sid
                    prev = parent.sessions.get(sid)
                    req_enrolled = bool(body.get("enrolled_voice", True))
                    enrolled = (prev["enrolled_voice"] if prev else False) or req_enrolled
                    info = {
                        "session_id": sid,
                        "cwd": body["cwd"],
                        "workspace_name": label,
                        "label": label,
                        "voice_name": "en-US-AndrewMultilingualNeural",
                        "state": "idle",
                        "claude_session_id": body.get("claude_session_id"),
                        "enrolled_voice": enrolled,
                        "provider": "azure_personal_f0",
                        "compliance_reason": "test",
                        "interrupted_say": None,
                        "last_seen_ts": 1.0,
                        "last_converse_ts": 0.0,
                        "pending_notice": None,
                    }
                    parent.sessions[sid] = info
                    if enrolled:
                        parent.active_session_id = sid
                    self._send_json(200, info)
                    return

                if self.path.startswith("/sessions/") and self.path.endswith("/end"):
                    sid = self.path.split("/")[2]
                    parent.ended_session_ids.append(sid)
                    parent.sessions.pop(sid, None)
                    if parent.active_session_id == sid:
                        parent.active_session_id = None
                    self._send_json(200, {"ok": True})
                    return

                if self.path == "/converse":
                    parent.converse_payloads.append(body)
                    has_test_wav = bool(body.get("test_audio_wav_b64"))
                    self._send_json(
                        200,
                        {
                            "status": "ok" if body.get("expect_reply", True) else "spoken_only",
                            "transcript": "hello from test wav" if has_test_wav else "live speech",
                            "detected_language": "en-US",
                            "active_session_id": body["session_id"],
                            "active_label": Path(body["cwd"]).name,
                            "provider_used": "azure_personal_f0",
                            "compliance_note": "Allowed test workspace",
                            "pronunciation": (
                                {
                                    "accuracy": 92.5,
                                    "fluency": 90.0,
                                    "completeness": 100.0,
                                    "prosody": 88.0,
                                    "pronunciation": 91.5,
                                    "flagged_words": [],
                                }
                                if body.get("coach_mode")
                                else None
                            ),
                            "spoken_text": body.get("say", ""),
                            "hint": "",
                            "should_retry": False,
                            "meta": {},
                        },
                    )
                    return

                if self.path == "/speak":
                    parent.speak_payloads.append(body)
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "provider": "azure_personal_f0",
                            "compliance_note": "Allowed test workspace",
                        },
                    )
                    return

                if self.path == "/control/focus":
                    target = str(body.get("target", ""))
                    matched_id = None
                    matched_label = ""
                    for sid, info in parent.sessions.items():
                        if target in (sid, info["label"]):
                            matched_id = sid
                            matched_label = info["label"]
                            break
                    parent.active_session_id = matched_id
                    self._send_json(
                        200,
                        {
                            "active_session_id": matched_id,
                            "active_label": matched_label,
                        },
                    )
                    return

                self._send_json(404, {"detail": "Not Found"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LocalTestHub:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_mcp_bridge_tools_end_to_end_and_zero_stdout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    token = "test-bearer-token-999"

    with _LocalTestHub(expected_token=token) as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port, "pid": os.getpid()}), encoding="utf-8")
        (tmp_path / "hub.token").write_text(token, encoding="utf-8")

        cfg = CodeWhisperConfig()
        cfg.hub.port = hub.port
        workspace = tmp_path / "MyProject"
        workspace.mkdir()

        client = BridgeClient(session_id="bridge001", cwd=str(workspace), pid=12345, cfg=cfg)
        bridge_mod.set_bridge(client)

        # 1. voice_speak registers session and forwards auth header
        speak_res = await bridge_mod.voice_speak(
            text="Build succeeded.",
            grammar_tip="Try saying 'the build passed cleanly'.",
            priority="high",
        )
        assert speak_res["status"] == "ok"
        assert speak_res["provider"] == "azure_personal_f0"
        assert len(hub.speak_payloads) == 1
        assert hub.speak_payloads[0]["priority"] == "high"

        # 2. voice_status returns Hub status + registered session
        status_res = await bridge_mod.voice_status()
        assert status_res["version"] == "2.0.0"
        assert status_res["active_session_id"] == "bridge001"
        assert len(status_res["sessions"]) == 1

        # 3. voice_converse with deterministic test_audio_wav_b64 + coach_mode
        wav_b64 = base64.b64encode(generate_chime_wav(freq_hz=440.0, duration_ms=100)).decode("ascii")
        converse_res = await client.voice_converse(
            say="How would you like to proceed?",
            grammar_tip="",
            expect_reply=True,
            language="en-US",
            coach_mode=True,
            max_wait_sec=15.0,
            test_audio_wav_b64=wav_b64,
        )
        assert converse_res["status"] == "ok"
        assert converse_res["transcript"] == "hello from test wav"
        assert converse_res["detected_language"] == "en-US"
        assert converse_res["pronunciation"]["pronunciation"] == 91.5
        assert hub.converse_payloads[0]["test_audio_wav_b64"] == wav_b64

        # 4. Also exercise top-level MCP tool wrapper voice_converse
        mcp_converse_res = await bridge_mod.voice_converse(
            say="Short check",
            expect_reply=False,
        )
        assert mcp_converse_res["status"] == "spoken_only"

        # 5. voice_switch by label
        switch_res = await bridge_mod.voice_switch(target="MyProject")
        assert switch_res["active_session_id"] == "bridge001"
        assert switch_res["active_label"] == "MyProject"

        # 6. voice_end unregisters session
        end_res = await bridge_mod.voice_end()
        assert end_res["ok"] is True
        assert "bridge001" not in hub.sessions

        # Verify every authenticated request carried the exact Bearer token
        assert hub.auth_headers_seen
        assert all(hdr == f"Bearer {token}" for hdr in hub.auth_headers_seen)

    # CRITICAL MCP stdio guarantee: zero bytes written to stdout
    captured = capsys.readouterr()
    assert captured.out == ""


@pytest.mark.asyncio
async def test_mcp_bridge_progress_reporting_resilient(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify ctx.report_progress errors never break voice_converse."""
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge_mod, "PROGRESS_INTERVAL_SEC", 0.01)
    token = "progress-token-123"

    class _FailingContext:
        async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
            raise RuntimeError("Host does not support progress")

    with _LocalTestHub(expected_token=token) as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text(token, encoding="utf-8")

        cfg = CodeWhisperConfig()
        cfg.hub.port = hub.port
        client = BridgeClient(session_id="bridge002", cwd=str(tmp_path), cfg=cfg)

        res = await client.voice_converse(
            say="Testing context resilience",
            expect_reply=False,
            ctx=_FailingContext(),  # type: ignore[arg-type]
        )
        assert res["status"] == "spoken_only"


def test_mcp_bridge_ensure_hub_running_uses_existing_healthy_hub(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    token = "healthy-token"

    with _LocalTestHub(expected_token=token) as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text(token, encoding="utf-8")

        cfg = CodeWhisperConfig()
        cfg.hub.port = hub.port
        base_url, resolved_token = bridge_mod.ensure_hub_running(cfg)
        assert base_url == f"http://127.0.0.1:{hub.port}"
        assert resolved_token == token


@pytest.mark.asyncio
async def test_mcp_bridge_timeout_chain_defaults_and_clamping(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    token = "timeout-chain-token"
    seen_timeouts: list[float] = []

    with _LocalTestHub(expected_token=token) as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text(token, encoding="utf-8")

        cfg = CodeWhisperConfig()
        cfg.hub.port = hub.port
        client = BridgeClient(session_id="bridge-timeout", cwd=str(tmp_path), cfg=cfg)

        orig_post = client._post_with_reregister

        async def _wrapped_post(
            path: str,
            payload: dict[str, Any] | None = None,
            *,
            timeout: float = 15.0,
            register_first: bool = True,
        ) -> dict[str, Any]:
            if path == "/converse":
                seen_timeouts.append(timeout)
            return await orig_post(path, payload, timeout=timeout, register_first=register_first)

        client._post_with_reregister = _wrapped_post  # type: ignore[method-assign]

        # Default max_wait_sec=180.0 (from config.hub.default_park_lease_sec) -> HTTP timeout 270.0
        await client.voice_converse(say="Default timeout check", expect_reply=False)
        assert hub.converse_payloads[-1]["max_wait_sec"] == 180.0
        assert seen_timeouts[-1] == 270.0
        assert seen_timeouts[-1] < 300.0

        # Upper clamp max_wait_sec=999.0 -> clamped to 210.0, HTTP timeout capped at 290.0 (< 300s MCP_TOOL_TIMEOUT)
        await client.voice_converse(say="Clamp check", expect_reply=False, max_wait_sec=999.0)
        assert hub.converse_payloads[-1]["max_wait_sec"] == 210.0
        assert seen_timeouts[-1] == 290.0
        assert seen_timeouts[-1] < 300.0

        # Custom hub.default_park_lease_sec in config is honored when max_wait_sec is omitted
        custom_cfg = CodeWhisperConfig()
        custom_cfg.hub.port = hub.port
        custom_cfg.hub.default_park_lease_sec = 95.0
        custom_client = BridgeClient(session_id="bridge-custom-lease", cwd=str(tmp_path), cfg=custom_cfg)
        custom_orig_post = custom_client._post_with_reregister

        async def _custom_wrapped_post(
            path: str,
            payload: dict[str, Any] | None = None,
            *,
            timeout: float = 15.0,
            register_first: bool = True,
        ) -> dict[str, Any]:
            if path == "/converse":
                seen_timeouts.append(timeout)
            return await custom_orig_post(path, payload, timeout=timeout, register_first=register_first)

        custom_client._post_with_reregister = _custom_wrapped_post  # type: ignore[method-assign]
        await custom_client.voice_converse(say="Custom lease check", expect_reply=False)
        assert hub.converse_payloads[-1]["max_wait_sec"] == 95.0
        assert seen_timeouts[-1] == 185.0
        assert seen_timeouts[-1] < 300.0


@pytest.mark.asyncio
async def test_mcp_bridge_standby_registration_passes_pipe_never_downgrades_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pipe_path = r"\\.\pipe\LOCAL\cc-msg-0123456789abcdef0123456789abcdef"
    pipe_token = "standby-secret-token-xyz"
    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-tab-uuid-1")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", pipe_path)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", pipe_token)

    spawn_called = False

    def _fail_if_spawned(_cfg: CodeWhisperConfig) -> Any:
        nonlocal spawn_called
        spawn_called = True
        raise AssertionError("Standby registration must never spawn a new Hub")

    monkeypatch.setattr(bridge_mod, "_spawn_hub_detached", _fail_if_spawned)

    cfg = CodeWhisperConfig()
    cfg.hub.port = 19991
    client = BridgeClient(session_id="standby-bridge-1", cwd=str(tmp_path), pid=4242, cfg=cfg)

    # 1. When Hub is offline (no hub.token), standby returns False without spawning Hub
    assert client.try_register_standby_sync() is False
    assert spawn_called is False

    token = "standby-hub-token-777"
    with _LocalTestHub(expected_token=token) as hub:
        (tmp_path / "hub.json").write_text(json.dumps({"port": hub.port}), encoding="utf-8")
        (tmp_path / "hub.token").write_text(token, encoding="utf-8")
        cfg.hub.port = hub.port

        # 2. Standby thread registers with enrolled_voice=False + pipe credentials and does not spam
        thread, stop_ev = bridge_mod._start_standby_registration_thread(
            client,
            unregistered_poll_sec=0.02,
            registered_poll_sec=0.05,
        )
        try:
            deadline = 50
            while not hub.register_payloads and deadline > 0:
                import asyncio

                await asyncio.sleep(0.02)
                deadline -= 1
            assert len(hub.register_payloads) == 1
            reg0 = hub.register_payloads[0]
            assert reg0["session_id"] == "standby-bridge-1"
            assert reg0["enrolled_voice"] is False
            assert reg0["claude_session_id"] == "claude-tab-uuid-1"
            assert reg0["messaging_socket"] == pipe_path
            assert reg0["messaging_token"] == pipe_token
            assert hub.sessions["standby-bridge-1"]["enrolled_voice"] is False
            assert hub.active_session_id is None

            # Wait briefly across another poll tick: must not spam repeated /sessions/register calls
            import asyncio

            await asyncio.sleep(0.08)
            assert len(hub.register_payloads) == 1

            # 3. Real tool call upgrades session to enrolled_voice=True
            res = await client.voice_converse(say="Upgrading standby", expect_reply=False)
            assert res["status"] == "spoken_only"
            assert len(hub.register_payloads) == 2
            assert hub.register_payloads[1]["enrolled_voice"] is True
            assert hub.sessions["standby-bridge-1"]["enrolled_voice"] is True

            # 4. Subsequent standby check never downgrades enrolled_voice back to False
            assert client.try_register_standby_sync() is True
            assert hub.sessions["standby-bridge-1"]["enrolled_voice"] is True
        finally:
            stop_ev.set()
            thread.join(timeout=2.0)

        # 5. Process exit cleanup unregisters cleanly
        client.unregister_best_effort_sync(timeout_sec=0.5)
        assert "standby-bridge-1" in hub.ended_session_ids
        assert "standby-bridge-1" not in hub.sessions

    # Zero stdout writes guaranteed
    captured = capsys.readouterr()
    assert captured.out == ""

