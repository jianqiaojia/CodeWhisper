"""Live end-to-end integration tests for CodeWhisper V2 (opt-in via CODEWHISPER_LIVE_TESTS=1)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from codewhisper.config import get_config_path, load_config
from codewhisper.hub.summarizer import SpokenSummarizer
from codewhisper.speech.azure_speech import AzureSpeechProvider

LIVE = os.environ.get("CODEWHISPER_LIVE_TESTS") == "1"
pytestmark = pytest.mark.skipif(not LIVE, reason="Set CODEWHISPER_LIVE_TESTS=1 to run live Azure/AgentMaestro/Hub E2E")


@pytest.mark.asyncio
async def test_live_agent_maestro_summarizer():
    cfg = load_config()
    os.environ.setdefault("ANTHROPIC_AUTH_TOKEN", "your-anthropic-auth-token")
    summ = SpokenSummarizer(cfg.summarizer)
    sample = (
        "## Fix Applied in C:\\repo\\auth_middleware.py\n\n"
        "I traced the 500 error in the login endpoint to an unhandled null JWT claim:\n"
        "```python\n"
        "def verify_token(token: str | None) -> dict:\n"
        "    if not token:\n"
        "        raise HTTPException(status_code=401, detail='Missing token')\n"
        "    return jwt.decode(token, SECRET, algorithms=['HS256'])\n"
        "```\n\n"
        "All 14 unit tests in https://github.com/example/repo/pull/42 now pass. "
        "Should I push this commit and open a PR for your team?"
    )
    summary = await summ.summarize(sample)
    assert len(summary) > 15
    assert "```" not in summary
    assert "https://" not in summary
    assert "C:\\repo" not in summary


@pytest.mark.asyncio
async def test_live_azure_speech_f0_and_hub_mcp_hook_e2e(tmp_path: Path):
    src_cfg_path = get_config_path()
    isolated_data_dir = tmp_path / "codewhisper_data"
    isolated_data_dir.mkdir(parents=True, exist_ok=True)
    isolated_cfg_path = isolated_data_dir / "config.json"
    if src_cfg_path.is_file():
        shutil.copy2(src_cfg_path, isolated_cfg_path)

    cfg = load_config(isolated_cfg_path if isolated_cfg_path.is_file() else None)
    # 1. Azure AI Speech F0 TTS -> WAV -> AutoDetect STT + Coach Pronunciation Assessment
    az = AzureSpeechProvider(cfg.azure)
    await az.warm_up()
    assert az.is_ready(), "Azure Speech F0 provider did not warm up"

    wav = await az.synthesize_wav(
        "Can you check why the login API returned a 500 error yesterday?",
        voice=cfg.azure.coach_voice,
    )
    assert len(wav) > 4000

    rec_auto = await az.recognize_wav(wav, language="auto", coach_mode=False)
    assert rec_auto.status == "ok"
    assert "500" in rec_auto.text

    rec_coach = await az.recognize_wav(wav, language="en-US", coach_mode=True)
    assert rec_coach.status == "ok"
    assert rec_coach.pronunciation is not None
    assert rec_coach.pronunciation.accuracy > 50

    # Prepare an isolated personal workspace and a synthetic corporate git repo inside tmp_path
    personal_ws = tmp_path / "personal_workspace"
    personal_ws.mkdir(parents=True, exist_ok=True)
    corp_ws = tmp_path / "corp_repo"
    (corp_ws / ".git").mkdir(parents=True, exist_ok=True)
    (corp_ws / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://dev.azure.com/microsoft/SyntheticOrg/_git/repo\n',
        encoding="utf-8",
    )

    # Ensure isolated config allows `personal_ws` (and `tmp_path`) while corporate git remote still blocks `corp_ws`.
    # Disable follow_focus by default in the isolated test Hub so Win32 FocusWatcher polling
    # whatever desktop window is active during pytest cannot pause `/converse`.
    cfg_data: dict = json.loads(isolated_cfg_path.read_text(encoding="utf-8")) if isolated_cfg_path.is_file() else {}
    hub_data = cfg_data.setdefault("hub", {})
    hub_data["follow_focus"] = False
    compliance_data = cfg_data.setdefault("compliance", {})
    allowed_paths = list(compliance_data.get("personal_azure_allowed_paths") or [])
    if str(personal_ws) not in allowed_paths:
        allowed_paths.append(str(personal_ws))
    compliance_data["personal_azure_allowed_paths"] = allowed_paths
    compliance_data["block_corporate_git_remotes"] = True
    isolated_cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

    # 2. Live singleton Hub + Security + Multi-Window SFI Compliance + MCP stdio + Stop Hook
    port = 18765
    base = f"http://127.0.0.1:{port}"
    venv_scripts = Path(sys.executable).parent
    hub_exe = str(venv_scripts / "codewhisper-hub.exe")
    mcp_exe = str(venv_scripts / "codewhisper-mcp.exe")
    hook_exe = str(venv_scripts / "codewhisper-hook.exe")

    env = dict(os.environ)
    env["CODEWHISPER_DATA_DIR"] = str(isolated_data_dir)
    env["CODEWHISPER_CONFIG"] = str(isolated_cfg_path)
    env["CODEWHISPER_NO_OVERLAY"] = "1"
    env["CODEWHISPER_HUB_PORT"] = str(port)
    env.setdefault("ANTHROPIC_AUTH_TOKEN", "your-anthropic-auth-token")

    hub_proc = subprocess.Popen(
        [hub_exe, "--port", str(port), "--no-overlay"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        async with httpx.AsyncClient() as cli:
            healthy = False
            for _ in range(50):
                try:
                    r = await cli.get(f"{base}/health", timeout=0.5)
                    if r.status_code == 200:
                        healthy = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            assert healthy, "Voice Hub did not become healthy"

            tok_path = isolated_data_dir / "hub.token"
            assert tok_path.is_file(), "Isolated hub.token was not created"
            tok = tok_path.read_text(encoding="utf-8").strip()
            assert tok
            hdr = {"Authorization": f"Bearer {tok}"}

            # Security checks
            assert (await cli.get(f"{base}/status")).status_code == 401
            assert (
                await cli.get(f"{base}/status", headers={**hdr, "Origin": "https://evil.example"})
            ).status_code == 403

            # Multi-window registration: 1 personal + 1 synthetic corporate git remote repo
            r1 = await cli.post(
                f"{base}/sessions/register",
                headers=hdr,
                json={"session_id": "win-personal", "cwd": str(personal_ws)},
            )
            r2 = await cli.post(
                f"{base}/sessions/register",
                headers=hdr,
                json={"session_id": "win-corp", "cwd": str(corp_ws)},
            )
            s1, s2 = r1.json(), r2.json()
            assert s1["provider"] == "azure_personal_f0"
            assert s2["provider"] == "local_fallback"
            assert s1["voice_name"] != s2["voice_name"]

            # Pin personal session & exercise live Azure F0 /converse
            await cli.post(f"{base}/control/focus", headers=hdr, json={"target": "win-personal"})
            conv = await cli.post(
                f"{base}/converse",
                headers=hdr,
                json={
                    "session_id": "win-personal",
                    "cwd": str(personal_ws),
                    "say": "Ready for your question.",
                    "expect_reply": True,
                    "language": "en-US",
                    "coach_mode": True,
                    "test_audio_wav_b64": base64.b64encode(wav).decode("ascii"),
                },
                timeout=30.0,
            )
            cj = conv.json()
            assert cj["status"] == "ok"
            assert "500" in cj["transcript"]
            assert cj["pronunciation"] is not None

            # Live /control/vscode-focus companion round-trip (visible vs covered Claude tab)
            await cli.post(f"{base}/control/follow-focus", headers=hdr, json={"enabled": True})
            vf_vis = await cli.post(
                f"{base}/control/vscode-focus",
                headers=hdr,
                json={
                    "window_id": "live-e2e-win",
                    "workspace_path": str(personal_ws),
                    "workspace_name": personal_ws.name,
                    "window_focused": True,
                    "has_claude_tabs": True,
                    "claude_visible": True,
                    "active_claude_tab_label": "claude-live",
                    "visible_claude_tabs": ["claude-live"],
                    "all_claude_tab_labels": ["claude-live"],
                    "overlay_suppressed": True,
                },
            )
            assert vf_vis.status_code == 200
            vf_vis_j = vf_vis.json()
            assert vf_vis_j["companion_connected"] is True
            assert vf_vis_j["paused_hidden_claude"] is False

            vf_hid = await cli.post(
                f"{base}/control/vscode-focus",
                headers=hdr,
                json={
                    "window_id": "live-e2e-win",
                    "workspace_path": str(personal_ws),
                    "workspace_name": personal_ws.name,
                    "window_focused": True,
                    "has_claude_tabs": True,
                    "claude_visible": False,
                    "active_claude_tab_label": "claude-live",
                    "visible_claude_tabs": [],
                    "all_claude_tab_labels": ["claude-live"],
                    "overlay_suppressed": True,
                },
            )
            assert vf_hid.status_code == 200
            vf_hid_j = vf_hid.json()
            assert vf_hid_j["companion_connected"] is True
            assert vf_hid_j["paused_hidden_claude"] is True
            await cli.post(f"{base}/control/follow-focus", headers=hdr, json={"enabled": False})

            # Real stdio MCP client handshake against `codewhisper-mcp.exe`
            server_params = StdioServerParameters(
                command=mcp_exe,
                args=[],
                env=env,
                cwd=str(personal_ws),
            )
            async with stdio_client(server_params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools_res = await session.list_tools()
                    tool_names = {t.name for t in tools_res.tools}
                    assert {"voice_converse", "voice_speak", "voice_status", "voice_switch", "voice_end"} <= tool_names
                    st = await session.call_tool("voice_status", {})
                    assert st.content and "win-personal" in str(st.content)

            # Real Stop hook CLI execution via stdin (must exit 0, empty stdout, fast)
            hook_in = json.dumps(
                {
                    "session_id": "win-personal",
                    "cwd": str(personal_ws),
                    "last_assistant_message": "All tests passed cleanly.",
                }
            )
            t0 = time.perf_counter()
            hr = subprocess.run(
                [hook_exe, "stop"],
                input=hook_in,
                text=True,
                capture_output=True,
                timeout=5,
                env=env,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            assert hr.returncode == 0
            assert hr.stdout == ""
            assert elapsed_ms < 2000

            await cli.post(f"{base}/control/shutdown", headers=hdr)
    finally:
        try:
            hub_proc.wait(timeout=5)
        except Exception:
            hub_proc.terminate()
