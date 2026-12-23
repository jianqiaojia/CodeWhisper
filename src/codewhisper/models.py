"""Shared Pydantic models for CodeWhisper V2 Hub, MCP Bridge, Speech, and Hooks."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class SessionState(str, Enum):
    IDLE = "idle"
    SPEAKING = "speaking"
    LISTENING = "listening"
    BUSY = "busy"
    PARKED = "parked"


class SpeechProviderKind(str, Enum):
    AZURE_PERSONAL_F0 = "azure_personal_f0"
    LOCAL_FALLBACK = "local_fallback"


class ComplianceDecision(BaseModel):
    allowed_personal_azure: bool
    provider: SpeechProviderKind
    reason: str
    canonical_cwd: str = ""


class PronunciationScore(BaseModel):
    accuracy: float = 0.0
    fluency: float = 0.0
    completeness: float = 0.0
    prosody: float | None = None
    pronunciation: float = 0.0
    flagged_words: list[str] = Field(default_factory=list)


class RecognitionResult(BaseModel):
    text: str = ""
    detected_language: str = ""
    provider: str = ""
    status: str = "ok"  # ok | silence | canceled | interrupted | error | unsupported
    error: str = ""
    pronunciation: PronunciationScore | None = None


class RegisterSessionRequest(BaseModel):
    session_id: str
    cwd: str
    claude_session_id: str | None = None
    label_hint: str | None = None
    pid: int | None = None
    enrolled_voice: bool = True
    messaging_socket: str | None = None
    messaging_token: str | None = None


class StartVoiceRequest(BaseModel):
    workspace_path: str = ""
    workspace_name: str = ""
    workspace_paths: list[str] = Field(default_factory=list)
    workspace_names: list[str] = Field(default_factory=list)
    tab_label: str = ""
    prompt: str = "/voice"


class InterruptControlRequest(BaseModel):
    target: str | None = None
    workspace_name: str | None = None


class VoiceSwitchControlRequest(BaseModel):
    cycle: bool = False
    preset_id: str | None = None
    voice: str | None = None
    style: str | None = None
    role: str | None = None
    rate: str | None = None
    persist: bool = True


class SessionInfo(BaseModel):
    session_id: str
    cwd: str
    workspace_name: str
    label: str
    voice_name: str
    state: SessionState = SessionState.IDLE
    claude_session_id: str | None = None
    enrolled_voice: bool = True
    provider: SpeechProviderKind = SpeechProviderKind.LOCAL_FALLBACK
    compliance_reason: str = ""
    interrupted_say: str | None = None
    last_seen_ts: float = 0.0
    last_converse_ts: float = 0.0
    pending_notice: str | None = None
    tab_label: str = ""


class ConverseRequest(BaseModel):
    session_id: str
    cwd: str
    say: str = ""
    grammar_tip: str = ""
    expect_reply: bool = True
    language: str = "auto"  # auto | en-US | zh-CN
    coach_mode: bool = False
    max_wait_sec: float | None = Field(default=None, ge=5.0, le=210.0)
    claude_session_id: str | None = None
    # Optional test-only audio override (base64 WAV bytes) for deterministic tests
    test_audio_wav_b64: str | None = None


class ConverseResponse(BaseModel):
    status: str  # ok | spoken_only | silence | parked_timeout | muted | paused | exit | repeat | error
    transcript: str = ""
    detected_language: str = ""
    active_session_id: str | None = None
    active_label: str = ""
    provider_used: str = ""
    compliance_note: str = ""
    pronunciation: PronunciationScore | None = None
    spoken_text: str = ""
    hint: str = ""
    should_retry: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)


class SpeakRequest(BaseModel):
    session_id: str
    cwd: str
    text: str
    grammar_tip: str = ""
    priority: str = "normal"  # normal | high
    claude_session_id: str | None = None


class StopHookRequest(BaseModel):
    session_id: str
    cwd: str
    text: str
    already_used_voice_tool: bool = False
    transcript_path: str = ""


class NotificationHookRequest(BaseModel):
    session_id: str
    cwd: str
    title: str = ""
    message: str = ""
    notification_type: str = ""


class FocusEvent(BaseModel):
    hwnd: int = 0
    pid: int = 0
    title: str = ""
    is_vscode: bool = False
    workspace_name: str = ""
    is_overlay: bool = False


class VSCodeFocusRequest(BaseModel):
    window_id: str
    workspace_path: str = ""
    workspace_name: str = ""
    window_focused: bool = False
    has_claude_tabs: bool = False
    claude_visible: bool = False
    active_claude_tab_label: str = ""
    visible_claude_tabs: list[str] = Field(default_factory=list)
    all_claude_tab_labels: list[str] = Field(default_factory=list)
    overlay_suppressed: bool = True


class VoicePresetInfo(BaseModel):
    id: str
    label: str
    voice: str
    style: str = ""
    role: str = ""
    rate: str = "+5%"


class HubStatusResponse(BaseModel):
    version: str
    pid: int
    port: int
    muted: bool
    follow_focus: bool
    paused_non_vscode: bool
    paused_hidden_claude: bool = False
    paused: bool = False
    companion_connected: bool = False
    overlay_suppressed: bool = False
    active_session_id: str | None
    pinned_session_id: str | None
    foreground_title: str = ""
    foreground_workspace: str = ""
    azure_ready: bool = False
    azure_region: str = ""
    current_voice: str = ""
    current_voice_label: str = ""
    current_voice_preset_id: str = ""
    voice_presets: list[VoicePresetInfo] = Field(default_factory=list)
    sessions: list[SessionInfo] = Field(default_factory=list)
    queue_depth: int = 0
