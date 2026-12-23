"""Configuration, runtime paths, token storage, and SFI compliance path guard."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from codewhisper.models import ComplianceDecision, SpeechProviderKind

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = Path.home() / ".codewhisper"
DEFAULT_CONFIG_PATH = DEFAULT_DATA_DIR / "config.json"
DEFAULT_HUB_INFO_PATH = DEFAULT_DATA_DIR / "hub.json"
DEFAULT_HUB_TOKEN_PATH = DEFAULT_DATA_DIR / "hub.token"

# Curated multi-window Neural TTS voices (bilingual-friendly multilingual & crisp voices)
DEFAULT_VOICE_POOL: list[str] = [
    "en-US-AndrewMultilingualNeural",
    "en-US-AvaMultilingualNeural",
    "en-US-BrianMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "zh-CN-XiaoxiaoNeural",
    "zh-CN-YunxiNeural",
]

DEFAULT_CORP_REMOTE_MARKERS: list[str] = [
    "dev.azure.com/microsoft",
    "dev.azure.com/msazure",
    "dev.azure.com/mseng",
    "ssh.dev.azure.com:v3/microsoft",
    "ssh.dev.azure.com:v3/msazure",
    "ssh.dev.azure.com:v3/mseng",
    "ssh.dev.azure.com/v3/microsoft",
    "ssh.dev.azure.com/v3/msazure",
    "ssh.dev.azure.com/v3/mseng",
    ".visualstudio.com",
    "msazure.visualstudio.com",
    "microsoft.visualstudio.com",
]


class AzureSpeechSettings(BaseModel):
    region: str = "eastus2"
    resource_group: str = ""
    account_name: str = ""
    subscription_id: str = ""
    azure_config_dir: str = ""
    sku: str = "F0"
    default_voice: str = "en-US-AndrewMultilingualNeural"
    coach_voice: str = "en-US-AvaMultilingualNeural"
    bilingual_languages: list[str] = Field(default_factory=lambda: ["zh-CN", "en-US"])
    sts_refresh_sec: int = 480


class AudioSettings(BaseModel):
    sample_rate: int = 16000
    channels: int = 1
    chunk_ms: int = 30
    vad_energy_threshold: float = 0.012
    silence_timeout_sec: float = 1.35
    no_speech_timeout_sec: float = 12.0
    max_utterance_sec: float = 30.0
    pre_roll_ms: int = 300
    play_chimes: bool = True
    barge_in_enabled: bool = True
    barge_in_mode: Literal["auto", "always", "off"] = "auto"
    barge_in_energy_threshold: float = 0.025
    barge_in_consecutive_chunks: int = 3
    barge_in_grace_ms: int = 250
    barge_in_echo_ratio_threshold: float = 0.22
    barge_in_echo_calib_chunks: int = 3


class SummarizerSettings(BaseModel):
    base_url: str = "http://127.0.0.1:23333/api/anthropic"
    model: str = "gpt-5.6-sol-fast"
    timeout_sec: float = 3.0
    max_spoken_chars: int = 420
    enabled: bool = True


class ComplianceSettings(BaseModel):
    # Default-deny: personal Azure Speech is ONLY used when cwd matches personal_azure_allowed_paths
    # AND does not match corp_blocked_paths AND does not have a corporate git remote.
    personal_azure_allowed_paths: list[str] = Field(default_factory=list)
    corp_blocked_paths: list[str] = Field(default_factory=list)
    block_corporate_git_remotes: bool = True
    corp_remote_markers: list[str] = Field(default_factory=lambda: list(DEFAULT_CORP_REMOTE_MARKERS))


class HubSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    follow_focus: bool = True
    focus_poll_ms: int = 120
    speak_on_stop_all_sessions: bool = False
    speak_on_notification: bool = True
    default_park_lease_sec: float = 180.0
    stop_dedup_window_sec: float = 15.0
    enable_overlay: bool = True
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


def _canonical_path(raw_path: str) -> Path:
    """Resolve symlinks/junctions and normalize case for safe path prefix checks."""
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip()))
    try:
        resolved = os.path.realpath(expanded)
    except OSError:
        resolved = os.path.abspath(expanded)
    return Path(os.path.normcase(resolved))


def _is_same_or_subpath(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _find_corporate_git_remote(cwd_path: Path, markers: list[str]) -> str | None:
    """Walk all the way up from cwd_path checking every ancestor .git/config for corp markers."""
    current = cwd_path
    while True:
        git_entry = current / ".git"
        git_config: Path | None = None
        if git_entry.is_dir():
            git_config = git_entry / "config"
        elif git_entry.is_file():
            # Worktree or submodule .git pointer file: `gitdir: <path>`
            try:
                line = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
                if line.lower().startswith("gitdir:"):
                    target = Path(line.split(":", 1)[1].strip())
                    if not target.is_absolute():
                        target = (current / target).resolve()
                    if (target / "config").is_file():
                        git_config = target / "config"
                    elif (target.parent.parent / "config").is_file():
                        git_config = target.parent.parent / "config"
            except OSError:
                pass
        if git_config and git_config.is_file():
            try:
                content = git_config.read_text(encoding="utf-8", errors="ignore")
                for match in re.finditer(r"^\s*url\s*=\s*(.+)$", content, re.MULTILINE):
                    url = match.group(1).strip().lower()
                    url_normalized = url.replace("ssh.dev.azure.com:v3/", "ssh.dev.azure.com/v3/")
                    for marker in markers:
                        m = marker.lower()
                        m_normalized = m.replace("ssh.dev.azure.com:v3/", "ssh.dev.azure.com/v3/")
                        if m in url or m_normalized in url_normalized:
                            return f"corporate git remote matched ({marker})"
            except OSError:
                pass
        if current.parent == current:
            break
        current = current.parent
    return None


def evaluate_workspace_compliance(cwd: str, compliance: ComplianceSettings) -> ComplianceDecision:
    """Determine whether `cwd` is permitted to use the personal Azure Speech F0 subscription.

    Security posture:
    1. Hard denylist (`corp_blocked_paths`) ALWAYS wins.
    2. Corporate git remote detection (`dev.azure.com/microsoft`, `visualstudio.com`, etc.) ALWAYS wins.
    3. Default-deny: `cwd` MUST match `personal_azure_allowed_paths` to use personal Azure.
    Otherwise route safely to `local_fallback`.
    """
    if not cwd or not cwd.strip():
        return ComplianceDecision(
            allowed_personal_azure=False,
            provider=SpeechProviderKind.LOCAL_FALLBACK,
            reason="Empty cwd: default-deny personal Azure (SFI guard)",
            canonical_cwd="",
        )

    canon_cwd = _canonical_path(cwd)
    canon_str = str(canon_cwd)

    # 1. Hard denylist checked first
    for blocked in compliance.corp_blocked_paths:
        if not blocked.strip():
            continue
        if _is_same_or_subpath(canon_cwd, _canonical_path(blocked)):
            return ComplianceDecision(
                allowed_personal_azure=False,
                provider=SpeechProviderKind.LOCAL_FALLBACK,
                reason=f"Blocked corporate path ({blocked}) — routed to local_fallback (SFI guard)",
                canonical_cwd=canon_str,
            )

    # 2. Corporate git remote detection
    if compliance.block_corporate_git_remotes:
        corp_remote = _find_corporate_git_remote(canon_cwd, compliance.corp_remote_markers)
        if corp_remote:
            return ComplianceDecision(
                allowed_personal_azure=False,
                provider=SpeechProviderKind.LOCAL_FALLBACK,
                reason=f"Blocked by {corp_remote} — routed to local_fallback (SFI guard)",
                canonical_cwd=canon_str,
            )

    # 3. Default-deny allowlist check
    for allowed in compliance.personal_azure_allowed_paths:
        if not allowed.strip():
            continue
        if _is_same_or_subpath(canon_cwd, _canonical_path(allowed)):
            return ComplianceDecision(
                allowed_personal_azure=True,
                provider=SpeechProviderKind.AZURE_PERSONAL_F0,
                reason=f"Allowed personal workspace ({allowed})",
                canonical_cwd=canon_str,
            )

    return ComplianceDecision(
        allowed_personal_azure=False,
        provider=SpeechProviderKind.LOCAL_FALLBACK,
        reason="Workspace not in personal_azure_allowed_paths — routed to local_fallback (default-deny SFI guard)",
        canonical_cwd=canon_str,
    )
