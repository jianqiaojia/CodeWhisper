"""Configuration, runtime paths, and token storage."""

from __future__ import annotations

import csv
import json
import logging
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from codewhisper.models import ComplianceDecision, SpeechProviderKind

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = Path.home() / ".codewhisper"
DEFAULT_CONFIG_PATH = DEFAULT_DATA_DIR / "config.json"
DEFAULT_HUB_INFO_PATH = DEFAULT_DATA_DIR / "hub.json"
DEFAULT_HUB_TOKEN_PATH = DEFAULT_DATA_DIR / "hub.token"

# Curated 24kHz DragonHD V3 multi-window Neural TTS voice pool
DEFAULT_VOICE_POOL: list[str] = [
    "en-US-Ava:DragonHDV3Neural",
    "zh-CN-Xiaochen:DragonHDV3Neural",
    "en-IN-Meera:DragonHDV3Neural",
    "en-US-Jenny:DragonHDV3Neural",
    "zh-CN-Xiaoxiao:DragonHDFlashLatestNeural",
    "en-IN-Arjun:DragonHDV3Neural",
]

# Default voice presets (used by Status Bar voice picker / POST /control/voice / codewhisper set-voice)
DEFAULT_VOICE_PRESETS: list[dict[str, str]] = [
    {
        "id": "ava",
        "label": "Ava (美式 HD V3)",
        "voice": "en-US-Ava:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%",
    },
    {
        "id": "xiaochen",
        "label": "晓辰 (中文 HD V3)",
        "voice": "zh-CN-Xiaochen:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%",
    },
    {
        "id": "meera",
        "label": "Meera (印度英语 HD V3)",
        "voice": "en-IN-Meera:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%",
    },
]


class VoicePreset(BaseModel):
    id: str
    label: str
    voice: str
    style: str = ""
    role: str = ""
    rate: str = "+5%"


class AzureSpeechSettings(BaseModel):
    region: str = "eastus2"
    resource_group: str = ""
    account_name: str = ""
    subscription_id: str = ""
    azure_config_dir: str = ""
    sku: str = "F0"
    default_voice: str = "en-US-Ava:DragonHDV3Neural"
    coach_voice: str = "en-US-Ava:DragonHDV3Neural"
    voice_style: str = ""
    voice_role: str = ""
    speech_rate: str = "+5%"
    tts_output_format: str = "riff-24khz-16bit-mono-pcm"
    voice_presets: list[VoicePreset] = Field(
        default_factory=lambda: [VoicePreset(**p) for p in DEFAULT_VOICE_PRESETS]
    )
    use_fast_rest: bool = True
    bilingual_languages: list[str] = Field(default_factory=lambda: ["zh-CN", "en-US"])
    sts_refresh_sec: int = 480


class AudioSettings(BaseModel):
    sample_rate: int = 16000
    channels: int = 1
    chunk_ms: int = 30
    vad_energy_threshold: float = 0.012
    silence_timeout_sec: float = 0.85
    no_speech_timeout_sec: float = 9.0
    max_utterance_sec: float = 30.0
    pre_roll_ms: int = 300
    play_chimes: bool = True
    persistent_mic: bool = True
    persistent_mic_idle_sec: float = 45.0
    barge_in_enabled: bool = True
    barge_in_mode: Literal["auto", "always", "off"] = "auto"
    barge_in_energy_threshold: float = 0.025
    barge_in_consecutive_chunks: int = 3
    barge_in_grace_ms: int = 250
    barge_in_echo_ratio_threshold: float = 0.22
    barge_in_echo_calib_chunks: int = 3


class SummarizerSettings(BaseModel):
    base_url: str = "http://127.0.0.1:23333/api/anthropic"
    model: str = "claude-haiku-4-5"
    timeout_sec: float = 3.0
    max_spoken_chars: int = 420
    enabled: bool = True


class ComplianceSettings(BaseModel):
    # Kept empty with extra="ignore" so legacy config.json files with old compliance keys load cleanly.
    model_config = ConfigDict(extra="ignore")


class HubSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    follow_focus: bool = True
    focus_poll_ms: int = 120
    speak_on_stop_all_sessions: bool = False
    speak_on_notification: bool = True
    default_park_lease_sec: float = 180.0
    stop_dedup_window_sec: float = 15.0
    enable_overlay: bool = False
    voice_pool: list[str] = Field(default_factory=lambda: list(DEFAULT_VOICE_POOL))


class CodeWhisperConfig(BaseModel):
    hub: HubSettings = Field(default_factory=HubSettings)
    azure: AzureSpeechSettings = Field(default_factory=AzureSpeechSettings)
    audio: AudioSettings = Field(default_factory=AudioSettings)
    summarizer: SummarizerSettings = Field(default_factory=SummarizerSettings)
    compliance: ComplianceSettings = Field(default_factory=ComplianceSettings)


def get_data_dir() -> Path:
    env_dir = os.environ.get("CODEWHISPER_DATA_DIR")
    path = Path(env_dir) if env_dir else DEFAULT_DATA_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_config_path() -> Path:
    env_cfg = os.environ.get("CODEWHISPER_CONFIG")
    return Path(env_cfg) if env_cfg else (get_data_dir() / "config.json")


def get_hub_info_path() -> Path:
    return get_data_dir() / "hub.json"


def get_hub_token_path() -> Path:
    return get_data_dir() / "hub.token"


