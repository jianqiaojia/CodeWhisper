"""CodeWhisper V2 management CLI (`codewhisper <subcommand>`).

Subcommands:
  - `start-hub [--no-overlay] [--port PORT] [--background]`
  - `stop-hub`
  - `status`
  - `doctor`
  - `test-speech [--cwd PATH] [--text TEXT] [--coach]`
  - `install-claude [--dry-run]`
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from codewhisper import __version__
from codewhisper.config import (
    CodeWhisperConfig,
    evaluate_workspace_compliance,
    get_config_path,
    get_data_dir,
    get_hub_info_path,
    get_hub_token_path,
    load_config,
    read_hub_info,
    read_hub_token,
)
from codewhisper.models import SpeechProviderKind


def _resolve_hub_url(cfg: CodeWhisperConfig) -> str:
    info = read_hub_info()
    port = cfg.hub.port
    if info and isinstance(info.get("port"), int):
        port = int(info["port"])
    return f"http://127.0.0.1:{port}"


def _cmd_start_hub(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port if args.port is not None else cfg.hub.port
    no_overlay = bool(args.no_overlay)

    if args.background:
        cmd = [sys.executable, "-m", "codewhisper.hub.server", "--port", str(port)]
        if no_overlay:
            cmd.append("--no-overlay")

        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            try:
                resp = httpx.get(f"{base_url}/health", timeout=0.6)
                if resp.status_code == 200 and resp.json().get("status") == "ok":
                    print(f"CodeWhisper Voice Hub started in background (pid={proc.pid}, url={base_url})")
                    return 0
            except Exception:
                continue
        print(f"Warning: Voice Hub process spawned (pid={proc.pid}) but /health did not respond within 8s.")
        return 1

    # Foreground launch
    cmd = [sys.executable, "-m", "codewhisper.hub.server", "--port", str(port)]
    if no_overlay:
        cmd.append("--no-overlay")
    try:
        completed = subprocess.run(cmd, check=False)
        return completed.returncode
    except KeyboardInterrupt:
        return 0


def _cmd_stop_hub(_args: argparse.Namespace) -> int:
    cfg = load_config()
    base_url = _resolve_hub_url(cfg)
    token = read_hub_token()
    if not token:
        print("Voice Hub is not running (no hub.token found).")
        return 0

    try:
        resp = httpx.post(
            f"{base_url}/control/shutdown",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            print(f"Shutdown signal accepted by Voice Hub at {base_url}.")
            return 0
        print(f"Voice Hub returned HTTP {resp.status_code}: {resp.text}")
        return 1
    except httpx.ConnectError:
        print(f"Voice Hub is not reachable at {base_url} (already stopped).")
        return 0
    except Exception as exc:
        print(f"Failed to stop Voice Hub: {exc}")
        return 1


def _cmd_status(_args: argparse.Namespace) -> int:
    cfg = load_config()
    base_url = _resolve_hub_url(cfg)
    token = read_hub_token()
    if not token:
        print(f"Voice Hub: STOPPED (no token at {get_hub_token_path()})")
        return 1

    try:
        resp = httpx.get(
            f"{base_url}/status",
            headers={"Authorization": f"Bearer {token}"},
            timeout=3.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.ConnectError:
        print(f"Voice Hub: STOPPED (not listening on {base_url})")
        return 1
    except Exception as exc:
        print(f"Voice Hub: ERROR ({exc})")
        return 1

    print(f"CodeWhisper Voice Hub v{data.get('version', '?')} - RUNNING")
    print(f"  Endpoint        : {base_url} (pid={data.get('pid')})")
    print(
        f"  Follow-Focus    : {data.get('follow_focus')} | "
        f"Paused (non-VSCode): {data.get('paused_non_vscode')} | "
        f"Paused (hidden Claude): {data.get('paused_hidden_claude', False)}"
    )
    print(
        f"  Companion       : connected={data.get('companion_connected', False)} | "
        f"overlay_suppressed={data.get('overlay_suppressed', False)}"
    )
    print(f"  Muted           : {data.get('muted')} | Queue depth: {data.get('queue_depth', 0)}")
    print(f"  Azure Speech F0 : ready={data.get('azure_ready')} (region={data.get('azure_region') or 'n/a'})")
    print(f"  Foreground      : {data.get('foreground_title') or '(unknown)'}")
    print(f"  Active Session  : {data.get('active_session_id') or '(none)'} (pinned={data.get('pinned_session_id') or 'none'})")

    sessions = data.get("sessions") or []
    print(f"  Sessions ({len(sessions)}):")
    if not sessions:
        print("    (no VS Code windows registered yet)")
    for s in sessions:
        marker = "*" if s.get("session_id") == data.get("active_session_id") else " "
        tab_suffix = f" tab={s.get('tab_label')!r}" if s.get("tab_label") else ""
        print(
            f"   {marker} [{s.get('label')}] id={s.get('session_id')} state={s.get('state')} "
            f"provider={s.get('provider')} voice={s.get('voice_name')}{tab_suffix} cwd={s.get('cwd')}"
        )
    return 0


def _check_agent_maestro(cfg: CodeWhisperConfig) -> tuple[bool, str]:
    base = cfg.summarizer.base_url.rstrip("/")
    # Agent Maestro models endpoint lives at <origin>/api/v1/lm/chatModels
    if "/api/anthropic" in base:
        models_url = base.split("/api/anthropic", 1)[0] + "/api/v1/lm/chatModels"
    else:
        models_url = base + "/v1/models"
    try:
        resp = httpx.get(models_url, timeout=2.0)
        if resp.status_code == 200:
            payload = resp.json()
            count = len(payload) if isinstance(payload, list) else len(payload.get("data", [])) if isinstance(payload, dict) else 0
            return True, f"reachable at {models_url} ({count} models)"
        return False, f"HTTP {resp.status_code} at {models_url}"
    except Exception as exc:
        return False, f"unreachable at {models_url} ({exc})"


def _check_azure_speech_readiness(cfg: CodeWhisperConfig) -> tuple[bool, str]:
    """Check Azure Speech F0 config/key availability without ever printing secret keys."""
    has_env_key = bool(os.environ.get("AZURE_SPEECH_KEY"))
    if has_env_key:
        return True, f"AZURE_SPEECH_KEY env set (region={cfg.azure.region}, key redacted)"

    if not cfg.azure.account_name or not cfg.azure.resource_group:
        return (
            False,
            "azure.account_name or azure.resource_group not configured in ~/.codewhisper/config.json",
        )

    az_bin = shutil.which("az") or shutil.which("az.cmd")
    if not az_bin:
        return False, "Azure CLI (`az`) not found in PATH and AZURE_SPEECH_KEY env not set"

    env = os.environ.copy()
    if cfg.azure.azure_config_dir:
        expanded = os.path.expandvars(os.path.expanduser(cfg.azure.azure_config_dir))
        if not Path(expanded).exists():
            return False, f"azure_config_dir does not exist: {expanded}"
        env["AZURE_CONFIG_DIR"] = expanded

    cmd = [
        az_bin,
        "cognitiveservices",
        "account",
        "show",
        "--name",
        cfg.azure.account_name,
        "--resource-group",
        cfg.azure.resource_group,
        "--query",
        "{sku:sku.name, location:location, state:properties.provisioningState}",
        "-o",
        "json",
    ]
    if cfg.azure.subscription_id:
        cmd.extend(["--subscription", cfg.azure.subscription_id])

    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            info = json.loads(proc.stdout)
            return (
                True,
                f"account={cfg.azure.account_name} sku={info.get('sku')} "
                f"location={info.get('location')} state={info.get('state')} (keys never printed)",
            )
        err_line = (proc.stderr or proc.stdout or "az command failed").strip().splitlines()[-1]
        return False, f"az account show failed: {err_line}"
    except Exception as exc:
        return False, f"az probe error: {exc}"


def _cmd_doctor(_args: argparse.Namespace) -> int:
    print(f"CodeWhisper V2 Doctor (v{__version__})")
    print("=" * 60)

    # 1. Python & Platform
    print(f"[INFO] Python       : {sys.version.split()[0]} ({sys.executable})")
    print(f"[INFO] Platform     : {platform.platform()}")
    print(f"[INFO] Data Dir     : {get_data_dir()}")

    # 2. Installed dependencies
    required_mods = [
        ("mcp", "mcp"),
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("httpx", "httpx"),
        ("pydantic", "pydantic"),
        ("numpy", "numpy"),
        ("sounddevice", "sounddevice"),
        ("pyttsx3", "pyttsx3"),
        ("azure.cognitiveservices.speech", "azure-cognitiveservices-speech"),
    ]
    missing: list[str] = []
    for mod_name, pkg_name in required_mods:
        if importlib.util.find_spec(mod_name) is None:
            missing.append(pkg_name)
    if missing:
        print(f"[FAIL] Dependencies : missing {', '.join(missing)}")
    else:
        print(f"[PASS] Dependencies : all {len(required_mods)} core packages importable")

    # 3. Audio devices (local / RDP Remote Audio)
    try:
        from codewhisper.speech.audio_io import AudioDeviceManager

        audio_mgr = AudioDeviceManager()
        devs = audio_mgr.list_devices()
        if devs.get("ok"):
            ins = devs.get("inputs", [])
            outs = devs.get("outputs", [])
            in_names = ", ".join(d["name"] for d in ins[:3]) or "(none)"
            out_names = ", ".join(d["name"] for d in outs[:3]) or "(none)"
            status_tag = "PASS" if (ins and outs) else "WARN"
            print(f"[{status_tag}] Audio Input  : {len(ins)} device(s) - {in_names}")
            print(f"[{status_tag}] Audio Output : {len(outs)} device(s) - {out_names}")
        else:
            print(f"[WARN] Audio I/O    : {devs.get('error', 'unavailable')}")
    except Exception as exc:
        print(f"[WARN] Audio I/O    : probe error ({exc})")

    # 4. Config file & SFI Compliance for current cwd
    cfg_path = get_config_path()
    cfg = load_config()
    if cfg_path.exists():
        print(f"[PASS] Config       : {cfg_path}")
    else:
        print(f"[WARN] Config       : {cfg_path} does not exist yet (using defaults; copy config.example.json)")

    cwd = os.getcwd()
    decision = evaluate_workspace_compliance(cwd, cfg.compliance)
    comp_tag = "PASS" if decision.allowed_personal_azure else "INFO"
    print(f"[{comp_tag}] Compliance   : cwd={cwd}")
    print(f"                      provider={decision.provider.value} | {decision.reason}")

    # 5. Azure Speech F0 readiness (never prints key!)
    az_ok, az_msg = _check_azure_speech_readiness(cfg)
    print(f"[{'PASS' if az_ok else 'WARN'}] Azure Speech : {az_msg}")

    # 6. Agent Maestro reachability
    am_ok, am_msg = _check_agent_maestro(cfg)
    print(f"[{'PASS' if am_ok else 'WARN'}] AgentMaestro : {am_msg}")

    # 7. Hub health
    base_url = _resolve_hub_url(cfg)
    hub_info_exists = get_hub_info_path().exists()
    hub_token_exists = get_hub_token_path().exists()
    try:
        resp = httpx.get(f"{base_url}/health", timeout=1.0)
        if resp.status_code == 200 and resp.json().get("status") == "ok":
            print(
                f"[PASS] Voice Hub    : healthy at {base_url} "
                f"(hub.json={hub_info_exists}, hub.token={hub_token_exists})"
            )
        else:
            print(f"[WARN] Voice Hub    : unexpected HTTP {resp.status_code} at {base_url}")
    except Exception:
        print(
            f"[INFO] Voice Hub    : not currently running at {base_url} "
            f"(will auto-launch on first MCP tool call or run `codewhisper start-hub`)"
        )

    print("=" * 60)
    return 0 if not missing else 1


async def _run_test_speech(cwd: str, text: str, coach: bool) -> int:
    cfg = load_config()
    decision = evaluate_workspace_compliance(cwd, cfg.compliance)
    print(f"Workspace  : {cwd}")
    print(f"Compliance : provider={decision.provider.value} ({decision.reason})")

    if decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0:
        from codewhisper.speech.azure_speech import AzureSpeechProvider

        provider = AzureSpeechProvider(cfg.azure)
        await provider.warm_up()
        if not provider.is_ready():
            print("Azure Speech F0 provider is not ready (check config / `az login`).")
            return 1
    else:
        from codewhisper.speech.local_fallback import LocalFallbackProvider

        provider = LocalFallbackProvider()
        await provider.warm_up()
        print("Note: Workspace routed to local_fallback per SFI guard; testing local provider.")

    voice = cfg.azure.coach_voice if coach else cfg.azure.default_voice
    print(f"Synthesizing ({provider.name}, voice={voice}): {text!r}")
    t0 = time.perf_counter()
    wav_bytes = await provider.synthesize_wav(text, voice=voice)
    tts_ms = (time.perf_counter() - t0) * 1000.0
    print(f"TTS output : {len(wav_bytes)} bytes WAV in {tts_ms:.0f} ms")

    if not wav_bytes:
        print("TTS returned empty WAV bytes.")
        return 1

    lang = "en-US" if coach else "auto"
    print(f"Recognizing WAV in-memory (language={lang}, coach_mode={coach})...")
    t1 = time.perf_counter()
    result = await provider.recognize_wav(wav_bytes, language=lang, coach_mode=coach)
    stt_ms = (time.perf_counter() - t1) * 1000.0

    print(f"STT status : {result.status} ({stt_ms:.0f} ms, provider={result.provider})")
    print(f"Transcript : {result.text!r}")
    print(f"Language   : {result.detected_language or '(n/a)'}")
    if result.error:
        print(f"Error      : {result.error}")
    if result.pronunciation is not None:
        p = result.pronunciation
        print(
            f"Pronunciation: overall={p.pronunciation:.1f}, accuracy={p.accuracy:.1f}, "
            f"fluency={p.fluency:.1f}, completeness={p.completeness:.1f}, "
            f"prosody={p.prosody if p.prosody is not None else 'n/a'}, "
            f"flagged={p.flagged_words}"
        )

    return 0 if result.status in ("ok", "unsupported") else 1


def _cmd_test_speech(args: argparse.Namespace) -> int:
    cwd = args.cwd or os.getcwd()
    text = args.text or (
        "Hello! The voice pipeline is working smoothly with pronunciation assessment."
        if args.coach
        else "Hello! CodeWhisper V2 voice hub round trip test succeeded."
    )
    return asyncio.run(_run_test_speech(cwd=cwd, text=text, coach=bool(args.coach)))


def _resolve_script_command(script_name: str, fallback_module: str) -> tuple[str, list[str]]:
    """Find installed console-script executable inside active venv, else fall back to `python -m`."""
    scripts_dir = Path(sys.executable).parent
    candidates = [
        scripts_dir / f"{script_name}.exe",
        scripts_dir / script_name,
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand), []
    found = shutil.which(script_name)
    if found:
        return found, []
    return sys.executable, ["-m", fallback_module]


def _backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.{stamp}.bak")
    shutil.copy2(path, backup)
    return backup


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _merge_hook_entries(
    existing_groups: list[dict[str, Any]],
    command_str: str,
    marker_substring: str | tuple[str, ...] = ("codewhisper-hook", "codewhisper.hooks.runner"),
) -> list[dict[str, Any]]:
    """Idempotently ensure a Claude Code hook entry matching `marker_substring` is present.

    Deep-copies all group dicts/lists so callers (including `--dry-run`) never mutate the input.
    """
    markers = (marker_substring,) if isinstance(marker_substring, str) else tuple(marker_substring)
    new_hook = {
        "type": "command",
        "command": command_str,
        "timeout": 5,
    }
    updated = [copy.deepcopy(g) for g in existing_groups if isinstance(g, dict)]
    for group in updated:
        hooks_list = group.get("hooks")
        if not isinstance(hooks_list, list):
            continue
        for idx, hook in enumerate(hooks_list):
            if isinstance(hook, dict):
                cmd_val = str(hook.get("command", ""))
                if any(m in cmd_val for m in markers):
                    hooks_list[idx] = new_hook
                    return updated

    updated.append({"hooks": [new_hook]})
    return updated


def _cmd_install_claude(args: argparse.Namespace) -> int:
    home = Path.home()
    claude_json_path = home / ".claude.json"
    claude_settings_path = home / ".claude" / "settings.json"

    mcp_cmd, mcp_args = _resolve_script_command("codewhisper-mcp", "codewhisper.mcp_bridge.server")
    hook_cmd, hook_prefix_args = _resolve_script_command("codewhisper-hook", "codewhisper.hooks.runner")

    def _quote_cmd(exe: str, extra: list[str]) -> str:
        # Normalize to forward slashes so hook commands work cleanly in both
        # Git Bash (/usr/bin/bash -c) and Windows cmd.exe /c without backslash stripping.
        # Double-quote whenever spaces or shell metacharacters are present (e.g. Program Files (x86)).
        exe_norm = exe.replace("\\", "/")
        needs_quote = any(ch in exe_norm for ch in (" ", "&", "(", ")", "^", ";", "$", "'"))
        parts = [f'"{exe_norm}"' if needs_quote else exe_norm] + extra
        return " ".join(parts)

    stop_hook_cmd = _quote_cmd(hook_cmd, [*hook_prefix_args, "stop"])
    notify_hook_cmd = _quote_cmd(hook_cmd, [*hook_prefix_args, "notify"])

    # 1. Prepare ~/.claude.json merge (mcpServers.codewhisper)
    claude_json = _load_json_dict(claude_json_path)
    mcp_servers = claude_json.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        claude_json["mcpServers"] = mcp_servers

    mcp_entry: dict[str, Any] = {
        "type": "stdio",
        "command": mcp_cmd,
        "args": mcp_args,
    }
    mcp_servers["codewhisper"] = mcp_entry

    # 2. Prepare ~/.claude/settings.json merge (env, permissions, hooks)
    settings = _load_json_dict(claude_settings_path)

    env_map = settings.get("env")
    if not isinstance(env_map, dict):
        env_map = {}
        settings["env"] = env_map
    raw_timeout = env_map.get("MCP_TOOL_TIMEOUT")
    current_timeout_ms: int | None = None
    if raw_timeout is not None:
        try:
            current_timeout_ms = int(str(raw_timeout).strip())
        except (TypeError, ValueError):
            current_timeout_ms = None
    if current_timeout_ms is None or current_timeout_ms < 300000:
        env_map["MCP_TOOL_TIMEOUT"] = "300000"

    perms = settings.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
        settings["permissions"] = perms
    allow_list = perms.get("allow")
    if not isinstance(allow_list, list):
        allow_list = []
        perms["allow"] = allow_list

    required_perms = [
        "mcp__codewhisper__voice_converse",
        "mcp__codewhisper__voice_speak",
        "mcp__codewhisper__voice_status",
        "mcp__codewhisper__voice_switch",
        "mcp__codewhisper__voice_end",
    ]
    for perm in required_perms:
        if perm not in allow_list:
            allow_list.append(perm)

    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        settings["hooks"] = hooks

    stop_groups = hooks.get("Stop") if isinstance(hooks.get("Stop"), list) else []
    notify_groups = hooks.get("Notification") if isinstance(hooks.get("Notification"), list) else []
    hook_markers = ("codewhisper-hook", "codewhisper.hooks.runner")
    hooks["Stop"] = _merge_hook_entries(stop_groups, stop_hook_cmd, hook_markers)
    hooks["Notification"] = _merge_hook_entries(notify_groups, notify_hook_cmd, hook_markers)

    if args.dry_run:
        print("=== DRY RUN: no files modified ===")
        print(f"\n[Target 1] {claude_json_path} -> mcpServers.codewhisper:")
        print(json.dumps({"codewhisper": mcp_entry}, indent=2))
        print(f"\n[Target 2] {claude_settings_path} -> merged fragments:")
        print(
            json.dumps(
                {
                    "env": {"MCP_TOOL_TIMEOUT": env_map["MCP_TOOL_TIMEOUT"]},
                    "permissions": {"allow_added": required_perms},
                    "hooks": {
                        "Stop": hooks["Stop"],
                        "Notification": hooks["Notification"],
                    },
                },
                indent=2,
            )
        )
        return 0

    claude_json_path.parent.mkdir(parents=True, exist_ok=True)
    claude_settings_path.parent.mkdir(parents=True, exist_ok=True)

    bak1 = _backup_file(claude_json_path)
    bak2 = _backup_file(claude_settings_path)

    claude_json_path.write_text(json.dumps(claude_json, indent=2) + "\n", encoding="utf-8")
    claude_settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    print(f"Updated {claude_json_path}" + (f" (backup: {bak1})" if bak1 else ""))
    print(f"Updated {claude_settings_path}" + (f" (backup: {bak2})" if bak2 else ""))
    print("Restart VS Code Claude Code windows to load the `codewhisper` MCP server and hooks.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codewhisper",
        description="CodeWhisper V2 - Single-Hub multi-window voice companion for VS Code Claude Code.",
    )
    parser.add_argument("--version", action="version", version=f"codewhisper {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start-hub", help="Start the local Voice Hub (foreground or --background).")
    p_start.add_argument("--no-overlay", action="store_true", help="Disable the floating tkinter overlay window.")
    p_start.add_argument("--port", type=int, default=None, help="Override Hub localhost port.")
    p_start.add_argument("--background", action="store_true", help="Launch Hub detached in the background.")
    p_start.set_defaults(func=_cmd_start_hub)

    p_stop = sub.add_parser("stop-hub", help="Gracefully shut down the running Voice Hub.")
    p_stop.set_defaults(func=_cmd_stop_hub)

    p_status = sub.add_parser("status", help="Show Voice Hub and multi-window VS Code session status.")
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run diagnostics for Python, audio, compliance, Azure F0, Maestro, and Hub.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_test = sub.add_parser(
        "test-speech",
        help="Run a live TTS -> in-memory WAV -> STT (+ optional Pronunciation Assessment) round-trip.",
    )
    p_test.add_argument("--cwd", type=str, default=None, help="Workspace path to test SFI compliance & speech routing.")
    p_test.add_argument("--text", type=str, default=None, help="Custom sentence to synthesize and recognize.")
    p_test.add_argument("--coach", action="store_true", help="Enable en-US Pronunciation Assessment scoring.")
    p_test.set_defaults(func=_cmd_test_speech)

    p_install = sub.add_parser(
        "install-claude",
        help="Safely merge CodeWhisper MCP server, hooks, and permissions into ~/.claude.json and ~/.claude/settings.json.",
    )
    p_install.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    p_install.set_defaults(func=_cmd_install_claude)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
