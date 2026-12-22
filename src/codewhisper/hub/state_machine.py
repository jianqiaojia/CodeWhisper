"""Voice Hub multi-window state machine, Follow-Focus switching, and audio arbitration."""

from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from codewhisper import __version__
from codewhisper.config import CodeWhisperConfig, evaluate_workspace_compliance
from codewhisper.hub.summarizer import SpokenSummarizer, sanitize_for_speech
from codewhisper.models import (
    ComplianceDecision,
    ConverseRequest,
    ConverseResponse,
    FocusEvent,
    HubStatusResponse,
    NotificationHookRequest,
    RecognitionResult,
    RegisterSessionRequest,
    SessionInfo,
    SessionState,
    SpeakRequest,
    SpeechProviderKind,
    StopHookRequest,
)
from codewhisper.speech.audio_io import AudioDeviceManager, generate_chime_wav
from codewhisper.speech.azure_speech import AzureSpeechProvider
from codewhisper.speech.base import SpeechProvider
from codewhisper.speech.local_fallback import LocalFallbackProvider

logger = logging.getLogger(__name__)

_EDGE_PUNCT_RE = re.compile(r"^[\s.,!?;:。，！？；：\"'‘’“”()（）]+|[\s.,!?;:。，！？；：\"'‘’“”()（）]+$")
_SWITCH_CMD_RE = re.compile(r"^(?:switch\s+to|切换到|切到)\s*(.+)$", re.IGNORECASE)

_EXIT_PHRASES = frozenset({"exit voice", "stop voice", "退出语音", "关闭语音"})
_PAUSE_PHRASES = frozenset({"pause voice", "暂停语音", "静音"})
_REPEAT_PHRASES = frozenset({"repeat", "say that again", "刚才说到哪了", "再说一遍"})


class VoiceCommandResult(BaseModel):
    """Parsed local voice control command."""

    action: str = "none"  # none | exit | pause | repeat | switch
    target: str = ""


def parse_voice_command(transcript: str) -> VoiceCommandResult:
    """Detect local Voice Hub routing/control commands in a recognized transcript."""
    if not transcript or not transcript.strip():
        return VoiceCommandResult()

    cleaned = _EDGE_PUNCT_RE.sub("", transcript.strip())
    if not cleaned:
        return VoiceCommandResult()

    normalized = re.sub(r"\s+", " ", cleaned).lower()
    if normalized in _EXIT_PHRASES:
        return VoiceCommandResult(action="exit")
    if normalized in _PAUSE_PHRASES:
        return VoiceCommandResult(action="pause")
    if normalized in _REPEAT_PHRASES:
        return VoiceCommandResult(action="repeat")

    match = _SWITCH_CMD_RE.match(cleaned)
    if match:
        target = _EDGE_PUNCT_RE.sub("", match.group(1)).strip()
        if target:
            return VoiceCommandResult(action="switch", target=target)

    return VoiceCommandResult()


def _workspace_name_from_cwd(cwd: str) -> str:
    """Derive a clean workspace folder name from a directory path."""
    cleaned = (cwd or "").strip()
    if not cleaned:
        return "workspace"
    p = Path(os.path.normpath(cleaned))
    if p.name:
        return p.name
    drive = p.drive.rstrip(":").strip()
    return drive or "workspace"


