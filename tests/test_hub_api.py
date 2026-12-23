"""FastAPI security and endpoint integration tests for CodeWhisper Voice Hub."""

from __future__ import annotations

import asyncio
import base64
import ctypes
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codewhisper import __version__
from codewhisper.config import AudioSettings, CodeWhisperConfig, HubSettings, SummarizerSettings
from codewhisper.hub import server as hub_server
from codewhisper.hub import state_machine as sm_mod
from codewhisper.hub.server import _build_allowed_hosts, _get_kernel32, create_app, main as hub_main
from codewhisper.hub.state_machine import VoiceHubEngine
from codewhisper.models import RecognitionResult
from codewhisper.speech.audio_io import generate_chime_wav
from codewhisper.speech.base import SpeechProvider


class _StubProvider(SpeechProvider):
    def __init__(self, name: str = "azure_personal_f0") -> None:
        self.name = name

    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        _ = text, voice
        return generate_chime_wav(duration_ms=25)

    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        _ = wav_bytes, language, coach_mode
        return RecognitionResult(text="ship it", detected_language="en-US", provider=self.name, status="ok")


class _StubAudio:
    def play_wav_interruptible(self, wav_bytes: bytes, stop_event: Any, chunk_ms: int = 30) -> bool:
        _ = wav_bytes, stop_event, chunk_ms
        return True

    def record_utterance(self, stop_event: Any, cfg: AudioSettings) -> tuple[bytes | None, str]:
        _ = stop_event, cfg
        return generate_chime_wav(duration_ms=25), "ok"

    def list_devices(self) -> dict[str, Any]:
        return {"ok": True, "inputs": [], "outputs": []}


def _make_client(token: str = "test-secret-token-123", port: int = 8765) -> tuple[TestClient, VoiceHubEngine, dict[str, bool]]:
    cfg = CodeWhisperConfig(
        hub=HubSettings(port=port, enable_overlay=False),
        audio=AudioSettings(play_chimes=False),
        summarizer=SummarizerSettings(enabled=False),
    )
    engine = VoiceHubEngine(
        cfg,
        azure_provider=_StubProvider(),
        fallback_provider=_StubProvider(name="local_fallback"),
        audio_manager=_StubAudio(),
        port=port,
    )
    shutdown_flag = {"called": False}
    app = create_app(
        engine,
        bearer_token=token,
        port=port,
        allow_test_host=True,
        enable_lifespan_tasks=False,
        on_shutdown_request=lambda: shutdown_flag.__setitem__("called", True),
    )
    return TestClient(app), engine, shutdown_flag


