"""FastAPI security and endpoint integration tests for CodeWhisper Voice Hub."""

from __future__ import annotations

import asyncio
import base64
import ctypes
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codewhisper import __version__
from codewhisper.config import AudioSettings, CodeWhisperConfig, ComplianceSettings, HubSettings, SummarizerSettings
from codewhisper.hub import server as hub_server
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
        compliance=ComplianceSettings(
            personal_azure_allowed_paths=[r"C:\Personal\CodeWhisper", r"C:\Personal\F"],
            block_corporate_git_remotes=False,
        ),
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