def _normalize_for_hash(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _canonical_cwd_key(cwd: str) -> str:
    if not cwd or not cwd.strip():
        return ""
    try:
        resolved = os.path.realpath(os.path.expandvars(os.path.expanduser(cwd.strip())))
    except OSError:
        resolved = os.path.abspath(cwd.strip())
    return os.path.normcase(resolved)


@dataclass
class _SessionRuntime:
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    turn_generation: int = 0
    cancel_event: threading.Event | None = None
    cancel_reason: str = ""
    current_say: str = ""
    last_spoken_text: str = ""
    last_spoken_turn_ts: float = 0.0
    notified_waiting: bool = False
    tab_index: int = 1


@dataclass
class _QueuedNotice:
    session_id: str
    cwd: str
    text: str
    voice: str | None = None


class VoiceHubEngine:
    """Single-Hub multi-window voice state machine, Follow-Focus arbiter, and TTS queue."""

    def __init__(
        self,
        config: CodeWhisperConfig,
        *,
        azure_provider: SpeechProvider | None = None,
        fallback_provider: SpeechProvider | None = None,
        audio_manager: Any | None = None,
        summarizer: SpokenSummarizer | None = None,
        port: int | None = None,
        on_state_change: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.port = port if port is not None else config.hub.port
        self._azure_provider: SpeechProvider = azure_provider or AzureSpeechProvider(config.azure)
        self._fallback_provider: SpeechProvider = fallback_provider or LocalFallbackProvider()
        self._audio: Any = audio_manager or AudioDeviceManager()
        self._summarizer: SpokenSummarizer = summarizer or SpokenSummarizer(config.summarizer)
        self._on_state_change = on_state_change
        self._status_listeners: list[Callable[[HubStatusResponse], None]] = []

        self.sessions: dict[str, SessionInfo] = {}
        self._runtimes: dict[str, _SessionRuntime] = {}
        self._workspace_counters: dict[str, int] = {}
        self._voice_cursor: int = 0

        self.muted: bool = False
        self.follow_focus: bool = config.hub.follow_focus
        self.paused_non_vscode: bool = False
        self.active_session_id: str | None = None
        self.pinned_session_id: str | None = None
        self.foreground_title: str = ""
        self.foreground_workspace: str = ""

        # Single Hub audio lock ensures only one window owns speaker/mic at any moment.
        self._audio_lock = asyncio.Lock()
        self._bg_cancel_event: threading.Event | None = None

        # FIFO background TTS queue for waiting notices, Stop hooks, and Notification hooks.
        self._tts_queue: asyncio.Queue[_QueuedNotice] = asyncio.Queue(maxsize=64)
        self._queue_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._shutdown_requested: bool = False

        # Bounded dedup cache for Stop-hook spoken texts: (session_key, sha256)
        self._stop_hash_order: collections.deque[tuple[str, str]] = collections.deque(maxlen=256)
        self._stop_hash_set: set[tuple[str, str]] = set()
        self._stop_hash_inflight: set[tuple[str, str]] = set()

        self._focus_chime_wav: bytes | None = None
        self._chime_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def warm_up(self) -> None:
        """Warm up speech providers asynchronously at Hub startup."""
        try:
            await self._azure_provider.warm_up()
        except Exception as exc:
            logger.warning("Azure provider warm-up failed: %s", exc)

    def start_background_worker(self) -> None:
        """Start the FIFO background TTS queue worker inside the active event loop."""
        if self._queue_task is not None and not self._queue_task.done():
            return
        self._shutdown_requested = False
        self._queue_task = asyncio.create_task(
            self._background_tts_loop(),
            name="codewhisper-bg-tts-worker",
        )

    async def drain_background_tasks(self, timeout: float = 2.0) -> None:
        """Await all currently scheduled background tasks (e.g. async Stop-hook summarizers)."""
        tasks = list(self._bg_tasks)
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        _ = done
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def shutdown(self) -> None:
        """Gracefully cancel in-flight audio, wake parked callers, and stop background tasks."""
        self._shutdown_requested = True
        self._cancel_background_audio()
        for sid in list(self._runtimes.keys()):
            rt = self._runtimes[sid]
            rt.cancel_reason = "shutdown"
            if rt.cancel_event is not None:
                rt.cancel_event.set()
            rt.wake_event.set()

        if self._queue_task is not None:
            self._queue_task.cancel()
            try:
                await self._queue_task
            except asyncio.CancelledError:
                pass
            self._queue_task = None

        bg_tasks = list(self._bg_tasks)
        for task in bg_tasks:
            task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

        chime_tasks = list(self._chime_tasks)
        for task in chime_tasks:
            task.cancel()
        if chime_tasks:
            await asyncio.gather(*chime_tasks, return_exceptions=True)
        self._chime_tasks.clear()

    def add_status_listener(self, listener: Callable[[HubStatusResponse], None]) -> None:
        """Register a listener invoked on the asyncio thread with an immutable HubStatusResponse."""
        if listener not in self._status_listeners:
            self._status_listeners.append(listener)

    def remove_status_listener(self, listener: Callable[[HubStatusResponse], None]) -> None:
        """Remove a previously registered status listener."""
        try:
            self._status_listeners.remove(listener)
        except ValueError:
            pass

    def _notify_change(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception as exc:
                logger.debug("on_state_change callback ignored error: %s", exc)
        if self._status_listeners:
            snapshot = self.get_status()
            for listener in list(self._status_listeners):
                try:
                    listener(snapshot)
                except Exception as exc:
                    logger.debug("status listener ignored error: %s", exc)

    # ------------------------------------------------------------------
    # Session registration, labeling & compliance
    # ------------------------------------------------------------------

    def _assign_voice(self) -> str:
        pool = self.config.hub.voice_pool or [self.config.azure.default_voice]
        used = {s.voice_name for s in self.sessions.values()}
        for candidate in pool:
            if candidate not in used:
                return candidate
        voice = pool[self._voice_cursor % len(pool)]
        self._voice_cursor += 1
        return voice

    def _label_for(self, session_id: str | None) -> str:
        if not session_id:
            return ""
        sess = self.sessions.get(session_id)
        return sess.label if sess else ""

    def _rebalance_workspace_labels(self, workspace_name: str) -> None:
        """Ensure multiple sessions sharing the same workspace are labeled `Name#1`, `Name#2`, ..."""
        ws_key = workspace_name.lower()
        same_ws = [
            s for s in self.sessions.values() if s.workspace_name.lower() == ws_key
        ]
        if len(same_ws) < 2:
            return
        for sess in same_ws:
            rt = self._runtimes[sess.session_id]
            # Only auto-relabel default workspace labels (preserve custom distinct hints if any)
            if sess.label.lower() == ws_key or re.fullmatch(
                rf"{re.escape(ws_key)}#\d+", sess.label.lower()
            ):
                sess.label = f"{sess.workspace_name}#{rt.tab_index}"

    def register_session(self, req: RegisterSessionRequest) -> SessionInfo:
        """Register a new window session or update an existing one."""
        now = time.time()
        decision = evaluate_workspace_compliance(req.cwd, self.config.compliance)
        workspace_name = _workspace_name_from_cwd(req.cwd)

        existing = self.sessions.get(req.session_id)
        if existing is not None:
            existing.cwd = req.cwd
            existing.workspace_name = workspace_name
            existing.provider = decision.provider
            existing.compliance_reason = decision.reason
            existing.last_seen_ts = now
            if req.claude_session_id:
                existing.claude_session_id = req.claude_session_id
            self._notify_change()
            return existing

        ws_key = workspace_name.lower()
        next_idx = self._workspace_counters.get(ws_key, 0) + 1
        self._workspace_counters[ws_key] = next_idx

        existing_same_ws = [
            s for s in self.sessions.values() if s.workspace_name.lower() == ws_key
        ]

        if req.label_hint and req.label_hint.strip():
            base_label = req.label_hint.strip()
            existing_labels = {s.label.lower() for s in self.sessions.values()}
            if base_label.lower() not in existing_labels:
                label = base_label
            else:
                suffix = 2
                while f"{base_label}#{suffix}".lower() in existing_labels:
                    suffix += 1
                label = f"{base_label}#{suffix}"
        elif existing_same_ws:
            label = f"{workspace_name}#{next_idx}"
        else:
            label = workspace_name

        voice_name = self._assign_voice()
        info = SessionInfo(
            session_id=req.session_id,
            cwd=req.cwd,
            workspace_name=workspace_name,
            label=label,
            voice_name=voice_name,
            state=SessionState.IDLE,
            claude_session_id=req.claude_session_id,
            enrolled_voice=True,
            provider=decision.provider,
            compliance_reason=decision.reason,
            last_seen_ts=now,
        )
        self.sessions[req.session_id] = info
        self._runtimes[req.session_id] = _SessionRuntime(tab_index=next_idx)

        if existing_same_ws and not (req.label_hint and req.label_hint.strip()):
            self._rebalance_workspace_labels(workspace_name)

        # If no active session exists yet and we're not paused on non-VS-Code, activate if matching or unknown foreground
        if self.active_session_id is None and not self.paused_non_vscode:
            if (
                not self.foreground_workspace
                or self.foreground_workspace.lower() == ws_key
            ):
                self.active_session_id = info.session_id

        self._notify_change()
        return info

    def end_session(self, session_id: str) -> bool:
        """Unregister a session, cancel any in-flight audio, and promote a successor if active."""
        if session_id not in self.sessions:
            return False

        rt = self._runtimes.pop(session_id, None)
        if rt is not None:
            rt.cancel_reason = "ended"
            if rt.cancel_event is not None:
                rt.cancel_event.set()
            rt.wake_event.set()

        self.sessions.pop(session_id, None)

        if self.pinned_session_id == session_id:
            self.pinned_session_id = None

        if self.active_session_id == session_id:
            self.active_session_id = self._pick_next_active_session()
            if self.active_session_id:
                self._wake_session(self.active_session_id)

        self._notify_change()
        return True

    def _pick_next_active_session(self) -> str | None:
        if not self.sessions:
            return None
        if self.foreground_workspace:
            matched = self._match_session_for_workspace(self.foreground_workspace)
            if matched is not None:
                return matched.session_id
        best = max(
            self.sessions.values(),
            key=lambda s: (s.last_converse_ts, s.last_seen_ts),
        )
        return best.session_id

    def _match_session_for_workspace(self, workspace_name: str) -> SessionInfo | None:
        ws_lower = (workspace_name or "").strip().lower()
        if not ws_lower:
            return None
        matches = [
            s for s in self.sessions.values() if s.workspace_name.lower() == ws_lower
        ]
        if not matches:
            return None
        # Priority 1: pinned session in this workspace
        if self.pinned_session_id:
            for sess in matches:
                if sess.session_id == self.pinned_session_id:
                    return sess
        # Priority 2: most recent last_converse_ts in this workspace
        if any(s.last_converse_ts > 0.0 for s in matches):
            return max(matches, key=lambda s: s.last_converse_ts)
        # Priority 3: first matching workspace session
        return matches[0]

    def _find_session_by_identifier(self, identifier: str) -> SessionInfo | None:
        query = (identifier or "").strip()
        if not query:
            return None
        if query in self.sessions:
            return self.sessions[query]
        q_lower = query.lower()
        for sess in self.sessions.values():
            if sess.label.lower() == q_lower:
                return sess
        for sess in self.sessions.values():
            if sess.workspace_name.lower() == q_lower:
                return sess
        for sess in self.sessions.values():
            if q_lower in sess.label.lower() or q_lower in sess.workspace_name.lower():
                return sess
        return None

    def _find_session_for_hook(self, session_id: str, cwd: str) -> SessionInfo | None:
        if session_id and session_id in self.sessions:
            return self.sessions[session_id]
        if session_id:
            for sess in self.sessions.values():
                if sess.claude_session_id and sess.claude_session_id == session_id:
                    return sess
        canon = _canonical_cwd_key(cwd)
        if canon:
            candidates = [
                s for s in self.sessions.values() if _canonical_cwd_key(s.cwd) == canon
            ]
            if candidates:
                enrolled = [s for s in candidates if s.enrolled_voice]
                pool = enrolled or candidates
                return max(pool, key=lambda s: (s.last_converse_ts, s.last_seen_ts))
        return None

    # ------------------------------------------------------------------
    # 3-State Lossless Interruption & Follow-Focus
    # ------------------------------------------------------------------

    def _wake_session(self, session_id: str) -> None:
        rt = self._runtimes.get(session_id)
        if rt is not None:
            rt.wake_event.set()

    def _wake_all_sessions(self) -> None:
        for rt in self._runtimes.values():
            rt.wake_event.set()

    def _cancel_background_audio(self) -> None:
        ev = self._bg_cancel_event
        if ev is not None:
            ev.set()

    def _preempt_session_for_switch(self, session_id: str, *, reason: str) -> None:
        """Apply 3-state lossless interruption when focus leaves `session_id`.

        - State 1 (SPEAKING): trigger stop_event (<50ms), preserve interrupted_say, mark PARKED.
        - State 2 (LISTENING): trigger stop_event (discard partial mic audio), mark PARKED.
        - State 3 (BUSY): do NOT interrupt; leave running in background as BUSY.
        """
        sess = self.sessions.get(session_id)
        rt = self._runtimes.get(session_id)
        if sess is None or rt is None:
            return

        if sess.state == SessionState.SPEAKING:
            rt.cancel_reason = reason
            if rt.current_say and not sess.interrupted_say:
                sess.interrupted_say = rt.current_say
            if rt.cancel_event is not None:
                rt.cancel_event.set()
            sess.state = SessionState.PARKED
        elif sess.state == SessionState.LISTENING:
            rt.cancel_reason = reason
            if rt.cancel_event is not None:
                rt.cancel_event.set()
            sess.state = SessionState.PARKED
        elif sess.state == SessionState.BUSY:
            # State 3: Never interrupt a busy Claude turn!
            return

    def _schedule_focus_chime(self) -> None:
        if self.muted or not self.config.audio.play_chimes:
            return
        if self._audio_lock.locked():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._focus_chime_wav is None:
            self._focus_chime_wav = generate_chime_wav(freq_hz=784.0, duration_ms=55, volume=0.12)

        async def _play_chime() -> None:
            if self._audio_lock.locked() or self.muted:
                return
            async with self._audio_lock:
                if self.muted or self._shutdown_requested:
                    return
                stop_ev = threading.Event()
                try:
                    await asyncio.to_thread(
                        self._audio.play_wav_interruptible,
                        self._focus_chime_wav,
                        stop_ev,
                        self.config.audio.chunk_ms,
                    )
                except Exception as exc:
                    logger.debug("Focus chime skipped: %s", exc)

        task = loop.create_task(_play_chime(), name="codewhisper-focus-chime")
        self._chime_tasks.add(task)
        task.add_done_callback(self._chime_tasks.discard)

    def on_focus_event(self, event: FocusEvent) -> None:
        """Process a Windows foreground window focus change."""
        # Overlay clicks never count as leaving VS Code.
        if event.is_overlay:
            return

        self.foreground_title = event.title
        self.foreground_workspace = event.workspace_name

        if not self.follow_focus:
            self._notify_change()
            return

        if not event.is_vscode:
            self.paused_non_vscode = True
            self._cancel_background_audio()
            if self.active_session_id:
                self._preempt_session_for_switch(
                    self.active_session_id,
                    reason="non_vscode",
                )
            self._notify_change()
            return

        # Foreground is a VS Code window
        was_paused = self.paused_non_vscode
        self.paused_non_vscode = False

        if not event.workspace_name:
            # e.g. Settings/Welcome tab inside VS Code — resume current active session if paused
            if was_paused and self.active_session_id:
                self._wake_session(self.active_session_id)
            self._notify_change()
            return

        matched = self._match_session_for_workspace(event.workspace_name)
        new_id = matched.session_id if matched is not None else None
        old_id = self.active_session_id

        if new_id != old_id:
            if old_id is not None:
                self._preempt_session_for_switch(old_id, reason="focus_switch")
            self.active_session_id = new_id
            if new_id is not None:
                self._wake_session(new_id)
                if old_id is not None:
                    self._schedule_focus_chime()
        elif was_paused and new_id is not None:
            self._wake_session(new_id)

        self._notify_change()

    def pin_session(self, session_id_or_label: str) -> SessionInfo | None:
        """Manually pin and focus a session by session_id, label, or workspace name."""
        target = self._find_session_by_identifier(session_id_or_label)
        if target is None:
            return None

        old_id = self.active_session_id
        self.pinned_session_id = target.session_id
        self.paused_non_vscode = False

        if old_id is not None and old_id != target.session_id:
            self._preempt_session_for_switch(old_id, reason="focus_switch")

        self.active_session_id = target.session_id
        self._wake_session(target.session_id)
        if old_id is not None and old_id != target.session_id:
            self._schedule_focus_chime()

        self._notify_change()
        return target

    def toggle_mute(self, muted: bool | None = None) -> bool:
        """Toggle or explicitly set Hub mute state, immediately halting active audio if muted."""
        new_muted = (not self.muted) if muted is None else bool(muted)
        self.muted = new_muted
        if self.muted:
            self._cancel_background_audio()
            for sid, sess in self.sessions.items():
                rt = self._runtimes[sid]
                if sess.state in (SessionState.SPEAKING, SessionState.LISTENING):
                    rt.cancel_reason = "muted"
                    if sess.state == SessionState.SPEAKING and rt.current_say:
                        sess.interrupted_say = rt.current_say
                    if rt.cancel_event is not None:
                        rt.cancel_event.set()
                    sess.state = SessionState.IDLE
        self._wake_all_sessions()
        self._notify_change()
        return self.muted

    def set_follow_focus(self, enabled: bool) -> bool:
        """Enable or disable Follow-Focus automatic window switching."""
        self.follow_focus = bool(enabled)
        if not self.follow_focus and self.paused_non_vscode:
            self.paused_non_vscode = False
            if self.active_session_id:
                self._wake_session(self.active_session_id)
        self._notify_change()
        return self.follow_focus

    # ------------------------------------------------------------------
    # Speech Provider Dispatch (Compliance-Enforced + Automatic Fallback)
    # ------------------------------------------------------------------

    async def _synthesize_with_fallback(
        self,
        text: str,
        voice: str | None,
        decision: ComplianceDecision,
    ) -> tuple[bytes, str]:
        if not decision.allowed_personal_azure:
            wav = await self._fallback_provider.synthesize_wav(text, voice=voice)
            return wav, self._fallback_provider.name

        try:
            wav = await self._azure_provider.synthesize_wav(text, voice=voice)
            return wav, self._azure_provider.name
        except Exception as exc:
            logger.warning(
                "Azure TTS failed (%s); falling back to %s",
                exc,
                self._fallback_provider.name,
            )
            wav = await self._fallback_provider.synthesize_wav(text, voice=voice)
            return wav, self._fallback_provider.name

    async def _recognize_with_fallback(
        self,
        wav_bytes: bytes,
        *,
        language: str,
        coach_mode: bool,
        decision: ComplianceDecision,
    ) -> tuple[RecognitionResult, str]:
        if not decision.allowed_personal_azure:
            res = await self._fallback_provider.recognize_wav(
                wav_bytes,
                language=language,
                coach_mode=coach_mode,
            )
            return res, res.provider or self._fallback_provider.name

        try:
            res = await self._azure_provider.recognize_wav(
                wav_bytes,
                language=language,
                coach_mode=coach_mode,
            )
            return res, res.provider or self._azure_provider.name
        except Exception as exc:
            logger.warning(
                "Azure STT failed (%s); falling back to %s",
                exc,
                self._fallback_provider.name,
            )
            res = await self._fallback_provider.recognize_wav(
                wav_bytes,
                language=language,
                coach_mode=coach_mode,
            )
            return res, res.provider or self._fallback_provider.name

    # ------------------------------------------------------------------
    # Spoken Text Formatting
    # ------------------------------------------------------------------

    def _compose_spoken_text(self, say: str, grammar_tip: str) -> str:
        max_chars = self.config.summarizer.max_spoken_chars
        tip_clean = sanitize_for_speech(grammar_tip, max_chars=max(120, max_chars // 2))
        say_clean = sanitize_for_speech(say, max_chars=max_chars)
        if tip_clean and say_clean:
            if tip_clean[-1] not in ".!?。！？":
                tip_clean += "."
            combined = f"{tip_clean} {say_clean}"
            return sanitize_for_speech(combined, max_chars=max_chars + 160)
        return tip_clean or say_clean

    # ------------------------------------------------------------------
    # Primary Voice Turn: converse & speak
    # ------------------------------------------------------------------

    async def converse(self, req: ConverseRequest) -> ConverseResponse:
        """Speak an assistant response and (optionally) listen for the user's voice reply."""
        session = self.register_session(
            RegisterSessionRequest(
                session_id=req.session_id,
                cwd=req.cwd,
                claude_session_id=req.claude_session_id,
            )
        )
        rt = self._runtimes[session.session_id]

        # Supersede any prior in-flight converse() turn on the same session_id before acquiring turn_lock
        rt.turn_generation += 1
        my_gen = rt.turn_generation
        if rt.turn_lock.locked():
            rt.cancel_reason = "superseded"
            if rt.cancel_event is not None:
                rt.cancel_event.set()
            rt.wake_event.set()

        decision = evaluate_workspace_compliance(req.cwd, self.config.compliance)
        provider_used = decision.provider.value

        def _ended_response() -> ConverseResponse:
            return ConverseResponse(
                status="exit",
                active_session_id=self.active_session_id,
                active_label=self._label_for(self.active_session_id),
                provider_used=provider_used,
                compliance_note=decision.reason,
                hint="Voice session ended.",
            )

        def _superseded_response(spoken: str = "") -> ConverseResponse:
            return ConverseResponse(
                status="paused",
                active_session_id=self.active_session_id,
                active_label=self._label_for(self.active_session_id),
                provider_used=provider_used,
                compliance_note=decision.reason,
                spoken_text=spoken,
                hint="Superseded by a newer voice turn on this session.",
            )

        def _is_ended() -> bool:
            return (
                session.session_id not in self.sessions
                or self._runtimes.get(session.session_id) is not rt
                or rt.cancel_reason == "ended"
            )

        def _is_superseded() -> bool:
            return my_gen != rt.turn_generation

        async with rt.turn_lock:
            if _is_ended():
                return _ended_response()
            if _is_superseded():
                return _superseded_response()

            # Clear any stale superseded marker left over from the predecessor turn we just waited on
            if rt.cancel_reason == "superseded":
                rt.cancel_reason = ""

            session.enrolled_voice = True
            session.last_converse_ts = time.time()
            session.last_seen_ts = session.last_converse_ts
            session.provider = decision.provider
            session.compliance_reason = decision.reason

            if self.muted:
                return ConverseResponse(
                    status="muted",
                    active_session_id=self.active_session_id,
                    active_label=self._label_for(self.active_session_id),
                    provider_used=decision.provider.value,
                    compliance_note=decision.reason,
                    hint="Voice Hub is muted. Unmute to resume voice conversation.",
                )

            pending_say = self._compose_spoken_text(req.say, req.grammar_tip)
            already_spoke = not bool(pending_say)
            deadline = time.monotonic() + float(req.max_wait_sec)
            repeat_count = 0

            while True:
                if _is_ended():
                    return _ended_response()

                if _is_superseded():
                    return _superseded_response(pending_say)

                if self._shutdown_requested:
                    session.state = SessionState.IDLE
                    self._notify_change()
                    return ConverseResponse(
                        status="paused",
                        active_session_id=self.active_session_id,
                        active_label=self._label_for(self.active_session_id),
                        provider_used=provider_used,
                        compliance_note=decision.reason,
                        spoken_text=pending_say,
                        hint="Voice Hub is shutting down.",
                    )

                if self.muted:
                    session.state = SessionState.IDLE
                    self._notify_change()
                    return ConverseResponse(
                        status="muted",
                        active_session_id=self.active_session_id,
                        active_label=self._label_for(self.active_session_id),
                        provider_used=provider_used,
                        compliance_note=decision.reason,
                        spoken_text=pending_say,
                        hint="Voice Hub is muted.",
                    )

                # Wait-for-focus gate (bounded by req.max_wait_sec)
                if self.paused_non_vscode or self.active_session_id != session.session_id:
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)

                    session.state = SessionState.PARKED
                    self._notify_change()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return ConverseResponse(
                            status="parked_timeout",
                            active_session_id=self.active_session_id,
                            active_label=self._label_for(self.active_session_id),
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            should_retry=False,
                            hint="User is focused on another window; wait quietly until they return.",
                        )

                    if pending_say and not already_spoke and not rt.notified_waiting:
                        if _is_ended():
                            return _ended_response()
                        rt.notified_waiting = True
                        notice = f"{session.label} is ready and waiting for you."
                        session.pending_notice = notice
                        self._enqueue_notice(session.session_id, session.cwd, notice, voice=session.voice_name)

                    rt.wake_event.clear()
                    # Re-check immediately after clearing to avoid missed-wakeup races
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)
                    if not self.paused_non_vscode and self.active_session_id == session.session_id:
                        continue
                    try:
                        await asyncio.wait_for(rt.wake_event.wait(), timeout=min(remaining, 0.25))
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Yield any playing background notice so active window gets immediate hardware access
                self._cancel_background_audio()

                async with self._audio_lock:
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)

                    # Re-verify focus & mute inside audio lock
                    if self.muted or self.paused_non_vscode or self.active_session_id != session.session_id:
                        continue

                    rt.notified_waiting = False
                    session.pending_notice = None

                    # -------------------- SPEAK PHASE --------------------
                    if pending_say and not already_spoke:
                        session.state = SessionState.SPEAKING
                        rt.current_say = pending_say
                        rt.last_spoken_text = pending_say
                        stop_event = threading.Event()
                        rt.cancel_event = stop_event
                        rt.cancel_reason = ""
                        self._notify_change()

                        voice = (
                            self.config.azure.coach_voice
                            if req.coach_mode
                            else session.voice_name
                        )

                        try:
                            wav_bytes, provider_used = await self._synthesize_with_fallback(
                                pending_say,
                                voice,
                                decision,
                            )
                        except Exception as exc:
                            rt.cancel_event = None
                            rt.current_say = ""
                            if _is_ended():
                                return _ended_response()
                            if _is_superseded():
                                return _superseded_response(pending_say)
                            session.state = SessionState.IDLE
                            self._notify_change()
                            return ConverseResponse(
                                status="error",
                                active_session_id=self.active_session_id,
                                active_label=session.label,
                                provider_used=provider_used,
                                compliance_note=decision.reason,
                                spoken_text=pending_say,
                                hint=f"TTS synthesis failed: {exc}",
                            )

                        # Check if ended, superseded, or preempted while synthesizing
                        if _is_ended():
                            rt.cancel_event = None
                            return _ended_response()
                        if _is_superseded():
                            rt.cancel_event = None
                            return _superseded_response(pending_say)
                        if (
                            stop_event.is_set()
                            or self.muted
                            or self.paused_non_vscode
                            or self.active_session_id != session.session_id
                        ):
                            rt.cancel_event = None
                            session.interrupted_say = pending_say
                            if self.muted:
                                session.state = SessionState.IDLE
                                self._notify_change()
                                return ConverseResponse(
                                    status="muted",
                                    active_session_id=self.active_session_id,
                                    active_label=self._label_for(self.active_session_id),
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint="Muted during speech synthesis.",
                                )
                            session.state = SessionState.PARKED
                            self._notify_change()
                            if not req.expect_reply:
                                return ConverseResponse(
                                    status="paused",
                                    active_session_id=self.active_session_id,
                                    active_label=self._label_for(self.active_session_id),
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint="Playback paused due to window focus switch.",
                                )
                            continue

                        playback_warning = ""
                        if req.test_audio_wav_b64 is not None:
                            # Synthetic test-audio mode: skip physical speaker output if no output device exists
                            devices = self._audio.list_devices()
                            if not devices.get("outputs"):
                                completed = True
                                rt.cancel_event = None
                                playback_warning = "Skipped physical playback (no active audio output device in headless/disconnected RDP session)."
                            else:
                                try:
                                    completed = await asyncio.to_thread(
                                        self._audio.play_wav_interruptible,
                                        wav_bytes,
                                        stop_event,
                                        self.config.audio.chunk_ms,
                                    )
                                except Exception as exc:
                                    completed = True
                                    playback_warning = f"Audio playback skipped (no active speaker): {exc}"
                                finally:
                                    rt.cancel_event = None
                        else:
                            try:
                                completed = await asyncio.to_thread(
                                    self._audio.play_wav_interruptible,
                                    wav_bytes,
                                    stop_event,
                                    self.config.audio.chunk_ms,
                                )
                            except Exception as exc:
                                rt.cancel_event = None
                                rt.current_say = ""
                                if _is_ended():
                                    return _ended_response()
                                if _is_superseded():
                                    return _superseded_response(pending_say)
                                session.state = SessionState.IDLE
                                self._notify_change()
                                return ConverseResponse(
                                    status="error",
                                    active_session_id=self.active_session_id,
                                    active_label=session.label,
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint=f"Audio playback error (if on Dev Box RDP, ensure Remote Audio redirection is enabled and reconnect RDP): {exc}",
                                )
                            finally:
                                rt.cancel_event = None
                        if playback_warning:
                            logger.warning("%s", playback_warning)

                        if _is_ended():
                            return _ended_response()
                        if _is_superseded():
                            return _superseded_response(pending_say)

                        if not completed or stop_event.is_set():
                            session.interrupted_say = pending_say
                            if self.muted:
                                session.state = SessionState.IDLE
                                self._notify_change()
                                return ConverseResponse(
                                    status="muted",
                                    active_session_id=self.active_session_id,
                                    active_label=self._label_for(self.active_session_id),
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint="Playback interrupted because Hub was muted.",
                                )
                            session.state = SessionState.PARKED
                            self._notify_change()
                            if not req.expect_reply:
                                return ConverseResponse(
                                    status="paused",
                                    active_session_id=self.active_session_id,
                                    active_label=self._label_for(self.active_session_id),
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint="Playback interrupted because focus switched.",
                                )
                            continue

                        already_spoke = True
                        session.interrupted_say = None
                        rt.current_say = ""
                        rt.last_spoken_turn_ts = time.monotonic()

                    if not req.expect_reply:
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="spoken_only",
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                        )

                    # -------------------- LISTEN PHASE --------------------
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)
                    if self.muted or self.paused_non_vscode or self.active_session_id != session.session_id:
                        continue

                    session.state = SessionState.LISTENING
                    stop_event = threading.Event()
                    rt.cancel_event = stop_event
                    rt.cancel_reason = ""
                    self._notify_change()

                    if req.test_audio_wav_b64 is not None:
                        try:
                            wav_in: bytes | None = base64.b64decode(req.test_audio_wav_b64)
                            rec_status = "ok"
                        except Exception as exc:
                            wav_in = None
                            rec_status = f"error:invalid test_audio_wav_b64 ({exc})"
                        rt.cancel_event = None
                    else:
                        try:
                            wav_in, rec_status = await asyncio.to_thread(
                                self._audio.record_utterance,
                                stop_event,
                                self.config.audio,
                            )
                        except Exception as exc:
                            wav_in = None
                            rec_status = f"error:{exc}"
                        finally:
                            rt.cancel_event = None

                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)

                    # Lossless State-2 interruption: discard partial audio completely!
                    if (
                        rec_status == "interrupted"
                        or stop_event.is_set()
                        or self.paused_non_vscode
                        or self.active_session_id != session.session_id
                    ):
                        wav_in = None
                        if self.muted:
                            session.state = SessionState.IDLE
                            self._notify_change()
                            return ConverseResponse(
                                status="muted",
                                active_session_id=self.active_session_id,
                                active_label=self._label_for(self.active_session_id),
                                provider_used=provider_used,
                                compliance_note=decision.reason,
                                spoken_text=pending_say,
                                hint="Listening aborted because Hub was muted.",
                            )
                        session.state = SessionState.PARKED
                        self._notify_change()
                        continue

                    if rec_status == "silence":
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="silence",
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            should_retry=True,
                            hint="No speech detected before timeout.",
                        )

                    if rec_status != "ok" or not wav_in:
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="error",
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            hint=rec_status or "Empty microphone capture.",
                        )

                    # -------------------- RECOGNIZE PHASE --------------------
                    rec_result, stt_provider = await self._recognize_with_fallback(
                        wav_in,
                        language=req.language,
                        coach_mode=req.coach_mode,
                        decision=decision,
                    )
                    provider_used = stt_provider

                    # Check again in case session ended, was superseded, or focus changed while STT was in flight
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)
                    if self.muted:
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="muted",
                            active_session_id=self.active_session_id,
                            active_label=self._label_for(self.active_session_id),
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                        )
                    if self.paused_non_vscode or self.active_session_id != session.session_id:
                        session.state = SessionState.PARKED
                        self._notify_change()
                        continue

                    if rec_result.status == "silence" or (
                        rec_result.status == "ok" and not rec_result.text.strip()
                    ):
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="silence",
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            should_retry=True,
                            hint="No speech recognized.",
                        )

                    if rec_result.status != "ok":
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="error",
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            hint=rec_result.error or f"Recognition failed ({rec_result.status}).",
                        )

                    # -------------------- LOCAL VOICE COMMANDS --------------------
                    cmd = parse_voice_command(rec_result.text)
                    if cmd.action == "exit":
                        session.enrolled_voice = False
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="exit",
                            transcript=rec_result.text,
                            detected_language=rec_result.detected_language,
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            hint="User exited voice mode.",
                        )

                    if cmd.action == "pause":
                        self.toggle_mute(True)
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="muted",
                            transcript=rec_result.text,
                            detected_language=rec_result.detected_language,
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            hint="Voice Hub paused/muted by voice command.",
                        )

                    if cmd.action == "repeat":
                        replay_text = (
                            session.interrupted_say
                            or rt.last_spoken_text
                            or pending_say
                        )
                        repeat_count += 1
                        if replay_text and req.test_audio_wav_b64 is None and repeat_count <= 3:
                            pending_say = replay_text
                            already_spoke = False
                            continue
                        # For static test_audio_wav_b64 or >3 repeats, replay once if available and return cleanly.
                        if replay_text and req.test_audio_wav_b64 is not None:
                            voice = (
                                self.config.azure.coach_voice
                                if req.coach_mode
                                else session.voice_name
                            )
                            try:
                                rep_wav, provider_used = await self._synthesize_with_fallback(
                                    replay_text, voice, decision
                                )
                                devices = self._audio.list_devices()
                                if not devices.get("outputs"):
                                    logger.warning(
                                        "Skipped repeat physical playback (no active audio output device in headless/disconnected RDP session)."
                                    )
                                else:
                                    await asyncio.to_thread(
                                        self._audio.play_wav_interruptible,
                                        rep_wav,
                                        threading.Event(),
                                        self.config.audio.chunk_ms,
                                    )
                            except Exception:
                                pass
                        session.state = SessionState.IDLE
                        self._notify_change()
                        return ConverseResponse(
                            status="repeat",
                            transcript=rec_result.text,
                            detected_language=rec_result.detected_language,
                            active_session_id=self.active_session_id,
                            active_label=session.label,
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=replay_text,
                            hint="Replayed last spoken message.",
                        )

                    if cmd.action == "switch":
                        target = self._find_session_by_identifier(cmd.target)
                        if target is not None and target.session_id != session.session_id:
                            self.pin_session(target.session_id)
                            session.state = SessionState.PARKED
                            self._notify_change()
                            return ConverseResponse(
                                status="paused",
                                transcript=rec_result.text,
                                detected_language=rec_result.detected_language,
                                active_session_id=target.session_id,
                                active_label=target.label,
                                provider_used=provider_used,
                                compliance_note=decision.reason,
                                spoken_text=pending_say,
                                hint=f"Switched focus to {target.label}.",
                                meta={
                                    "action": "switch",
                                    "target_session_id": target.session_id,
                                    "target_label": target.label,
                                },
                            )

                    # -------------------- NORMAL TRANSCRIPT --------------------
                    session.state = SessionState.BUSY
                    rt.last_spoken_turn_ts = time.monotonic()
                    self._notify_change()
                    return ConverseResponse(
                        status="ok",
                        transcript=rec_result.text,
                        detected_language=rec_result.detected_language,
                        active_session_id=self.active_session_id,
                        active_label=session.label,
                        provider_used=provider_used,
                        compliance_note=decision.reason,
                        pronunciation=rec_result.pronunciation,
                        spoken_text=pending_say,
                    )

    async def speak(self, req: SpeakRequest) -> ConverseResponse:
        """One-way TTS announcement (direct when active/high-priority, else queued FIFO)."""
        session = self.register_session(
            RegisterSessionRequest(
                session_id=req.session_id,
                cwd=req.cwd,
                claude_session_id=req.claude_session_id,
            )
        )
        decision = evaluate_workspace_compliance(req.cwd, self.config.compliance)
        session.provider = decision.provider
        session.compliance_reason = decision.reason

        if self.muted:
            return ConverseResponse(
                status="muted",
                active_session_id=self.active_session_id,
                active_label=self._label_for(self.active_session_id),
                provider_used=decision.provider.value,
                compliance_note=decision.reason,
                hint="Voice Hub is muted.",
            )

        spoken = self._compose_spoken_text(req.text, req.grammar_tip)
        if not spoken:
            return ConverseResponse(
                status="spoken_only",
                active_session_id=self.active_session_id,
                active_label=session.label,
                provider_used=decision.provider.value,
                compliance_note=decision.reason,
                spoken_text="",
            )

        is_focused = (
            not self.paused_non_vscode and self.active_session_id == session.session_id
        )
        if is_focused or req.priority == "high":
            if req.priority == "high" and not is_focused:
                self._enqueue_notice(
                    session.session_id,
                    session.cwd,
                    f"{session.label}: {spoken}",
                    voice=session.voice_name,
                )
                return ConverseResponse(
                    status="spoken_only",
                    active_session_id=self.active_session_id,
                    active_label=self._label_for(self.active_session_id),
                    provider_used=decision.provider.value,
                    compliance_note=decision.reason,
                    spoken_text=spoken,
                    meta={"queued": True},
                )
            return await self.converse(
                ConverseRequest(
                    session_id=req.session_id,
                    cwd=req.cwd,
                    say=req.text,
                    grammar_tip=req.grammar_tip,
                    expect_reply=False,
                    claude_session_id=req.claude_session_id,
                )
            )

        prefixed = f"{session.label}: {spoken}"
        self._enqueue_notice(
            session.session_id,
            session.cwd,
            prefixed,
            voice=session.voice_name,
        )
        return ConverseResponse(
            status="spoken_only",
            active_session_id=self.active_session_id,
            active_label=self._label_for(self.active_session_id),
            provider_used=decision.provider.value,
            compliance_note=decision.reason,
            spoken_text=prefixed,
            meta={"queued": True},
        )

    # ------------------------------------------------------------------
    # Background FIFO Notice & Hook Queue
    # ------------------------------------------------------------------

    def _enqueue_notice(
        self,
        session_id: str,
        cwd: str,
        text: str,
        *,
        voice: str | None = None,
    ) -> bool:
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        item = _QueuedNotice(session_id=session_id, cwd=cwd, text=cleaned, voice=voice)
        try:
            self._tts_queue.put_nowait(item)
        except asyncio.QueueFull:
            # Drop oldest notice to prevent unbounded buildup
            try:
                self._tts_queue.get_nowait()
                self._tts_queue.task_done()
            except asyncio.QueueEmpty:
                pass
            try:
                self._tts_queue.put_nowait(item)
            except asyncio.QueueFull:
                return False

        # Ensure background worker is running if inside an event loop
        try:
            asyncio.get_running_loop()
            if self._queue_task is None or self._queue_task.done():
                self.start_background_worker()
        except RuntimeError:
            pass
        self._notify_change()
        return True

    def _any_session_using_audio(self) -> bool:
        return any(
            s.state in (SessionState.LISTENING, SessionState.SPEAKING)
            for s in self.sessions.values()
        )

    async def _background_tts_loop(self) -> None:
        while not self._shutdown_requested:
            item = await self._tts_queue.get()
            try:
                await self._play_queued_notice(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background TTS item failed: %s", exc)
            finally:
                self._tts_queue.task_done()
                self._notify_change()

    async def _play_queued_notice(self, item: _QueuedNotice) -> None:
        # Never interrupt active mic or active speaker; wait until speakers/mic are idle.
        wait_deadline = time.monotonic() + 30.0
        while not self._shutdown_requested:
            if self.muted or self.paused_non_vscode:
                return
            if not self._audio_lock.locked() and not self._any_session_using_audio():
                break
            if time.monotonic() >= wait_deadline:
                return
            await asyncio.sleep(0.08)

        if self._shutdown_requested or self.muted or self.paused_non_vscode:
            return

        async with self._audio_lock:
            if (
                self._shutdown_requested
                or self.muted
                or self.paused_non_vscode
                or self._any_session_using_audio()
            ):
                return

            decision = evaluate_workspace_compliance(item.cwd, self.config.compliance)
            voice = item.voice or self.config.azure.default_voice
            stop_event = threading.Event()
            self._bg_cancel_event = stop_event
            try:
                wav, _ = await self._synthesize_with_fallback(item.text, voice, decision)
                if stop_event.is_set() or self.muted or self.paused_non_vscode:
                    return
                await asyncio.to_thread(
                    self._audio.play_wav_interruptible,
                    wav,
                    stop_event,
                    self.config.audio.chunk_ms,
                )
            finally:
                if self._bg_cancel_event is stop_event:
                    self._bg_cancel_event = None

    # ------------------------------------------------------------------
    # Claude Code Stop & Notification Hooks
    # ------------------------------------------------------------------

    def _record_stop_hash(self, key: tuple[str, str]) -> bool:
        """Return False if `key` was already spoken recently; otherwise record and return True."""
        if key in self._stop_hash_set:
            return False
        if len(self._stop_hash_order) == self._stop_hash_order.maxlen:
            evicted = self._stop_hash_order.popleft()
            self._stop_hash_set.discard(evicted)
        self._stop_hash_order.append(key)
        self._stop_hash_set.add(key)
        return True

    async def _summarize_and_enqueue_stop(
        self,
        session_key: str,
        cwd: str,
        label: str,
        voice: str,
        text: str,
        hash_key: tuple[str, str],
    ) -> None:
        """Background task: summarize Stop-hook text and enqueue it to the FIFO TTS queue."""
        try:
            if self._shutdown_requested or self.muted:
                return
            summary = await self._summarizer.summarize(text)
            if self._shutdown_requested or self.muted or not summary:
                return
            self._record_stop_hash(hash_key)
            spoken = f"{label}: {summary}"
            self._enqueue_notice(session_key, cwd, spoken, voice=voice)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Async Stop-hook summarization failed: %s", exc)
        finally:
            self._stop_hash_inflight.discard(hash_key)

    async def handle_stop_hook(self, req: StopHookRequest) -> dict[str, Any]:
        """Handle Claude Code Stop hook immediately (<5ms) and run summarization asynchronously."""
        matched = self._find_session_for_hook(req.session_id, req.cwd)
        is_enrolled = matched is not None and matched.enrolled_voice

        if not is_enrolled and not self.config.hub.speak_on_stop_all_sessions:
            return {"queued": False, "status": "skipped", "reason": "session_not_enrolled"}

        if req.already_used_voice_tool:
            return {"queued": False, "status": "skipped", "reason": "already_used_voice_tool"}

        if self.muted:
            return {"queued": False, "status": "skipped", "reason": "muted"}

        if matched is not None:
            rt = self._runtimes[matched.session_id]
            if (
                rt.last_spoken_turn_ts > 0.0
                and (time.monotonic() - rt.last_spoken_turn_ts)
                < self.config.hub.stop_dedup_window_sec
            ):
                return {"queued": False, "status": "skipped", "reason": "within_dedup_window"}

        normalized = _normalize_for_hash(req.text)
        if not normalized:
            return {"queued": False, "status": "skipped", "reason": "empty_text"}

        session_key = (
            matched.session_id
            if matched is not None
            else (req.session_id or _canonical_cwd_key(req.cwd))
        )
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        hash_key = (session_key, digest)
        if hash_key in self._stop_hash_set or hash_key in self._stop_hash_inflight:
            return {"queued": False, "status": "skipped", "reason": "duplicate_text"}

        label = matched.label if matched is not None else _workspace_name_from_cwd(req.cwd)
        voice = matched.voice_name if matched is not None else self.config.azure.default_voice

        self._stop_hash_inflight.add(hash_key)
        task = asyncio.create_task(
            self._summarize_and_enqueue_stop(
                session_key=session_key,
                cwd=req.cwd,
                label=label,
                voice=voice,
                text=req.text,
                hash_key=hash_key,
            ),
            name=f"codewhisper-stop-summarize-{session_key}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

        return {
            "queued": True,
            "status": "scheduled",
            "reason": "scheduled",
            "label": label,
        }

    async def handle_notification_hook(self, req: NotificationHookRequest) -> dict[str, Any]:
        """Handle Claude Code Notification hook by enqueuing a concise alert."""
        if not self.config.hub.speak_on_notification:
            return {"status": "skipped", "reason": "notifications_disabled"}

        if self.muted:
            return {"status": "skipped", "reason": "muted"}

        matched = self._find_session_for_hook(req.session_id, req.cwd)
        is_allowed = (
            self.config.hub.speak_on_stop_all_sessions
            or (
                matched is not None
                and (
                    matched.enrolled_voice
                    or matched.session_id == self.active_session_id
                )
            )
        )
        if not is_allowed:
            return {"status": "skipped", "reason": "session_not_enrolled"}

        raw_msg = (req.message or req.title or req.notification_type or "confirmation").strip()
        short_msg = sanitize_for_speech(raw_msg, max_chars=140)
        label = matched.label if matched is not None else _workspace_name_from_cwd(req.cwd)
        voice = matched.voice_name if matched is not None else self.config.azure.default_voice
        notice = f"{label} needs your confirmation: {short_msg}"

        session_key = matched.session_id if matched is not None else req.session_id
        self._enqueue_notice(session_key, req.cwd, notice, voice=voice)
        return {
            "status": "queued",
            "label": label,
            "spoken_text": notice,
            "queue_depth": self._tts_queue.qsize(),
        }

    # ------------------------------------------------------------------
    # Status Snapshot
    # ------------------------------------------------------------------

    def get_status(self) -> HubStatusResponse:
        return HubStatusResponse(
            version=__version__,
            pid=os.getpid(),
            port=self.port,
            muted=self.muted,
            follow_focus=self.follow_focus,
            paused_non_vscode=self.paused_non_vscode,
            active_session_id=self.active_session_id,
            pinned_session_id=self.pinned_session_id,
            foreground_title=self.foreground_title,
            foreground_workspace=self.foreground_workspace,
            azure_ready=self._azure_provider.is_ready(),
            azure_region=self.config.azure.region,
            sessions=[s.model_copy(deep=True) for s in self.sessions.values()],
            queue_depth=self._tts_queue.qsize(),
        )


# Alias for callers referencing the state machine by its descriptive name.
VoiceHubStateMachine = VoiceHubEngine