def test_security_host_origin_and_bearer_enforcement() -> None:
    token = "tok-secure-abc"
    client, _engine, _flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    # 1. GET /health is public (valid host, no auth required, minimal response)
    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json() == {"status": "ok", "version": __version__}

    # 2. Missing bearer token -> 401
    assert client.get("/status").status_code == 401

    # 3. Wrong bearer token -> 401
    assert client.get("/status", headers={"Authorization": "Bearer wrong"}).status_code == 401

    # 4. Origin header rejected with 403 (even on /health and even with valid token)
    assert client.get("/health", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/status", headers={**auth, "Origin": "http://localhost:3000"}).status_code == 403

    # 5. Disallowed Host header rejected with 403 (DNS rebinding guard)
    assert client.get("/health", headers={"Host": "evil.attacker.com"}).status_code == 403
    assert client.get("/status", headers={**auth, "Host": "evil.attacker.com:8765"}).status_code == 403
    # Non-80 port MUST reject bare Host without explicit :port
    assert client.get("/health", headers={"Host": "localhost"}).status_code == 403
    assert client.get("/status", headers={**auth, "Host": "localhost"}).status_code == 403
    assert client.get("/status", headers={**auth, "Host": "127.0.0.1"}).status_code == 403
    assert client.get("/status", headers={**auth, "Host": "localhost:9999"}).status_code == 403

    # 6. Valid localhost host with explicit :port + valid bearer -> 200
    r_status = client.get("/status", headers={**auth, "Host": "127.0.0.1:8765"})
    assert r_status.status_code == 200
    assert r_status.json()["version"] == __version__
    assert client.get("/status", headers={**auth, "Host": "localhost:8765"}).status_code == 200

    # Port 80 allows bare localhost/127.0.0.1; non-80 does not; testserver only when allowed
    assert "localhost" not in _build_allowed_hosts(8765, allow_test_host=False)
    assert "127.0.0.1" not in _build_allowed_hosts(8765, allow_test_host=False)
    assert "testserver" not in _build_allowed_hosts(8765, allow_test_host=False)
    assert "127.0.0.1:8765" in _build_allowed_hosts(8765, allow_test_host=False)
    assert "localhost:8765" in _build_allowed_hosts(8765, allow_test_host=False)
    assert "localhost" in _build_allowed_hosts(80, allow_test_host=False)
    assert "127.0.0.1" in _build_allowed_hosts(80, allow_test_host=False)
    assert "testserver" in _build_allowed_hosts(8765, allow_test_host=True)


def test_full_api_lifecycle_register_converse_speak_hooks_controls() -> None:
    token = "tok-lifecycle-xyz"
    client, _engine, shutdown_flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    # Register two sessions
    r1 = client.post(
        "/sessions/register",
        headers=auth,
        json={"session_id": "s1", "cwd": r"C:\Personal\CodeWhisper"},
    )
    assert r1.status_code == 200
    assert r1.json()["label"] == "CodeWhisper"

    r2 = client.post(
        "/sessions/register",
        headers=auth,
        json={"session_id": "s2", "cwd": r"C:\Personal\F"},
    )
    assert r2.status_code == 200
    assert r2.json()["label"] == "F"

    # Converse with deterministic test_audio_wav_b64
    wav_b64 = base64.b64encode(generate_chime_wav(duration_ms=25)).decode("ascii")
    rc = client.post(
        "/converse",
        headers=auth,
        json={
            "session_id": "s1",
            "cwd": r"C:\Personal\CodeWhisper",
            "say": "Hello from CodeWhisper.",
            "expect_reply": True,
            "test_audio_wav_b64": wav_b64,
        },
    )
    assert rc.status_code == 200
    data_c = rc.json()
    assert data_c["status"] == "ok"
    assert data_c["transcript"] == "ship it"

    # Speak endpoint
    rs = client.post(
        "/speak",
        headers=auth,
        json={"session_id": "s1", "cwd": r"C:\Personal\CodeWhisper", "text": "Build green."},
    )
    assert rs.status_code == 200
    assert rs.json()["status"] == "spoken_only"

    # Manual focus switch to s2 by label
    rf = client.post("/control/focus", headers=auth, json={"target": "F"})
    assert rf.status_code == 200
    assert rf.json()["active_session_id"] == "s2"

    # Unknown focus target -> 404
    assert client.post("/control/focus", headers=auth, json={"target": "NoSuchTab"}).status_code == 404

    # Hooks (Stop & Notification) on s2
    r_stop = client.post(
        "/hooks/stop",
        headers=auth,
        json={"session_id": "s2", "cwd": r"C:\Personal\F", "text": "Finished drafting slides."},
    )
    assert r_stop.status_code == 200
    assert r_stop.json()["queued"] is True
    assert r_stop.json()["reason"] == "scheduled"
    asyncio.run(_engine.drain_background_tasks())

    r_notif = client.post(
        "/hooks/notification",
        headers=auth,
        json={"session_id": "s2", "cwd": r"C:\Personal\F", "message": "Confirm tool permission"},
    )
    assert r_notif.status_code == 200
    assert r_notif.json()["status"] == "queued"

    # Follow-focus & mute toggles
    r_ff = client.post("/control/follow-focus", headers=auth, json={"enabled": False})
    assert r_ff.status_code == 200
    assert r_ff.json()["follow_focus"] is False

    r_mute = client.post("/control/mute", headers=auth, json={"muted": True})
    assert r_mute.status_code == 200
    assert r_mute.json()["muted"] is True

    # End session
    r_end = client.post("/sessions/s1/end", headers=auth)
    assert r_end.status_code == 200
    assert r_end.json()["status"] == "ended"

    # Shutdown control triggers hook cleanly
    r_sd = client.post("/control/shutdown", headers=auth)
    assert r_sd.status_code == 200
    assert r_sd.json()["status"] == "shutting_down"
    assert shutdown_flag["called"] is True


def test_hub_server_cli_help_flags_and_loopback_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    # 1. --help exits 0 cleanly without launching the server
    with pytest.raises(SystemExit) as exc_help:
        hub_main(["--help"])
    assert exc_help.value.code == 0

    # 2. Non-loopback --host is rejected by CLI argument parser
    with pytest.raises(SystemExit) as exc_bad_host:
        hub_main(["--host", "0.0.0.0"])
    assert exc_bad_host.value.code != 0

    # 3. --port 19999 --no-overlay --host localhost overrides config and passes to uvicorn & overlay
    captured: dict[str, Any] = {}

    class _FakeMutex:
        def __init__(self, name: str) -> None:
            captured["mutex_name"] = name
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True
            captured["mutex_released"] = True

    class _FakeUvicornServer:
        def __init__(self, config: Any) -> None:
            captured["uv_host"] = config.host
            captured["uv_port"] = config.port
            self.should_exit = False

        def run(self) -> None:
            captured["uv_ran"] = True

    class _FakeOverlay:
        def __init__(self, engine: Any, *, focus_watcher: Any = None, enabled: bool = True) -> None:
            captured["overlay_enabled"] = enabled
            self._loop = None

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(hub_server, "_WindowsNamedMutex", _FakeMutex)
    monkeypatch.setattr(hub_server.uvicorn, "Server", _FakeUvicornServer)
    monkeypatch.setattr(hub_server, "VoiceHubOverlay", _FakeOverlay)

    base_cfg = CodeWhisperConfig(hub=HubSettings(port=8765, host="127.0.0.1", enable_overlay=True))
    rc = hub_main(["--port", "19999", "--no-overlay", "--host", "localhost"], cfg=base_cfg)
    assert rc == 0
    assert captured["uv_port"] == 19999
    assert captured["uv_host"] == "localhost"
    assert captured["overlay_enabled"] is False
    assert captured["uv_ran"] is True
    assert captured["mutex_released"] is True
    # Input config object was not mutated in-place
    assert base_cfg.hub.port == 8765
    assert base_cfg.hub.enable_overlay is True


def test_windows_mutex_kernel32_64bit_ctypes_prototypes() -> None:
    if hub_server.os.name != "nt":
        pytest.skip("Windows-only kernel32 ctypes test")
    k32 = _get_kernel32()
    assert k32.CreateMutexW.argtypes == [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    assert k32.CreateMutexW.restype == ctypes.c_void_p
    assert k32.ReleaseMutex.argtypes == [ctypes.c_void_p]
    assert k32.ReleaseMutex.restype == ctypes.c_bool
    assert k32.CloseHandle.argtypes == [ctypes.c_void_p]
    assert k32.CloseHandle.restype == ctypes.c_bool

    # Real acquire -> second instance blocked -> release -> re-acquire succeeds
    m1 = hub_server._WindowsNamedMutex(r"Local\CodeWhisperTestMutex64Bit")
    m2 = hub_server._WindowsNamedMutex(r"Local\CodeWhisperTestMutex64Bit")
    try:
        assert m1.acquire() is True
        assert m2.acquire() is False
    finally:
        m1.release()
        m2.release()
    m3 = hub_server._WindowsNamedMutex(r"Local\CodeWhisperTestMutex64Bit")
    try:
        assert m3.acquire() is True
    finally:
        m3.release()


def test_control_vscode_focus_endpoint_and_status_wire_contract() -> None:
    token = "tok-companion-wire-contract"
    client, _engine, _flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    # Register two sessions in the same workspace
    assert (
        client.post(
            "/sessions/register",
            headers=auth,
            json={"session_id": "s-tab1", "cwd": r"C:\Personal\CodeWhisper"},
        ).status_code
        == 200
    )

    # POST /control/vscode-focus requires auth and rejects Origin
    assert (
        client.post(
            "/control/vscode-focus",
            json={"window_id": "w1", "window_focused": True},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/control/vscode-focus",
            headers={**auth, "Origin": "https://evil.example"},
            json={"window_id": "w1", "window_focused": True},
        ).status_code
        == 403
    )

    # Valid companion focus update with Claude visible
    r_vis = client.post(
        "/control/vscode-focus",
        headers=auth,
        json={
            "window_id": "win-abc",
            "workspace_path": r"C:\Personal\CodeWhisper",
            "workspace_name": "CodeWhisper",
            "window_focused": True,
            "has_claude_tabs": True,
            "claude_visible": True,
            "active_claude_tab_label": "claude-voice",
            "visible_claude_tabs": ["claude-voice"],
            "all_claude_tab_labels": ["claude-voice", "other-tab"],
            "overlay_suppressed": True,
        },
    )
    assert r_vis.status_code == 200
    body_vis = r_vis.json()
    assert body_vis == {
        "ok": True,
        "active_session_id": "s-tab1",
        "paused": False,
        "paused_non_vscode": False,
        "paused_hidden_claude": False,
        "companion_connected": True,
    }

    # GET /status exposes all Frozen Wire Contract fields + session.tab_label
    r_st = client.get("/status", headers=auth)
    assert r_st.status_code == 200
    st = r_st.json()
    assert st["paused_hidden_claude"] is False
    assert st["paused"] is False
    assert st["companion_connected"] is True
    assert st["overlay_suppressed"] is True
    assert st["sessions"][0]["tab_label"] == "claude-voice"

    # Covering Claude tab pauses via paused_hidden_claude
    r_cov = client.post(
        "/control/vscode-focus",
        headers=auth,
        json={
            "window_id": "win-abc",
            "workspace_path": r"C:\Personal\CodeWhisper",
            "workspace_name": "CodeWhisper",
            "window_focused": True,
            "has_claude_tabs": True,
            "claude_visible": False,
            "active_claude_tab_label": "claude-voice",
            "visible_claude_tabs": [],
            "all_claude_tab_labels": ["claude-voice", "other-tab"],
            "overlay_suppressed": True,
        },
    )
    assert r_cov.status_code == 200
    assert r_cov.json()["paused_hidden_claude"] is True
    assert r_cov.json()["paused"] is True

    # /control/focus returns backward-compatible fields + focused/session for companion
    r_foc = client.post("/control/focus", headers=auth, json={"target": "s-tab1"})
    assert r_foc.status_code == 200
    foc = r_foc.json()
    assert foc["focused"] is True
    assert foc["active_session_id"] == "s-tab1"
    assert foc["session"]["session_id"] == "s-tab1"


def test_cli_install_claude_upgrades_mcp_tool_timeout_to_300000(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    from codewhisper import cli

    fake_home = Path(tmp_path)
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"

    # Pre-existing settings with old 180000 timeout must be upgraded to "300000"
    settings_path.write_text(
        json.dumps({"env": {"MCP_TOOL_TIMEOUT": "180000"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: fake_home))

    rc = cli.main(["install-claude"])
    assert rc == 0
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated["env"]["MCP_TOOL_TIMEOUT"] == "300000"

    # Higher custom timeout (e.g. "600000") is preserved without downgrading
    settings_path.write_text(
        json.dumps({"env": {"MCP_TOOL_TIMEOUT": "600000"}}),
        encoding="utf-8",
    )
    rc2 = cli.main(["install-claude"])
    assert rc2 == 0
    preserved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert preserved["env"]["MCP_TOOL_TIMEOUT"] == "600000"


def test_cli_install_claude_writes_forward_slash_hook_commands_for_git_bash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    from codewhisper import cli

    fake_home = Path(tmp_path)
    # Seed pre-existing slow MCP servers with `codewhisper` non-first to verify idempotent promotion + order preservation
    (fake_home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "enghub": {"type": "stdio", "command": "agency"},
                    "codewhisper": {"type": "stdio", "command": "old-codewhisper"},
                    "ado": {"type": "stdio", "command": "agency"},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(
        cli,
        "_resolve_script_command",
        lambda script_name, fallback_module: (
            (r"Q:\CodeWhisper\.venv\Scripts\codewhisper-mcp.exe", [])
            if script_name == "codewhisper-mcp"
            else (r"Q:\CodeWhisper\.venv\Scripts\codewhisper-hook.exe", [])
        ),
    )

    rc = cli.main(["install-claude"])
    assert rc == 0

    claude_cfg = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
    assert list(claude_cfg["mcpServers"].keys()) == ["codewhisper", "enghub", "ado"]

    settings_path = fake_home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    stop_cmd = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    notify_cmd = settings["hooks"]["Notification"][0]["hooks"][0]["command"]

    assert "\\" not in stop_cmd
    assert "\\" not in notify_cmd
    assert stop_cmd == "Q:/CodeWhisper/.venv/Scripts/codewhisper-hook.exe stop"
    assert notify_cmd == "Q:/CodeWhisper/.venv/Scripts/codewhisper-hook.exe notify"


def test_cli_install_claude_migrates_legacy_backslash_hooks_and_quotes_metacharacters(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    from codewhisper import cli

    fake_home = Path(tmp_path)
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"

    # Seed legacy backslash hook entries plus an unrelated hook to verify idempotent in-place migration
    legacy_settings = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": r"Q:\CodeWhisper\.venv\Scripts\codewhisper-hook.exe stop", "timeout": 5},
                        {"type": "command", "command": "echo keep-me", "timeout": 5},
                    ]
                }
            ],
            "Notification": [
                {
                    "hooks": [
                        {"type": "command", "command": r"Q:\CodeWhisper\.venv\Scripts\codewhisper-hook.exe notify", "timeout": 5},
                    ]
                }
            ],
        }
    }
    settings_path.write_text(json.dumps(legacy_settings), encoding="utf-8")

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(
        cli,
        "_resolve_script_command",
        lambda script_name, fallback_module: (
            (r"C:\Program Files (x86)\CodeWhisper\codewhisper-mcp.exe", [])
            if script_name == "codewhisper-mcp"
            else (r"C:\Program Files (x86)\CodeWhisper\codewhisper-hook.exe", [])
        ),
    )

    rc = cli.main(["install-claude"])
    assert rc == 0

    migrated = json.loads(settings_path.read_text(encoding="utf-8"))
    stop_hooks = migrated["hooks"]["Stop"][0]["hooks"]
    notify_hooks = migrated["hooks"]["Notification"][0]["hooks"]

    # Idempotent in-place migration: count unchanged and unrelated hook preserved
    assert len(migrated["hooks"]["Stop"]) == 1
    assert len(stop_hooks) == 2
    assert stop_hooks[1]["command"] == "echo keep-me"
    assert stop_hooks[0]["command"] == '"C:/Program Files (x86)/CodeWhisper/codewhisper-hook.exe" stop'
    assert notify_hooks[0]["command"] == '"C:/Program Files (x86)/CodeWhisper/codewhisper-hook.exe" notify'

    # Also verify non-space metacharacter (e.g. '&' or '(x86)' without space) triggers double-quoting
    monkeypatch.setattr(
        cli,
        "_resolve_script_command",
        lambda script_name, fallback_module: (
            (r"C:\Tools&Apps\codewhisper-mcp.exe", [])
            if script_name == "codewhisper-mcp"
            else (r"C:\Tools&Apps\codewhisper-hook.exe", [])
        ),
    )
    rc2 = cli.main(["install-claude"])
    assert rc2 == 0
    migrated2 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert migrated2["hooks"]["Stop"][0]["hooks"][0]["command"] == '"C:/Tools&Apps/codewhisper-hook.exe" stop'
    assert migrated2["hooks"]["Notification"][0]["hooks"][0]["command"] == '"C:/Tools&Apps/codewhisper-hook.exe" notify'


def test_resolve_hub_mutex_name_default_data_dir_and_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.delenv("CODEWHISPER_HUB_MUTEX_NAME", raising=False)
    monkeypatch.delenv("CODEWHISPER_DATA_DIR", raising=False)
    assert hub_server._resolve_hub_mutex_name() == hub_server.HUB_MUTEX_NAME

    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(tmp_path))
    scoped = hub_server._resolve_hub_mutex_name()
    assert scoped.startswith(f"{hub_server.HUB_MUTEX_NAME}_")
    assert len(scoped) == len(hub_server.HUB_MUTEX_NAME) + 1 + 8
    assert scoped != hub_server.HUB_MUTEX_NAME

    monkeypatch.setenv("CODEWHISPER_HUB_MUTEX_NAME", r"Local\CustomCodeWhisperMutex")
    assert hub_server._resolve_hub_mutex_name() == r"Local\CustomCodeWhisperMutex"


def test_control_start_voice_endpoint_security_pipe_injection_and_no_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "tok-start-voice-api"
    client, engine, _flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    # 1. Requires Bearer auth and rejects Origin
    assert (
        client.post(
            "/control/start-voice",
            json={"workspace_path": r"C:\Personal\CodeWhisper"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/control/start-voice",
            headers={**auth, "Origin": "https://evil.example"},
            json={"workspace_path": r"C:\Personal\CodeWhisper"},
        ).status_code
        == 403
    )

    # 2. Register standby session with valid pipe + secret token
    pipe_path = r"\\.\pipe\LOCAL\cc-msg-abcdef0123456789abcdef0123456789"
    pipe_token = "secret-pipe-token-do-not-leak"
    reg = client.post(
        "/sessions/register",
        headers=auth,
        json={
            "session_id": "standby-api-1",
            "cwd": r"C:\Personal\CodeWhisper",
            "enrolled_voice": False,
            "messaging_socket": pipe_path,
            "messaging_token": pipe_token,
        },
    )
    assert reg.status_code == 200
    assert reg.json()["enrolled_voice"] is False
    assert pipe_token not in reg.text
    assert pipe_path not in reg.text

    # Also register an invalid path traversal pipe — must be rejected
    reg_evil = client.post(
        "/sessions/register",
        headers=auth,
        json={
            "session_id": "standby-evil",
            "cwd": r"C:\Personal\EvilOnly",
            "enrolled_voice": False,
            "messaging_socket": r"C:\Windows\Temp\evil.txt",
            "messaging_token": "evil-token",
        },
    )
    assert reg_evil.status_code == 200

    # GET /status never exposes messaging_socket or messaging_token and active_session_id stays None
    st_resp = client.get("/status", headers=auth)
    assert st_resp.status_code == 200
    assert pipe_token not in st_resp.text
    assert pipe_path not in st_resp.text
    assert st_resp.json()["active_session_id"] is None

    # Starting voice on EvilOnly fails cleanly because invalid pipe was ignored
    r_evil = client.post(
        "/control/start-voice",
        headers=auth,
        json={"workspace_path": r"C:\Personal\EvilOnly"},
    )
    assert r_evil.status_code == 200
    assert r_evil.json()["started"] is False
    assert r_evil.json()["method"] == "none"

    # 3. Verify _inject_claude_pipe_message writes exact auth + user JSON lines
    written_payloads: list[tuple[str, bytes]] = []

    class _FakePipe:
        def __init__(self, path: str) -> None:
            self._path = path

        def __enter__(self) -> _FakePipe:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def write(self, data: bytes) -> int:
            written_payloads.append((self._path, data))
            return len(data)

    import builtins
    import json

    real_open = builtins.open

    def _patched_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if file == pipe_path and "wb" in mode:
            return _FakePipe(str(file))
        return real_open(file, mode, *args, **kwargs)

    waited_pipes: list[tuple[str, int]] = []
    if sm_mod.os.name == "nt":
        monkeypatch.setattr(
            sm_mod,
            "_wait_windows_named_pipe",
            lambda p, ms: waited_pipes.append((p, ms)),
        )
        monkeypatch.setattr(builtins, "open", _patched_open)
    else:
        monkeypatch.setattr(
            sm_mod,
            "_inject_claude_pipe_message",
            lambda p, t, pr, timeout_ms=800: written_payloads.append(
                (
                    p,
                    (
                        json.dumps({"type": "auth", "token": t}, separators=(",", ":"))
                        + "\n"
                        + json.dumps({"type": "user", "message": {"role": "user", "content": pr}}, separators=(",", ":"))
                        + "\n"
                    ).encode("utf-8"),
                )
            ),
        )

    r_start = client.post(
        "/control/start-voice",
        headers=auth,
        json={
            "workspace_path": r"C:\Personal\CodeWhisper",
            "tab_label": "Voice Tab",
            "prompt": "/voice",
        },
    )
    assert r_start.status_code == 200
    body = r_start.json()
    assert body["started"] is True
    assert body["method"] == "messaging_pipe"
    assert body["session_id"] == "standby-api-1"
    assert body["label"] == "CodeWhisper"

    if sm_mod.os.name == "nt":
        assert waited_pipes == [(pipe_path, 800)]
    assert len(written_payloads) == 1
    written_path, raw_bytes = written_payloads[0]
    assert written_path == pipe_path
    lines = [json.loads(line) for line in raw_bytes.decode("utf-8").splitlines()]
    assert lines == [
        {"type": "auth", "token": pipe_token},
        {"type": "user", "message": {"role": "user", "content": "/voice"}},
    ]
    assert engine.sessions["standby-api-1"].enrolled_voice is True
    assert engine.active_session_id == "standby-api-1"
    assert engine.sessions["standby-api-1"].tab_label == "Voice Tab"


def test_control_start_voice_empty_workspace_rejected_and_token_control_chars_blocked() -> None:
    token = "tok-start-voice-guards"
    client, engine, _flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    pipe_path = r"\\.\pipe\LOCAL\cc-msg-aaaa1111bbbb2222cccc3333dddd4444"
    client.post(
        "/sessions/register",
        headers=auth,
        json={
            "session_id": "standby-other-ws",
            "cwd": r"C:\Personal\OtherWorkspace",
            "enrolled_voice": False,
            "messaging_socket": pipe_path,
            "messaging_token": "clean-secret-token",
        },
    )

    # Empty workspace payload with no tab_label must fail immediately without touching unrelated workspaces
    r_empty = client.post("/control/start-voice", headers=auth, json={})
    assert r_empty.status_code == 200
    assert r_empty.json() == {
        "started": False,
        "method": "none",
        "reason": "No workspace specified",
    }
    assert engine.sessions["standby-other-ws"].enrolled_voice is False
    assert engine.active_session_id is None

    # Token containing CR/LF control characters is rejected during registration
    client.post(
        "/sessions/register",
        headers=auth,
        json={
            "session_id": "standby-bad-tok",
            "cwd": r"C:\Personal\BadTokRepo",
            "enrolled_voice": False,
            "messaging_socket": pipe_path,
            "messaging_token": "tok-with\r\ninjection",
        },
    )
    assert engine._runtimes["standby-bad-tok"].messaging_socket is None
    assert engine._runtimes["standby-bad-tok"].messaging_token is None


def test_control_interrupt_endpoint_auth_and_speaking_transition() -> None:
    import threading
    import time

    token = "tok-interrupt-api"
    client, engine, _flag = _make_client(token=token)
    auth = {"Authorization": f"Bearer {token}"}

    # 1. Requires Bearer auth and rejects Origin
    assert client.post("/control/interrupt").status_code == 401
    assert client.post("/control/interrupt", headers={**auth, "Origin": "https://evil.example"}).status_code == 403

    # 2. Register session; when idle, returns interrupted=False
    client.post(
        "/sessions/register",
        headers=auth,
        json={"session_id": "s-int", "cwd": r"C:\Personal\CodeWhisper"},
    )
    r_idle = client.post("/control/interrupt", headers=auth, json={"target": "s-int"})
    assert r_idle.status_code == 200
    assert r_idle.json() == {"interrupted": False, "session_id": "s-int", "reason": "not_speaking"}

    # 3. While SPEAKING, POST /control/interrupt aborts playback immediately and enters LISTENING without muting
    play_started = threading.Event()
    record_started = threading.Event()
    record_release = threading.Event()

    class _BlockingInterruptAudio:
        def play_wav_interruptible(self, wav_bytes: bytes, stop_event: threading.Event, chunk_ms: int = 30) -> bool:
            _ = wav_bytes, chunk_ms
            play_started.set()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    return False
                time.sleep(0.01)
            return True

        def record_utterance(self, stop_event: threading.Event, cfg: AudioSettings) -> tuple[bytes | None, str]:
            _ = cfg
            record_started.set()
            record_release.wait(timeout=3.0)
            if stop_event.is_set():
                return None, "interrupted"
            return generate_chime_wav(duration_ms=25), "ok"

        def list_devices(self) -> dict[str, Any]:
            return {"ok": True, "inputs": [], "outputs": []}

    engine._audio = _BlockingInterruptAudio()

    converse_out: dict[str, Any] = {}

    def _run_converse() -> None:
        resp = client.post(
            "/converse",
            headers=auth,
            json={
                "session_id": "s-int",
                "cwd": r"C:\Personal\CodeWhisper",
                "say": "Speaking a long update.",
                "expect_reply": True,
            },
        )
        converse_out["status_code"] = resp.status_code
        converse_out["body"] = resp.json()

    worker = threading.Thread(target=_run_converse, daemon=True)
    worker.start()

    assert play_started.wait(timeout=2.0)
    r_int = client.post("/control/interrupt", headers=auth)
    assert r_int.status_code == 200
    assert r_int.json()["interrupted"] is True
    assert r_int.json()["session_id"] == "s-int"
    assert engine.muted is False

    assert record_started.wait(timeout=2.0)
    record_release.set()
    worker.join(timeout=3.0)
    assert converse_out["status_code"] == 200
    assert converse_out["body"]["status"] == "ok"
    assert converse_out["body"]["transcript"] == "ship it"


def test_control_voice_endpoint_security_cycle_preset_custom_and_status_fields(
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    token = "tok-voice-control-api"
    cfg_file = Path(tmp_path) / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "azure": {
                    "region": "eastus2",
                    "default_voice": "en-US-Ava:DragonHDV3Neural",
                }
            }
        ),
        encoding="utf-8",
    )

    client, engine, _flag = _make_client(token=token)
    engine._config_path = cfg_file
    auth = {"Authorization": f"Bearer {token}"}

    # 1. Requires Bearer auth and rejects Origin
    assert client.post("/control/voice").status_code == 401
    assert (
        client.post(
            "/control/voice",
            headers={**auth, "Origin": "https://evil.example"},
            json={"cycle": True},
        ).status_code
        == 403
    )

    # 2. Register a session and verify GET /status exposes current_voice, current_voice_label,
    #    current_voice_preset_id, and all configured voice_presets
    assert (
        client.post(
            "/sessions/register",
            headers=auth,
            json={"session_id": "s-voice", "cwd": r"C:\Personal\CodeWhisper"},
        ).status_code
        == 200
    )
    st0 = client.get("/status", headers=auth).json()
    assert st0["current_voice"] == "en-US-Ava:DragonHDV3Neural"
    assert st0["current_voice_label"] == "Ava (美式 HD V3)"
    assert st0["current_voice_preset_id"] == "ava"
    assert [p["id"] for p in st0["voice_presets"]] == ["ava", "xiaochen", "meera"]
    assert st0["voice_presets"][0]["voice"] == "en-US-Ava:DragonHDV3Neural"
    assert st0["voice_presets"][1]["voice"] == "zh-CN-Xiaochen:DragonHDV3Neural"
    assert st0["voice_presets"][2]["voice"] == "en-IN-Meera:DragonHDV3Neural"

    # 3. POST /control/voice with empty body defaults to cycle=True (Ava -> Xiaochen)
    r_cyc = client.post("/control/voice", headers=auth)
    assert r_cyc.status_code == 200
    assert r_cyc.json() == {
        "ok": True,
        "preset_id": "xiaochen",
        "label": "晓辰 (中文 HD V3)",
        "voice": "zh-CN-Xiaochen:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%",
        "persisted": True,
    }
    assert engine.sessions["s-voice"].voice_name == "zh-CN-Xiaochen:DragonHDV3Neural"

    # 4. Select explicit preset_id=meera
    r_meera = client.post(
        "/control/voice",
        headers=auth,
        json={"preset_id": "meera", "persist": True},
    )
    assert r_meera.status_code == 200
    assert r_meera.json()["preset_id"] == "meera"
    assert r_meera.json()["voice"] == "en-IN-Meera:DragonHDV3Neural"
    assert r_meera.json()["persisted"] is True

    st_meera = client.get("/status", headers=auth).json()
    assert st_meera["current_voice"] == "en-IN-Meera:DragonHDV3Neural"
    assert st_meera["current_voice_label"] == "Meera (印度英语 HD V3)"
    assert st_meera["current_voice_preset_id"] == "meera"
    assert [p["id"] for p in st_meera["voice_presets"]] == ["ava", "xiaochen", "meera"]

    # 4b. Select custom voice -> current_voice_preset_id becomes "" while voice_presets remains intact
    r_custom = client.post(
        "/control/voice",
        headers=auth,
        json={"voice": "zh-CN-XiaomoNeural", "style": "cheerful", "role": "Girl", "persist": True},
    )
    assert r_custom.status_code == 200
    assert r_custom.json()["preset_id"] == ""
    st_custom = client.get("/status", headers=auth).json()
    assert st_custom["current_voice"] == "zh-CN-XiaomoNeural"
    assert st_custom["current_voice_label"] == "zh-CN-XiaomoNeural"
    assert st_custom["current_voice_preset_id"] == ""
    assert [p["id"] for p in st_custom["voice_presets"]] == ["ava", "xiaochen", "meera"]

    # 5. Unknown preset_id or malformed voice -> HTTP 400
    assert (
        client.post(
            "/control/voice",
            headers=auth,
            json={"preset_id": "unknown-preset"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/control/voice",
            headers=auth,
            json={"voice": "bad<voice>"},
        ).status_code
        == 400
    )


def test_cli_set_voice_persists_and_notifies_running_hub(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path
    from unittest.mock import MagicMock

    from codewhisper import cli

    data_dir = Path(tmp_path) / "cw_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = data_dir / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "hub": {"port": 18765},
                "azure": {
                    "region": "eastus2",
                    "account_name": "keep-account",
                    "default_voice": "en-US-Ava:DragonHDV3Neural",
                },
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "hub.token").write_text("live-hub-token", encoding="utf-8")
    (data_dir / "hub.json").write_text(json.dumps({"port": 18765}), encoding="utf-8")

    monkeypatch.setenv("CODEWHISPER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("CODEWHISPER_CONFIG", str(cfg_path))

    posted: list[dict[str, Any]] = []

    def _fake_get(url: str, **kwargs: Any) -> Any:
        _ = kwargs
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"status": "ok"}
        return resp

    def _fake_post(url: str, *, headers: dict[str, str] | None = None, json: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        _ = kwargs
        posted.append({"url": url, "headers": dict(headers or {}), "json": dict(json or {})})
        return MagicMock(status_code=200, text="ok")

    monkeypatch.setattr(cli.httpx, "get", _fake_get)
    monkeypatch.setattr(cli.httpx, "post", _fake_post)

    # 1. Preset selection (`meera`)
    rc1 = cli.main(["set-voice", "meera"])
    assert rc1 == 0
    saved1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved1["azure"]["account_name"] == "keep-account"
    assert saved1["azure"]["default_voice"] == "en-IN-Meera:DragonHDV3Neural"
    assert saved1["azure"]["voice_style"] == ""
    assert saved1["azure"]["voice_role"] == ""
    assert saved1["azure"]["speech_rate"] == "+5%"
    assert len(posted) == 1
    assert posted[0]["url"] == "http://127.0.0.1:18765/control/voice"
    assert posted[0]["headers"]["Authorization"] == "Bearer live-hub-token"
    assert posted[0]["json"]["preset_id"] == "meera"
    assert posted[0]["json"]["persist"] is False

    # 2. Raw voice ShortName with style/role/rate overrides
    rc2 = cli.main(
        [
            "set-voice",
            "zh-CN-XiaomoNeural",
            "--style",
            "cheerful",
            "--role",
            "Girl",
            "--rate",
            "+3%",
        ]
    )
    assert rc2 == 0
    saved2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved2["azure"]["default_voice"] == "zh-CN-XiaomoNeural"
    assert saved2["azure"]["voice_style"] == "cheerful"
    assert saved2["azure"]["voice_role"] == "Girl"
    assert saved2["azure"]["speech_rate"] == "+3%"
    assert len(posted) == 2
    assert posted[1]["json"]["preset_id"] is None
    assert posted[1]["json"]["voice"] == "zh-CN-XiaomoNeural"
    assert posted[1]["json"]["style"] == "cheerful"
    assert posted[1]["json"]["role"] == "Girl"
    assert posted[1]["json"]["rate"] == "+3%"

    # 3. `--list` returns 0 without mutating config or posting
    rc3 = cli.main(["set-voice", "--list"])
    assert rc3 == 0
    assert len(posted) == 2


def test_cli_install_claude_installs_bundled_voice_skill_and_preserves_existing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: Any,
) -> None:
    from pathlib import Path

    from codewhisper import cli

    fake_home = Path(tmp_path) / "fresh_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: fake_home))

    # 1. Dry-run previews skill installation without creating ~/.claude/skills/voice
    rc_dry = cli.main(["install-claude", "--dry-run"])
    assert rc_dry == 0
    skill_dst = fake_home / ".claude" / "skills" / "voice" / "SKILL.md"
    assert not skill_dst.exists()

    # 2. Fresh machine (even if empty ~/.claude/skills/voice dir already exists) installs bundled SKILL.md cleanly
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    rc_fresh = cli.main(["install-claude"])
    assert rc_fresh == 0
    assert skill_dst.is_file()
    bundled_text = cli._bundled_voice_skill_path().read_text(encoding="utf-8")
    assert skill_dst.read_text(encoding="utf-8") == bundled_text

    # 3. Existing customized skill is preserved by default (no clobber!)
    custom_text = "# My customized /voice skill\n"
    skill_dst.write_text(custom_text, encoding="utf-8")
    capsys.readouterr()
    rc_preserve = cli.main(["install-claude"])
    assert rc_preserve == 0
    out_preserve = capsys.readouterr().out
    assert "[SKIP] Existing skill preserved" in out_preserve
    assert skill_dst.read_text(encoding="utf-8") == custom_text

    # 4. Explicit --update-skill overwrites non-symlinked skill with backup
    rc_update = cli.main(["install-claude", "--update-skill"])
    assert rc_update == 0
    assert skill_dst.read_text(encoding="utf-8") == bundled_text

    # 5. Symlinked/junction skill directory is NEVER overwritten even with --update-skill
    skill_dst.write_text(custom_text, encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "_is_link_or_reparse",
        lambda p: p == skill_dst.parent,
    )
    capsys.readouterr()
    rc_link = cli.main(["install-claude", "--update-skill"])
    assert rc_link == 0
    out_link = capsys.readouterr().out
    assert "[SKIP] Existing skill preserved" in out_link
    assert skill_dst.read_text(encoding="utf-8") == custom_text



