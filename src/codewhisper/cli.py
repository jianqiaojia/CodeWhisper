"""CodeWhisper V2 management CLI (`codewhisper <subcommand>`).

Subcommands:
  - `start-hub [--no-overlay] [--port PORT] [--background]`
  - `stop-hub`
  - `status`
  - `doctor`
  - `test-speech [--cwd PATH] [--text TEXT] [--coach]`
  - `set-voice [TARGET] [--style STYLE] [--role ROLE] [--rate RATE] [--list]`
  - `audition [--voices VOICES]`
  - `install-claude [--dry-run] [--update-skill]`
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from codewhisper import __version__
from codewhisper.config import (
    DEFAULT_VOICE_PRESETS,
    CodeWhisperConfig,
    VoicePreset,
    evaluate_workspace_compliance,
    get_config_path,
    get_data_dir,
    get_hub_info_path,
    get_hub_token_path,
    load_config,
    persist_voice_settings,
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
    if data.get("current_voice"):
        cur_label = data.get("current_voice_label") or data.get("current_voice")
        print(f"  Active Voice    : {cur_label} ({data.get('current_voice')})")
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

    # 4. Config file & speech provider for current cwd
    cfg_path = get_config_path()
    cfg = load_config()
    if cfg_path.exists():
        print(f"[PASS] Config       : {cfg_path}")
    else:
        print(f"[WARN] Config       : {cfg_path} does not exist yet (using defaults; copy config.example.json)")

    cwd = os.getcwd()
    decision = evaluate_workspace_compliance(cwd, cfg.compliance)
    print(f"[PASS] Provider     : {decision.provider.value} (all workspaces allowed)")
    print(f"                      cwd={cwd}")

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
    print(f"Provider   : {decision.provider.value} ({decision.reason})")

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
        print("Note: Testing local fallback speech provider.")

    try:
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
    finally:
        aclose = getattr(provider, "aclose", None)
        if callable(aclose):
            await aclose()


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


def _bundled_voice_skill_path() -> Path:
    return Path(__file__).resolve().parents[2] / "skills" / "voice" / "SKILL.md"


def _is_link_or_reparse(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows directory junction/reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(str(path)):
                return True
        except OSError:
            pass
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
            return True
    except OSError:
        pass
    return False


def _resolve_presets(cfg: CodeWhisperConfig) -> list[VoicePreset]:
    presets = list(cfg.azure.voice_presets or [])
    if not presets:
        presets = [VoicePreset(**p) for p in DEFAULT_VOICE_PRESETS]
    return presets


def _write_or_update_voice_config(
    cfg_path: Path,
    *,
    voice: str,
    style: str,
    role: str,
    rate: str,
) -> bool:
    """Persist voice settings into `cfg_path`, creating a minimal config file if missing."""
    if cfg_path.exists():
        return persist_voice_settings(
            voice=voice,
            style=style,
            role=role,
            rate=rate,
            path=cfg_path,
        )
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "azure": {
            "default_voice": voice,
            "voice_style": style,
            "voice_role": role,
            "speech_rate": rate,
        }
    }
    tmp_path = cfg_path.parent / f".{cfg_path.name}.{secrets.token_hex(6)}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, cfg_path)
        return True
    except OSError:
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _notify_running_hub_voice(
    cfg: CodeWhisperConfig,
    *,
    preset_id: str | None,
    voice: str | None,
    style: str,
    role: str,
    rate: str,
) -> tuple[bool, str]:
    """If the local Voice Hub is running and healthy, apply the voice switch live via POST /control/voice."""
    token = read_hub_token()
    if not token:
        return False, "Hub not running (no hub.token)"
    base_url = _resolve_hub_url(cfg)
    try:
        health = httpx.get(f"{base_url}/health", timeout=0.8)
        if health.status_code != 200 or health.json().get("status") != "ok":
            return False, f"Hub health returned HTTP {health.status_code}"
    except Exception:
        return False, f"Hub not reachable at {base_url}"

    payload: dict[str, Any] = {
        "cycle": False,
        "preset_id": preset_id,
        "voice": None if preset_id else voice,
        "style": style,
        "role": role,
        "rate": rate,
        "persist": False,
    }
    try:
        resp = httpx.post(
            f"{base_url}/control/voice",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=2.5,
        )
        if resp.status_code == 200:
            return True, f"applied live on Hub ({base_url})"
        if resp.status_code == 400 and preset_id and voice:
            # Config may have gained a custom preset after Hub startup; fall back to resolved voice ShortName.
            fallback_payload = {
                "cycle": False,
                "preset_id": None,
                "voice": voice,
                "style": style,
                "role": role,
                "rate": rate,
                "persist": False,
            }
            resp2 = httpx.post(
                f"{base_url}/control/voice",
                headers={"Authorization": f"Bearer {token}"},
                json=fallback_payload,
                timeout=2.5,
            )
            if resp2.status_code == 200:
                return True, f"applied live on Hub ({base_url})"
        return False, f"Hub /control/voice returned HTTP {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, f"failed to notify Hub ({exc})"


def _cmd_set_voice(args: argparse.Namespace) -> int:
    cfg = load_config()
    presets = _resolve_presets(cfg)

    if args.list or not args.target:
        cur_voice = cfg.azure.default_voice
        cur_style = cfg.azure.voice_style
        cur_role = cfg.azure.voice_role
        cur_rate = cfg.azure.speech_rate
        print(
            f"Current voice : {cur_voice} "
            f"(style={cur_style or '(none)'}, role={cur_role or '(none)'}, "
            f"rate={cur_rate or '+0%'}, format={cfg.azure.tts_output_format})"
        )
        print("Configured presets:")
        for preset in presets:
            marker = (
                "*"
                if (
                    preset.voice.strip().lower() == cur_voice.strip().lower()
                    and preset.style.strip().lower() == cur_style.strip().lower()
                    and preset.role.strip().lower() == cur_role.strip().lower()
                )
                else " "
            )
            extras = []
            if preset.style:
                extras.append(f"style={preset.style}")
            if preset.role:
                extras.append(f"role={preset.role}")
            if preset.rate:
                extras.append(f"rate={preset.rate}")
            extra_str = f" [{', '.join(extras)}]" if extras else ""
            print(f"  {marker} {preset.id:<12} {preset.label} -> {preset.voice}{extra_str}")
        if not args.list and not args.target:
            print("\nTip: run `codewhisper set-voice <preset_id|AzureVoiceShortName>` to switch.")
        return 0

    raw_target = args.target.strip()
    if not raw_target:
        print("Error: target voice or preset id must not be empty.")
        return 1
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in "<>\"'&" for ch in raw_target):
        print(f"Error: invalid characters in voice target: {raw_target!r}")
        return 1

    matched_preset: VoicePreset | None = None
    target_lower = raw_target.lower()
    for p in presets:
        if p.id.strip().lower() == target_lower:
            matched_preset = p
            break

    if matched_preset is not None:
        new_voice = matched_preset.voice.strip()
        new_style = matched_preset.style.strip() if args.style is None else args.style.strip()
        new_role = matched_preset.role.strip() if args.role is None else args.role.strip()
        new_rate = (matched_preset.rate or "+5%").strip() if args.rate is None else args.rate.strip()
        preset_id: str | None = matched_preset.id
        display_label = matched_preset.label
    else:
        new_voice = raw_target
        new_style = "" if args.style is None else args.style.strip()
        new_role = "" if args.role is None else args.role.strip()
        new_rate = (cfg.azure.speech_rate or "+5%").strip() if args.rate is None else args.rate.strip()
        preset_id = None
        display_label = new_voice

    for field_name, field_val in (("style", new_style), ("role", new_role), ("rate", new_rate)):
        if any(ord(ch) < 32 or ord(ch) == 127 or ch in "<>\"'&" for ch in field_val):
            print(f"Error: invalid characters in --{field_name}: {field_val!r}")
            return 1

    cfg_path = get_config_path()
    persisted = _write_or_update_voice_config(
        cfg_path,
        voice=new_voice,
        style=new_style,
        role=new_role,
        rate=new_rate,
    )
    if not persisted:
        print(f"Error: failed to update {cfg_path}")
        return 1

    live_ok, live_msg = _notify_running_hub_voice(
        cfg,
        preset_id=preset_id,
        voice=new_voice,
        style=new_style,
        role=new_role,
        rate=new_rate,
    )

    print(f"Voice set to  : {display_label} ({new_voice})")
    print(f"  style={new_style or '(none)'} | role={new_role or '(none)'} | rate={new_rate or '+0%'}")
    print(f"  Config saved: {cfg_path}")
    print(f"  Live Hub    : {'OK - ' if live_ok else 'Skipped - '}{live_msg}")
    return 0


def _audition_sample_text(voice: str) -> str:
    lower = (voice or "").strip().lower()
    if lower.startswith("zh-"):
        return "你好，这是 24kHz 高清语音试听。所有测试都通过了，可以直接开始语音对话。"
    if lower.startswith("en-in"):
        return "Hello! All unit tests are green. Let's review the deployment plan together."
    return "Hello! All unit tests are passing. Ready to review the next pull request."


async def _run_audition(voices_arg: str | None) -> int:
    from codewhisper.speech.audio_io import AudioDeviceManager
    from codewhisper.speech.azure_speech import AzureSpeechProvider

    cfg = load_config()
    items: list[tuple[str, str, str, str, str]] = []  # (label, voice, style, role, rate)
    if voices_arg and voices_arg.strip():
        for raw in voices_arg.split(","):
            v = raw.strip()
            if v:
                items.append((v, v, "", "", cfg.azure.speech_rate or "+5%"))
    else:
        for p in _resolve_presets(cfg):
            items.append((f"{p.id}: {p.label}", p.voice, p.style, p.role, p.rate or "+5%"))

    if not items:
        print("No voices specified to audition.")
        return 1

    provider = AzureSpeechProvider(cfg.azure)
    await provider.warm_up()
    if not provider.is_ready():
        print("Azure Speech provider is not ready (check ~/.codewhisper/config.json or AZURE_SPEECH_KEY).")
        return 1

    audio = AudioDeviceManager()
    orig_style = cfg.azure.voice_style
    orig_role = cfg.azure.voice_role
    orig_rate = cfg.azure.speech_rate
    try:
        print(f"Auditioning {len(items)} voice(s) at format={cfg.azure.tts_output_format}:")
        for idx, (label, voice, style, role, rate) in enumerate(items, start=1):
            cfg.azure.voice_style = style
            cfg.azure.voice_role = role
            cfg.azure.speech_rate = rate
            sample = _audition_sample_text(voice)
            print(f"\n[{idx}/{len(items)}] {label} ({voice})")
            t0 = time.perf_counter()
            try:
                wav = await provider.synthesize_wav(sample, voice=voice)
            except Exception as exc:
                print(f"  [ERROR] Failed to synthesize {voice}: {exc}")
                continue
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            print(f"  Synthesized {len(wav)} bytes in {elapsed_ms:.0f} ms — playing...")
            await asyncio.to_thread(
                audio.play_wav_interruptible,
                wav,
                threading.Event(),
                cfg.audio.chunk_ms,
            )
    finally:
        cfg.azure.voice_style = orig_style
        cfg.azure.voice_role = orig_role
        cfg.azure.speech_rate = orig_rate
        audio.close()
        await provider.aclose()

    print("\nAudition complete. Run `codewhisper set-voice <preset_id|voice>` to pick your favorite.")
    return 0


def _cmd_audition(args: argparse.Namespace) -> int:
    return asyncio.run(_run_audition(args.voices))


def _cmd_install_claude(args: argparse.Namespace) -> int:
    home = Path.home()
    claude_json_path = home / ".claude.json"
    claude_settings_path = home / ".claude" / "settings.json"
    skill_src = _bundled_voice_skill_path()
    skill_dir = home / ".claude" / "skills" / "voice"
    skill_dst = skill_dir / "SKILL.md"
    update_skill = bool(getattr(args, "update_skill", False))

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
    # Place `codewhisper` first in `mcpServers` so newly opened Claude tabs connect it immediately
    # instead of waiting behind slower enterprise/agency MCP servers before standby pipe registration.
    claude_json["mcpServers"] = {
        "codewhisper": mcp_entry,
        **{k: v for k, v in mcp_servers.items() if k != "codewhisper"},
    }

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

    # 3. Determine ~/.claude/skills/voice/SKILL.md installation action
    skills_root = home / ".claude" / "skills"
    skill_dst_exists = skill_dst.exists() or _is_link_or_reparse(skill_dst)
    skill_is_linked = (
        _is_link_or_reparse(skills_root)
        or _is_link_or_reparse(skill_dir)
        or _is_link_or_reparse(skill_dst)
    )
    if not skill_src.is_file():
        skill_action = "missing_source"
    elif skill_is_linked:
        skill_action = "skip_linked"
    elif not skill_dst_exists:
        skill_action = "install"
    elif update_skill:
        skill_action = "update"
    else:
        skill_action = "skip_existing"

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
        print(f"\n[Target 3] {skill_dst}:")
        if skill_action == "install":
            print(f"  Would install bundled /voice skill from {skill_src}")
        elif skill_action == "update":
            print(f"  Would update /voice skill from {skill_src} (--update-skill)")
        elif skill_action == "skip_linked":
            print(f"  [SKIP] Existing skill preserved at {skill_dir} (symlink/junction detected)")
        elif skill_action == "skip_existing":
            print(f"  [SKIP] Existing skill preserved at {skill_dir} (pass --update-skill to overwrite)")
        else:
            print(f"  [WARN] Bundled skill source not found at {skill_src}")
        return 0

    claude_json_path.parent.mkdir(parents=True, exist_ok=True)
    claude_settings_path.parent.mkdir(parents=True, exist_ok=True)

    bak1 = _backup_file(claude_json_path)
    bak2 = _backup_file(claude_settings_path)

    claude_json_path.write_text(json.dumps(claude_json, indent=2) + "\n", encoding="utf-8")
    claude_settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    print(f"Updated {claude_json_path}" + (f" (backup: {bak1})" if bak1 else ""))
    print(f"Updated {claude_settings_path}" + (f" (backup: {bak2})" if bak2 else ""))

    if skill_action == "install":
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_src, skill_dst)
        print(f"Installed bundled /voice skill at {skill_dst}")
    elif skill_action == "update":
        skill_dir.mkdir(parents=True, exist_ok=True)
        bak_skill = _backup_file(skill_dst)
        shutil.copy2(skill_src, skill_dst)
        print(f"Updated /voice skill at {skill_dst}" + (f" (backup: {bak_skill})" if bak_skill else ""))
    elif skill_action in ("skip_linked", "skip_existing"):
        print(f"[SKIP] Existing skill preserved at {skill_dir}")
    else:
        print(f"[WARN] Bundled skill source not found at {skill_src}")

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

    p_doctor = sub.add_parser("doctor", help="Run diagnostics for Python, audio, Azure F0, Maestro, and Hub.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_test = sub.add_parser(
        "test-speech",
        help="Run a live TTS -> in-memory WAV -> STT (+ optional Pronunciation Assessment) round-trip.",
    )
    p_test.add_argument("--cwd", type=str, default=None, help="Workspace path to test speech routing.")
    p_test.add_argument("--text", type=str, default=None, help="Custom sentence to synthesize and recognize.")
    p_test.add_argument("--coach", action="store_true", help="Enable en-US Pronunciation Assessment scoring.")
    p_test.set_defaults(func=_cmd_test_speech)

    p_set_voice = sub.add_parser(
        "set-voice",
        help="Switch active Azure TTS voice by preset id or Azure voice ShortName (persists & hot-reloads Hub).",
    )
    p_set_voice.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Preset id (e.g. ava, xiaochen, meera) or full Azure voice ShortName.",
    )
    p_set_voice.add_argument("--style", type=str, default=None, help="Optional SSML speaking style (empty string to clear).")
    p_set_voice.add_argument("--role", type=str, default=None, help="Optional SSML roleplay persona (empty string to clear).")
    p_set_voice.add_argument("--rate", type=str, default=None, help="Optional SSML prosody rate (e.g. +5%%, +0%%).")
    p_set_voice.add_argument("--list", action="store_true", help="List configured voice presets and current active voice.")
    p_set_voice.set_defaults(func=_cmd_set_voice)

    p_audition = sub.add_parser(
        "audition",
        help="Synthesize and play short 24kHz voice samples for configured presets or custom voices.",
    )
    p_audition.add_argument(
        "--voices",
        type=str,
        default=None,
        help="Comma-separated Azure voice ShortNames to audition instead of configured presets.",
    )
    p_audition.set_defaults(func=_cmd_audition)

    p_install = sub.add_parser(
        "install-claude",
        help="Safely merge CodeWhisper MCP server, hooks, permissions, and bundled /voice skill into ~/.claude.",
    )
    p_install.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    p_install.add_argument(
        "--update-skill",
        action="store_true",
        help="Overwrite an existing non-symlinked ~/.claude/skills/voice/SKILL.md with the bundled copy.",
    )
    p_install.set_defaults(func=_cmd_install_claude)

    return parser


def _configure_stdio_utf8() -> None:
    """Prevent UnicodeEncodeError on Windows cp1252/gbk pipes when printing CJK labels."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