def _resolve_windows_principal() -> str | None:
    """Resolve current Windows user's SID (preferred for icacls) or fall back to DOMAIN\\USER."""
    try:
        proc = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            rows = list(csv.reader(proc.stdout.strip().splitlines()))
            if rows and len(rows[0]) >= 2:
                sid = rows[0][1].strip()
                if sid.upper().startswith("S-1-"):
                    return f"*{sid}"
    except Exception as exc:
        logger.debug("whoami /user SID resolution failed: %s", exc)

    username = os.environ.get("USERNAME")
    if not username:
        return None
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{username}" if domain else username


def _restrict_windows_acl(path: Path) -> None:
    """Best-effort restrict file/directory permissions to the current Windows user."""
    if os.name != "nt":
        try:
            os.chmod(path, 0o600 if path.is_file() else 0o700)
        except OSError as exc:
            logger.warning("Failed to restrict POSIX permissions on %s: %s", path, exc)
        return

    principal = _resolve_windows_principal()
    if not principal:
        logger.warning("Unable to determine Windows user principal to restrict ACL on %s", path)
        return

    try:
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(F)"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            logger.warning(
                "icacls failed (rc=%s) restricting ACL on %s for %s: %s",
                proc.returncode,
                path,
                principal,
                err,
            )
    except Exception as exc:
        logger.warning("Failed to run icacls on %s: %s", path, exc)


def write_hub_token(token: str | None = None) -> str:
    """Generate (or persist) the per-user localhost Hub bearer token with restricted ACL."""
    data_dir = get_data_dir()
    _restrict_windows_acl(data_dir)
    tok = token or secrets.token_urlsafe(32)
    token_path = get_hub_token_path()
    tmp_path = data_dir / f".hub.token.{secrets.token_hex(6)}.tmp"
    try:
        tmp_path.write_text(tok, encoding="utf-8")
        _restrict_windows_acl(tmp_path)
        os.replace(tmp_path, token_path)
        _restrict_windows_acl(token_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return tok


def read_hub_token() -> str | None:
    token_path = get_hub_token_path()
    if not token_path.exists():
        return None
    try:
        val = token_path.read_text(encoding="utf-8").strip()
        return val or None
    except OSError:
        return None


def write_hub_info(info: dict[str, Any]) -> None:
    info_path = get_hub_info_path()
    info_path.write_text(json.dumps(info, indent=2), encoding="utf-8")


def read_hub_info() -> dict[str, Any] | None:
    info_path = get_hub_info_path()
    if not info_path.exists():
        return None
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def load_config(path: Path | None = None) -> CodeWhisperConfig:
    cfg_path = path or get_config_path()
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
    cfg = CodeWhisperConfig.model_validate(raw)

    # Non-secret environment overrides
    if port := os.environ.get("CODEWHISPER_HUB_PORT"):
        try:
            cfg.hub.port = int(port)
        except ValueError:
            pass
    if region := os.environ.get("AZURE_SPEECH_REGION"):
        cfg.azure.region = region
    if base_url := os.environ.get("ANTHROPIC_BASE_URL"):
        cfg.summarizer.base_url = base_url
    return cfg


def save_config(cfg: CodeWhisperConfig, path: Path | None = None) -> Path:
    cfg_path = path or get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
    return cfg_path


def persist_voice_settings(
    voice: str,
    style: str,
    role: str,
    rate: str,
    path: Path | None = None,
) -> bool:
    """Safely update ONLY voice fields inside an existing config.json via atomic replace.

    Returns False without creating files if the target config.json does not exist yet
    or cannot be parsed as a JSON object.
    """
    cfg_path = path if path is not None else get_config_path()
    if not cfg_path.exists():
        return False
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Skipping voice persistence: failed to read %s (%s)", cfg_path, exc)
        return False
    if not isinstance(raw, dict):
        logger.warning("Skipping voice persistence: %s does not contain a JSON object", cfg_path)
        return False

    azure_section = raw.get("azure")
    if not isinstance(azure_section, dict):
        azure_section = {}
        raw["azure"] = azure_section
    azure_section["default_voice"] = voice
    azure_section["voice_style"] = style
    azure_section["voice_role"] = role
    azure_section["speech_rate"] = rate

    tmp_path = cfg_path.parent / f".{cfg_path.name}.{secrets.token_hex(6)}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, cfg_path)
        return True
    except OSError as exc:
        logger.warning("Failed to persist voice settings to %s: %s", cfg_path, exc)
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _canonical_path(raw_path: str) -> Path:
    """Resolve symlinks/junctions and normalize case for path normalization."""
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip()))
    try:
        resolved = os.path.realpath(expanded)
    except OSError:
        resolved = os.path.abspath(expanded)
    return Path(os.path.normcase(resolved))


def evaluate_workspace_compliance(
    cwd: str,
    compliance: ComplianceSettings | None = None,
) -> ComplianceDecision:
    """All workspaces are permitted to use Azure Speech (no directory restrictions).

    Runtime errors or unconfigured Azure credentials still fall back cleanly to
    `LocalFallbackProvider` inside `VoiceHubEngine`.
    """
    _ = compliance
    canon_str = str(_canonical_path(cwd)) if (cwd and cwd.strip()) else ""
    return ComplianceDecision(
        allowed_personal_azure=True,
        provider=SpeechProviderKind.AZURE_PERSONAL_F0,
        reason="Azure Speech enabled (all workspaces allowed)",
        canonical_cwd=canon_str,
    )
