"""Voice Hub multi-window state machine, Follow-Focus switching, and audio arbitration."""

from __future__ import annotations

import asyncio
import base64
import collections
import ctypes
import hashlib
import json
import logging
import os
import re
import socket as socket_mod
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from codewhisper import __version__
from codewhisper.config import (
    DEFAULT_VOICE_PRESETS,
    CodeWhisperConfig,
    VoicePreset,
    evaluate_workspace_compliance,
    persist_voice_settings,
)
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
    StartVoiceRequest,
    StopHookRequest,
    VoicePresetInfo,
    VoiceSwitchControlRequest,
    VSCodeFocusRequest,
)
from codewhisper.speech.audio_io import AudioDeviceManager, generate_chime_wav
from codewhisper.speech.azure_speech import AzureSpeechProvider
from codewhisper.speech.base import SpeechProvider
from codewhisper.speech.local_fallback import LocalFallbackProvider

logger = logging.getLogger(__name__)

_EDGE_PUNCT_RE = re.compile(r"^[\s.,!?;:。，！？；：\"'‘’“”()（）]+|[\s.,!?;:。，！？；：\"'‘’“”()（）]+$")
_SWITCH_CMD_RE = re.compile(r"^(?:switch\s+to|切换到|切到)\s*(.+)$", re.IGNORECASE)

_EXIT_PHRASES = frozenset({
    "exit voice",
    "stop voice",
    "close voice",
    "close voice mode",
    "quit voice",
    "end voice",
    "turn off voice",
    "退出语音",
    "关闭语音",
    "结束语音",
    "挂断",
})
_PAUSE_PHRASES = frozenset({"pause voice", "暂停语音", "静音"})
_REPEAT_PHRASES = frozenset({"repeat", "say that again", "刚才说到哪了", "再说一遍"})

_WIN_CLAUDE_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\(?:LOCAL\\)?cc-msg-[0-9a-f]{32}$")
_POSIX_CLAUDE_SOCK_RE = re.compile(r"^/[^\x00\r\n]*/cc-msg-[0-9a-f]{32}(?:\.sock)?$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

CLAUDE_DEFAULT_BLANK_TAB_LABELS = frozenset({"claude code", "claude"})
_CLAUDE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_CLAUDE_PROJECT_SLUG_RE = re.compile(r"[^a-zA-Z0-9]")
_CLAUDE_SIDECAR_MAX_BYTES = 64 * 1024
_CLAUDE_JSONL_TAIL_BYTES = 256 * 1024
_CLAUDE_JSONL_EXPANDED_TAIL_BYTES = 4 * 1024 * 1024
_CLAUDE_META_RESOLVE_TIMEOUT_SEC = 1.5


def _is_safe_path_under(path: Path, root: Path) -> bool:
    """Reject symlinks and verify `path` resolves inside `root`."""
    try:
        if path.is_symlink():
            return False
        resolved_root = root.resolve()
        resolved_path = path.resolve()
        return resolved_path.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def _resolve_claude_project_dir(cwd: str, projects_root: Path) -> Path | None:
    """Resolve `~/.claude/projects/<slug>` for `cwd`, with case-insensitive fallback on Windows."""
    cleaned = (cwd or "").strip()
    if not cleaned:
        return None
    try:
        if not projects_root.is_dir():
            return None
    except OSError:
        return None

    trimmed = cleaned.rstrip("/\\")
    if not trimmed:
        trimmed = cleaned
    slug = _CLAUDE_PROJECT_SLUG_RE.sub("-", trimmed)
    if not slug:
        return None

    direct = projects_root / slug
    try:
        if direct.is_dir() and _is_safe_path_under(direct, projects_root):
            return direct
    except OSError:
        pass

    # Fallback: normalize path separators / drive-root variant / case-insensitive match
    candidates = {slug.lower()}
    untrimmed_slug = _CLAUDE_PROJECT_SLUG_RE.sub("-", cleaned).lower()
    if untrimmed_slug:
        candidates.add(untrimmed_slug)
    try:
        norm = os.path.normpath(cleaned).rstrip("/\\")
        if norm:
            candidates.add(_CLAUDE_PROJECT_SLUG_RE.sub("-", norm).lower())
    except OSError:
        pass

    try:
        for entry in projects_root.iterdir():
            if (
                entry.name.lower() in candidates
                and entry.is_dir()
                and _is_safe_path_under(entry, projects_root)
            ):
                return entry
    except OSError:
        pass
    return None


def _scan_jsonl_titles(jsonl_path: Path, file_size: int, max_tail_bytes: int) -> tuple[str, bool]:
    """Scan up to `max_tail_bytes` from the end of `jsonl_path` for custom-title / ai-title."""
    resolved_title = ""
    has_user_title = False
    with open(jsonl_path, "rb") as fh:
        if file_size > max_tail_bytes:
            fh.seek(file_size - max_tail_bytes)
            # Drop potentially truncated leading partial line
            fh.readline()
        chunk = fh.read().decode("utf-8", errors="replace")
    for line in chunk.splitlines():
        if '"custom-title"' not in line and '"ai-title"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        rec_type = rec.get("type")
        if rec_type == "custom-title":
            val = rec.get("customTitle")
            if isinstance(val, str) and val.strip():
                resolved_title = val.strip()
                has_user_title = True
        elif rec_type == "ai-title" and not has_user_title:
            val = rec.get("aiTitle")
            if isinstance(val, str) and val.strip():
                resolved_title = val.strip()
    return (resolved_title, has_user_title)


def resolve_claude_session_meta(
    cwd: str,
    claude_session_id: str | None,
    *,
    claude_projects_dir: Path | None = None,
) -> tuple[str, bool]:
    """Resolve `(title, has_transcript)` for a Claude Code session from local `~/.claude/projects`.

    Resolution precedence mirrors Claude Code's own VS Code tab title logic:
      1. `<proj_dir>/<sid>/custom-title.json` -> `customTitle` (highest priority, bounded <= 64 KiB).
      2. `<proj_dir>/<sid>.jsonl` -> latest `custom-title` record (takes precedence over `ai-title`),
         otherwise latest `ai-title` record. Scans the last 256 KiB first, expanding up to 4 MiB if a
         large burst of tool output pushed the title out of the 256 KiB tail.
      3. Brand-new blank tabs have neither a title nor a non-empty transcript (`("", False)`).

    Rejects symlinks / path traversal and never raises on filesystem or JSON parsing errors.
    """
    if not claude_session_id or not isinstance(claude_session_id, str):
        return ("", False)
    sid = claude_session_id.strip()
    if not _CLAUDE_SESSION_ID_RE.fullmatch(sid):
        return ("", False)

    projects_root = claude_projects_dir if claude_projects_dir is not None else (Path.home() / ".claude" / "projects")
    proj_dir = _resolve_claude_project_dir(cwd, projects_root)
    if proj_dir is None:
        return ("", False)

    custom_title = ""
    sid_dir = proj_dir / sid
    sidecar = sid_dir / "custom-title.json"
    try:
        if (
            _is_safe_path_under(sid_dir, projects_root)
            and _is_safe_path_under(sidecar, projects_root)
            and sidecar.is_file()
            and sidecar.stat().st_size <= _CLAUDE_SIDECAR_MAX_BYTES
        ):
            raw = sidecar.read_text(encoding="utf-8", errors="replace")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                val = parsed.get("customTitle")
                if isinstance(val, str) and val.strip():
                    custom_title = val.strip()
    except (OSError, ValueError, TypeError):
        pass

    jsonl_path = proj_dir / f"{sid}.jsonl"
    has_transcript = False
    file_size = 0
    try:
        if _is_safe_path_under(jsonl_path, projects_root) and jsonl_path.is_file():
            file_size = jsonl_path.stat().st_size
            has_transcript = file_size > 0
    except OSError:
        has_transcript = False

    if custom_title:
        return (custom_title, has_transcript)

    if not has_transcript:
        return ("", False)

    resolved_title = ""
    try:
        resolved_title, has_user_title = _scan_jsonl_titles(
            jsonl_path,
            file_size,
            _CLAUDE_JSONL_TAIL_BYTES,
        )
        # If a >256 KiB burst of tool output pushed the title record past the fast tail window
        # (or we only saw an ai-title and want to catch an earlier custom-title up to 4 MiB), expand once.
        if (not resolved_title or not has_user_title) and file_size > _CLAUDE_JSONL_TAIL_BYTES:
            expanded_title, expanded_user = _scan_jsonl_titles(
                jsonl_path,
                file_size,
                _CLAUDE_JSONL_EXPANDED_TAIL_BYTES,
            )
            if expanded_title and (expanded_user or not resolved_title):
                resolved_title = expanded_title
    except OSError:
        pass

    return (resolved_title, has_transcript)


def _titles_match_vscode_tab(session_title: str, vscode_tab_label: str) -> bool:
    """Compare a Claude session title against a VS Code tab label, supporting VS Code ellipsis truncation."""
    norm_sess = re.sub(r"\s+", " ", (session_title or "").strip()).lower()
    norm_tab = re.sub(r"\s+", " ", (vscode_tab_label or "").strip()).lower()
    if not norm_sess or not norm_tab:
        return False
    if norm_sess == norm_tab:
        return True

    # VS Code's Claude Code extension truncates tab labels >25 chars to 24 chars + "…" (`GBe(title)`).
    if norm_tab.endswith("\u2026"):
        prefix = norm_tab[:-1].rstrip()
    elif norm_tab.endswith("..."):
        prefix = norm_tab[:-3].rstrip()
    else:
        return False
    return len(prefix) >= 6 and norm_sess.startswith(prefix)


def _is_valid_claude_messaging_socket(pipe_path: str | None) -> bool:
    """Strictly validate Claude Code messaging socket path to prevent arbitrary file writes."""
    if not pipe_path or not isinstance(pipe_path, str):
        return False
    cleaned = pipe_path.strip()
    if os.name == "nt":
        return bool(_WIN_CLAUDE_PIPE_RE.fullmatch(cleaned))
    if ".." in cleaned:
        return False
    return bool(_POSIX_CLAUDE_SOCK_RE.fullmatch(cleaned))


def _sanitize_start_voice_prompt(prompt: str | None) -> str:
    """Sanitize injected voice start prompt: strip control characters, bound length, default /voice."""
    if not prompt or not isinstance(prompt, str):
        return "/voice"
    cleaned = _CONTROL_CHARS_RE.sub(" ", prompt).strip()
    if not cleaned:
        return "/voice"
    return cleaned[:200]


def _wait_windows_named_pipe(pipe_path: str, timeout_ms: int) -> None:
    """Bounded Win32 WaitNamedPipeW check so opening a stuck pipe cannot block indefinitely."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    kernel32.WaitNamedPipeW.restype = ctypes.c_bool
    if not kernel32.WaitNamedPipeW(pipe_path, max(1, int(timeout_ms))):
        raise OSError(f"Named pipe unavailable or busy (err={ctypes.get_last_error()})")


def _inject_claude_pipe_message(
    pipe_path: str,
    token: str,
    prompt: str,
    timeout_ms: int = 800,
) -> None:
    """Write auth + user message JSON lines into Claude Code's native messaging pipe/socket."""
    if not _is_valid_claude_messaging_socket(pipe_path):
        raise ValueError("Invalid Claude messaging socket path")
    if not token or not token.strip() or _CONTROL_CHARS_RE.search(token):
        raise ValueError("Invalid or missing Claude messaging token")
    cleaned_path = pipe_path.strip()
    safe_prompt = _sanitize_start_voice_prompt(prompt)
    payload = (
        json.dumps({"type": "auth", "token": token.strip()}, separators=(",", ":"))
        + "\n"
        + json.dumps(
            {"type": "user", "message": {"role": "user", "content": safe_prompt}},
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")

    if os.name == "nt":
        _wait_windows_named_pipe(cleaned_path, timeout_ms)
        with open(cleaned_path, "wb", buffering=0) as pipe:
            pipe.write(payload)
        return

    af_unix = getattr(socket_mod, "AF_UNIX", None)
    if af_unix is None:
        raise OSError("Unix domain sockets are unsupported on this platform")
    with socket_mod.socket(af_unix, socket_mod.SOCK_STREAM) as sock:
        sock.settimeout(max(0.1, timeout_ms / 1000.0))
        sock.connect(cleaned_path)
        sock.sendall(payload)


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
    registered_ts: float = field(default_factory=time.time)
    # Stored strictly in memory; NEVER placed on SessionInfo or returned in /status.
    messaging_socket: str | None = None
    messaging_token: str | None = None

    @property
    def can_start_voice(self) -> bool:
        return bool(
            self.messaging_socket
            and self.messaging_token
            and _is_valid_claude_messaging_socket(self.messaging_socket)
        )


@dataclass
class _QueuedNotice:
    session_id: str
    cwd: str
    text: str
    voice: str | None = None


@dataclass
class _VSCodeWindowState:
    window_id: str
    workspace_path: str = ""
    workspace_name: str = ""
    window_focused: bool = False
    has_claude_tabs: bool = False
    claude_visible: bool = False
    active_claude_tab_label: str = ""
    visible_claude_tabs: list[str] = field(default_factory=list)
    all_claude_tab_labels: list[str] = field(default_factory=list)
    overlay_suppressed: bool = True
    last_seen_ts: float = 0.0
    seq: int = 0


_COMPANION_TTL_SEC = 15.0
_BLUR_DEBOUNCE_SEC = 0.15
_REPLAY_CUTOFF_SEC = 15.0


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
        config_path: Path | None = None,
        claude_projects_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.port = port if port is not None else config.hub.port
        self._config_path = config_path
        self._claude_projects_dir = claude_projects_dir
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
        self._voice_override: str | None = None

        self.muted: bool = False
        self.follow_focus: bool = config.hub.follow_focus
        self.paused_non_vscode: bool = False
        self.paused_hidden_claude: bool = False
        self.active_session_id: str | None = None
        self.pinned_session_id: str | None = None
        self.foreground_title: str = ""
        self.foreground_workspace: str = ""

        # VS Code companion multi-window tracking & blur debounce
        self._vscode_windows: dict[str, _VSCodeWindowState] = {}
        self._focus_seq: int = 0
        self._blur_debounce_handle: asyncio.TimerHandle | None = None
        self._blur_debounce_seq: int = 0
        self._companion_ttl_sec: float = _COMPANION_TTL_SEC
        self._blur_debounce_sec: float = _BLUR_DEBOUNCE_SEC
        self._replay_cutoff_sec: float = _REPLAY_CUTOFF_SEC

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
        self._cancel_blur_debounce()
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

        if hasattr(self._audio, "close"):
            try:
                self._audio.close()
            except Exception as exc:
                logger.debug("Ignoring error closing AudioDeviceManager: %s", exc)
        if hasattr(self._azure_provider, "aclose"):
            try:
                await self._azure_provider.aclose()
            except Exception as exc:
                logger.debug("Ignoring error closing AzureSpeechProvider: %s", exc)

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

    def _assign_voice(self, exclude_session_id: str | None = None) -> str:
        if self._voice_override:
            return self._voice_override
        pool = self.config.hub.voice_pool or [self.config.azure.default_voice]
        used = {
            s.voice_name
            for s in self.sessions.values()
            if s.enrolled_voice and s.session_id != exclude_session_id
        }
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
        """Ensure multiple enrolled sessions sharing the same workspace are labeled `Name#1`, `Name#2`, ..."""
        ws_key = workspace_name.lower()
        same_ws = [
            s
            for s in self.sessions.values()
            if s.workspace_name.lower() == ws_key and s.enrolled_voice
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

    def _update_runtime_messaging(
        self,
        rt: _SessionRuntime,
        messaging_socket: str | None,
        messaging_token: str | None,
    ) -> None:
        """Store validated in-memory Claude messaging pipe metadata without ever logging the token."""
        if messaging_socket and messaging_token:
            cleaned_sock = messaging_socket.strip()
            cleaned_tok = _CONTROL_CHARS_RE.sub("", messaging_token).strip()
            if (
                cleaned_tok
                and cleaned_tok == messaging_token.strip()
                and _is_valid_claude_messaging_socket(cleaned_sock)
            ):
                rt.messaging_socket = cleaned_sock
                rt.messaging_token = cleaned_tok
            else:
                logger.warning("Ignoring invalid Claude messaging socket or token during registration")

    def register_session(self, req: RegisterSessionRequest) -> SessionInfo:
        """Register a new window session or update an existing one."""
        now = time.time()
        decision = evaluate_workspace_compliance(req.cwd, self.config.compliance)
        workspace_name = _workspace_name_from_cwd(req.cwd)
        ws_key = workspace_name.lower()

        existing = self.sessions.get(req.session_id)
        if existing is not None:
            was_enrolled = existing.enrolled_voice
            existing.cwd = req.cwd
            existing.workspace_name = workspace_name
            existing.provider = decision.provider
            existing.compliance_reason = decision.reason
            existing.last_seen_ts = now
            if req.claude_session_id:
                existing.claude_session_id = req.claude_session_id
            # Upgrade standby -> enrolled when req.enrolled_voice is True,
            # NEVER downgrade an already-enrolled session back to standby.
            if req.enrolled_voice:
                existing.enrolled_voice = True
            rt = self._runtimes.get(req.session_id)
            if rt is not None:
                self._update_runtime_messaging(rt, req.messaging_socket, req.messaging_token)
            if not was_enrolled and existing.enrolled_voice:
                # Reassign voice from the enrolled pool so standby sessions never steal pool[0].
                existing.voice_name = self._assign_voice(exclude_session_id=existing.session_id)
                if rt is not None and rt.tab_index == 0:
                    next_idx = self._workspace_counters.get(ws_key, 0) + 1
                    self._workspace_counters[ws_key] = next_idx
                    rt.tab_index = next_idx
                self._rebalance_workspace_labels(workspace_name)
                self._maybe_activate_enrolled_session(existing, ws_key)
            self._notify_change()
            return existing

        enrolled_voice = bool(req.enrolled_voice)
        existing_same_ws_enrolled = [
            s
            for s in self.sessions.values()
            if s.workspace_name.lower() == ws_key and s.enrolled_voice
        ]

        if enrolled_voice:
            next_idx = self._workspace_counters.get(ws_key, 0) + 1
            self._workspace_counters[ws_key] = next_idx
        else:
            next_idx = 0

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
        elif enrolled_voice and existing_same_ws_enrolled:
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
            enrolled_voice=enrolled_voice,
            provider=decision.provider,
            compliance_reason=decision.reason,
            last_seen_ts=now,
        )
        rt = _SessionRuntime(tab_index=next_idx, registered_ts=now)
        self._update_runtime_messaging(rt, req.messaging_socket, req.messaging_token)
        self.sessions[req.session_id] = info
        self._runtimes[req.session_id] = rt

        if enrolled_voice and existing_same_ws_enrolled and not (req.label_hint and req.label_hint.strip()):
            self._rebalance_workspace_labels(workspace_name)

        # Standby sessions (enrolled_voice=False) must NEVER activate or disturb active voice routing.
        if info.enrolled_voice:
            self._maybe_activate_enrolled_session(info, ws_key)

        self._notify_change()
        return info

    def _maybe_activate_enrolled_session(self, info: SessionInfo, ws_key: str) -> None:
        """Activate and/or bind tab_label for an enrolled session when safe under focus state."""
        focused_win = self._get_focused_companion_window()
        if self._is_companion_fresh():
            # With a fresh companion, never hijack active_session_id or steal tab labels when
            # no window is focused, Claude is covered/hidden, workspace mismatches, or the active
            # tab label is already owned by another live session.
            if (
                focused_win is not None
                and focused_win.window_focused
                and (focused_win.claude_visible or not focused_win.has_claude_tabs)
                and self._window_matches_session(focused_win, info)
            ):
                active_tab = (focused_win.active_claude_tab_label or "").strip()
                ws_sessions = self._sessions_for_window(focused_win, enrolled_only=True)
                tab_owned_by_other = bool(active_tab) and self._tab_label_owned_by_other(
                    active_tab,
                    info,
                    ws_sessions,
                )
                if (
                    self.active_session_id is None
                    and not self.paused_non_vscode
                    and not self.paused_hidden_claude
                    and not tab_owned_by_other
                ):
                    self.active_session_id = info.session_id

                if focused_win.claude_visible and active_tab and not tab_owned_by_other:
                    other_active_on_diff_tab = any(
                        other.session_id != info.session_id
                        and other.session_id == self.active_session_id
                        and other.tab_label.strip().lower() != active_tab.lower()
                        for other in ws_sessions
                    )
                    if (
                        info.session_id == self.active_session_id
                        or (self.active_session_id is None and not other_active_on_diff_tab)
                        or not other_active_on_diff_tab
                    ):
                        self._maybe_bind_session_tab_label(info, focused_win)
        else:
            # Legacy Win32 path (no fresh companion): activate if matching or unknown foreground
            if (
                self.active_session_id is None
                and not self.paused_non_vscode
                and not self.paused_hidden_claude
            ):
                if (
                    not self.foreground_workspace
                    or self.foreground_workspace.lower() == ws_key
                ):
                    self.active_session_id = info.session_id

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
        enrolled = [s for s in self.sessions.values() if s.enrolled_voice]
        if not enrolled:
            return None
        if self.foreground_workspace:
            matched = self._match_session_for_workspace(self.foreground_workspace)
            if matched is not None:
                return matched.session_id
        best = max(
            enrolled,
            key=lambda s: (s.last_converse_ts, s.last_seen_ts),
        )
        return best.session_id

    def _match_session_for_workspace(self, workspace_name: str) -> SessionInfo | None:
        ws_lower = (workspace_name or "").strip().lower()
        if not ws_lower:
            return None
        matches = [
            s
            for s in self.sessions.values()
            if s.enrolled_voice and s.workspace_name.lower() == ws_lower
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

    def _find_session_by_identifier(
        self,
        identifier: str,
        *,
        enrolled_only: bool = False,
    ) -> SessionInfo | None:
        query = (identifier or "").strip()
        if not query:
            return None
        if query in self.sessions:
            return self.sessions[query]
        q_lower = query.lower()
        enrolled = [s for s in self.sessions.values() if s.enrolled_voice]
        pools: list[list[SessionInfo]] = (
            [enrolled]
            if enrolled_only
            else [enrolled, [s for s in self.sessions.values() if not s.enrolled_voice]]
        )
        for pool in pools:
            for sess in pool:
                if sess.label.lower() == q_lower:
                    return sess
            for sess in pool:
                if sess.workspace_name.lower() == q_lower:
                    return sess
            for sess in pool:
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
    # Pause Predicate & Companion Multi-Window Focus Aggregation
    # ------------------------------------------------------------------

    def _is_turn_paused(self, session_id: str) -> bool:
        self._prune_stale_companion_windows()
        return (
            self.muted
            or self.paused_non_vscode
            or self.paused_hidden_claude
            or self.active_session_id != session_id
        )

    def _cancel_blur_debounce(self) -> None:
        handle = self._blur_debounce_handle
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass
            self._blur_debounce_handle = None

    def _prune_stale_companion_windows(self) -> list[_VSCodeWindowState]:
        """Remove expired companion windows; clear paused_hidden_claude if companion went stale."""
        now = time.monotonic()
        stale_ids = [
            wid
            for wid, ws in self._vscode_windows.items()
            if (now - ws.last_seen_ts) > self._companion_ttl_sec
        ]
        for wid in stale_ids:
            self._vscode_windows.pop(wid, None)

        fresh = list(self._vscode_windows.values())
        if not fresh and self.paused_hidden_claude:
            self.paused_hidden_claude = False
            if self.active_session_id and not self.muted and not self.paused_non_vscode:
                self._wake_session(self.active_session_id)
        return fresh

    def _is_companion_fresh(self) -> bool:
        return bool(self._prune_stale_companion_windows())

    def _get_focused_companion_window(self) -> _VSCodeWindowState | None:
        fresh = self._prune_stale_companion_windows()
        focused = [w for w in fresh if w.window_focused]
        if not focused:
            return None
        return max(focused, key=lambda w: w.seq)

    @staticmethod
    def _window_workspace_name(win: _VSCodeWindowState) -> str:
        if win.workspace_name and win.workspace_name.strip():
            return win.workspace_name.strip()
        if win.workspace_path and win.workspace_path.strip():
            return _workspace_name_from_cwd(win.workspace_path)
        return ""

    def _window_matches_session(self, win: _VSCodeWindowState, sess: SessionInfo) -> bool:
        if win.workspace_path and win.workspace_path.strip():
            win_canon = _canonical_cwd_key(win.workspace_path)
            sess_canon = _canonical_cwd_key(sess.cwd)
            if win_canon and sess_canon and win_canon == sess_canon:
                return True
        win_ws = self._window_workspace_name(win).lower()
        if win_ws and sess.workspace_name.lower() == win_ws:
            return True
        return False

    def _sessions_for_window(
        self,
        win: _VSCodeWindowState,
        *,
        enrolled_only: bool = False,
    ) -> list[SessionInfo]:
        return [
            s
            for s in self.sessions.values()
            if (not enrolled_only or s.enrolled_voice) and self._window_matches_session(win, s)
        ]

    def _tab_label_owned_by_other(
        self,
        tab_label: str,
        sess: SessionInfo,
        workspace_sessions: list[SessionInfo],
    ) -> bool:
        target = tab_label.strip().lower()
        if not target:
            return False
        return any(
            other.session_id != sess.session_id and other.tab_label.strip().lower() == target
            for other in workspace_sessions
        )

    def _maybe_bind_session_tab_label(
        self,
        sess: SessionInfo,
        win: _VSCodeWindowState,
    ) -> None:
        """Bind `sess.tab_label` without ever stealing another live session's tab label."""
        if not win.window_focused or not win.claude_visible:
            return
        active_tab = (win.active_claude_tab_label or "").strip()
        if not active_tab:
            return
        if not self._window_matches_session(win, sess):
            return

        ws_sessions = self._sessions_for_window(win, enrolled_only=True)
        if self._tab_label_owned_by_other(active_tab, sess, ws_sessions):
            return

        # Rename detection: if this active session's previous tab_label disappeared from
        # all_claude_tab_labels and active_tab is unbound, rebind cleanly.
        if sess.tab_label:
            if sess.tab_label.strip().lower() == active_tab.lower():
                return
            all_lower = {lbl.strip().lower() for lbl in win.all_claude_tab_labels if lbl.strip()}
            if (
                sess.session_id == self.active_session_id
                and all_lower
                and sess.tab_label.strip().lower() not in all_lower
            ):
                sess.tab_label = active_tab
            return

        # Keep _maybe_bind_session_tab_label reusable from both register_session() and converse()
        # (including first-turn converse() where last_converse_ts was just initialized).
        if sess.session_id == self.active_session_id or self.active_session_id is None:
            sess.tab_label = active_tab

    def _match_session_for_vscode_window(
        self,
        win: _VSCodeWindowState,
    ) -> SessionInfo | None:
        """Resolve which session belongs to the focused VS Code window & active Claude tab.

        Priority:
          1. Exact case-insensitive match on `session.tab_label == active_claude_tab_label`
          2. Exact case-insensitive match on `session.label == active_claude_tab_label`
          3. Workspace fallback ONLY among unbound (`tab_label == ""`) sessions.
             If `active_claude_tab_label` is non-empty and all sessions in the workspace are
             already bound to other tabs, return None (pausing enrolled tabs when user moves
             to an unenrolled tab).
        """
        ws_sessions = self._sessions_for_window(win, enrolled_only=True)
        if not ws_sessions:
            return None

        active_tab = (win.active_claude_tab_label or "").strip()
        active_tab_lower = active_tab.lower()

        if active_tab_lower:
            # 1. Exact match on bound tab_label
            tab_matches = [
                s for s in ws_sessions if s.tab_label.strip().lower() == active_tab_lower
            ]
            if tab_matches:
                return max(tab_matches, key=lambda s: (s.last_converse_ts, s.last_seen_ts))

            # Rename detection: if currently active session in this workspace had its old tab_label
            # disappear from all_claude_tab_labels and active_tab is unbound, rebind it.
            all_lower = {lbl.strip().lower() for lbl in win.all_claude_tab_labels if lbl.strip()}
            if all_lower and self.active_session_id:
                cur_active = next(
                    (s for s in ws_sessions if s.session_id == self.active_session_id),
                    None,
                )
                if (
                    cur_active is not None
                    and cur_active.tab_label
                    and cur_active.tab_label.strip().lower() not in all_lower
                    and not self._tab_label_owned_by_other(active_tab, cur_active, ws_sessions)
                ):
                    cur_active.tab_label = active_tab
                    return cur_active

            # 2. Exact match on session.label
            label_matches = [
                s for s in ws_sessions if s.label.strip().lower() == active_tab_lower
            ]
            if label_matches:
                chosen = max(label_matches, key=lambda s: (s.last_converse_ts, s.last_seen_ts))
                if not chosen.tab_label and not self._tab_label_owned_by_other(active_tab, chosen, ws_sessions):
                    chosen.tab_label = active_tab
                return chosen

            # 3. Unbound fallback only
            unbound = [s for s in ws_sessions if not s.tab_label.strip()]
            if not unbound:
                return None

            chosen = self._pick_preferred_in_list(unbound)
            if (
                chosen is not None
                and (len(unbound) == 1 or chosen.session_id == self.active_session_id)
                and not self._tab_label_owned_by_other(active_tab, chosen, ws_sessions)
            ):
                chosen.tab_label = active_tab
            return chosen

        # No active_claude_tab_label (e.g. sidebar-only mode): match workspace normally
        return self._pick_preferred_in_list(ws_sessions)

    def _pick_preferred_in_list(self, candidates: list[SessionInfo]) -> SessionInfo | None:
        if not candidates:
            return None
        if self.pinned_session_id:
            for sess in candidates:
                if sess.session_id == self.pinned_session_id:
                    return sess
        if any(s.last_converse_ts > 0.0 for s in candidates):
            return max(candidates, key=lambda s: s.last_converse_ts)
        return candidates[0]

    def _apply_blur_pause(self, expected_seq: int) -> None:
        """Finalize paused_non_vscode after blur debounce if no VS Code window regained focus."""
        self._blur_debounce_handle = None
        if self._shutdown_requested or expected_seq != self._blur_debounce_seq:
            return
        if not self.follow_focus:
            return
        focused_win = self._get_focused_companion_window()
        if focused_win is not None:
            return
        self.paused_non_vscode = True
        self._cancel_background_audio()
        if self.active_session_id:
            self._preempt_session_for_switch(
                self.active_session_id,
                reason="non_vscode",
            )
        self._notify_change()

    def _schedule_blur_debounce(self) -> None:
        self._cancel_blur_debounce()
        self._blur_debounce_seq += 1
        seq = self._blur_debounce_seq
        try:
            loop = asyncio.get_running_loop()
            self._blur_debounce_handle = loop.call_later(
                self._blur_debounce_sec,
                self._apply_blur_pause,
                seq,
            )
        except RuntimeError:
            # Synchronous context without an active event loop: apply immediately.
            self._apply_blur_pause(seq)

    def on_vscode_focus(self, req: VSCodeFocusRequest) -> dict[str, Any]:
        """Process a VS Code companion extension focus/tab-visibility snapshot."""
        now = time.monotonic()
        self._focus_seq += 1
        seq = self._focus_seq

        state = _VSCodeWindowState(
            window_id=req.window_id,
            workspace_path=req.workspace_path,
            workspace_name=req.workspace_name or _workspace_name_from_cwd(req.workspace_path),
            window_focused=req.window_focused,
            has_claude_tabs=req.has_claude_tabs,
            claude_visible=req.claude_visible,
            active_claude_tab_label=req.active_claude_tab_label,
            visible_claude_tabs=list(req.visible_claude_tabs),
            all_claude_tab_labels=list(req.all_claude_tab_labels),
            overlay_suppressed=req.overlay_suppressed,
            last_seen_ts=now,
            seq=seq,
        )
        if req.window_focused:
            for other_id, other_state in self._vscode_windows.items():
                if other_id != req.window_id and other_state.window_focused:
                    other_state.window_focused = False

        self._vscode_windows[req.window_id] = state
        self._prune_stale_companion_windows()

        focused_win = self._get_focused_companion_window()

        if not self.follow_focus:
            if focused_win is not None:
                self._cancel_blur_debounce()
                ws_name = self._window_workspace_name(focused_win)
                if ws_name:
                    self.foreground_workspace = ws_name
            self._notify_change()
            return self._vscode_focus_ack()

        if focused_win is None:
            # No VS Code window currently reports focused=True. Debounce 150ms to absorb
            # Window A blur arriving just before Window B focus.
            if not self.paused_non_vscode:
                self._schedule_blur_debounce()
            self._notify_change()
            return self._vscode_focus_ack()

        # Only an incoming request reporting window_focused=True may clear paused_non_vscode.
        # An unfocused heartbeat (req.window_focused=False) must never wake a non-VS-Code pause
        # even if another window still had window_focused=True cached.
        if not req.window_focused and self.paused_non_vscode:
            self._notify_change()
            return self._vscode_focus_ack()

        # A VS Code window is focused: cancel any pending blur debounce immediately.
        self._cancel_blur_debounce()
        was_paused_non_vscode = self.paused_non_vscode
        was_paused_hidden = self.paused_hidden_claude
        if req.window_focused:
            self.paused_non_vscode = False

        ws_name = self._window_workspace_name(focused_win)
        if ws_name:
            self.foreground_workspace = ws_name

        # Claude hidden check: if this VS Code window has Claude editor tabs open
        # (`has_claude_tabs=True`) and NONE of them are currently visible (`claude_visible=False`),
        # pause voice mode. Sidebar-only windows (`has_claude_tabs=False`) stay active.
        if focused_win.has_claude_tabs and not focused_win.claude_visible:
            self.paused_hidden_claude = True
            self._cancel_background_audio()
            if self.active_session_id:
                self._preempt_session_for_switch(
                    self.active_session_id,
                    reason="hidden_claude",
                )
            self._notify_change()
            return self._vscode_focus_ack()

        # Claude is visible (or sidebar-only mode) in the focused VS Code window.
        self.paused_hidden_claude = False
        matched = self._match_session_for_vscode_window(focused_win)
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
        elif (was_paused_non_vscode or was_paused_hidden) and new_id is not None:
            self._wake_session(new_id)

        self._notify_change()
        return self._vscode_focus_ack()

    def _vscode_focus_ack(self) -> dict[str, Any]:
        companion_connected = self._is_companion_fresh()
        paused = self.muted or self.paused_non_vscode or self.paused_hidden_claude
        return {
            "ok": True,
            "active_session_id": self.active_session_id,
            "paused": paused,
            "paused_non_vscode": self.paused_non_vscode,
            "paused_hidden_claude": self.paused_hidden_claude,
            "companion_connected": companion_connected,
        }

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
            self._cancel_blur_debounce()
            # Clear cached window_focused on all companion windows so stale focused=True entries
            # cannot falsely unpause when another VS Code window sends a background heartbeat.
            for win_state in self._vscode_windows.values():
                win_state.window_focused = False
            self.paused_non_vscode = True
            self._cancel_background_audio()
            if self.active_session_id:
                self._preempt_session_for_switch(
                    self.active_session_id,
                    reason="non_vscode",
                )
            self._notify_change()
            return

        # While the native VS Code companion extension is fresh, it owns VS Code tab visibility
        # and multi-tab routing. Win32 FocusWatcher only updates foreground_title/workspace here.
        if self._is_companion_fresh():
            self._notify_change()
            return

        # Foreground is a VS Code window (legacy Win32 fallback when companion is not connected)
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
        target = self._find_session_by_identifier(session_id_or_label, enrolled_only=True)
        if target is None:
            return None

        old_id = self.active_session_id
        if not target.enrolled_voice:
            target.enrolled_voice = True
            target.voice_name = self._assign_voice(exclude_session_id=target.session_id)
            rt = self._runtimes.get(target.session_id)
            if rt is not None and rt.tab_index == 0:
                ws_key = target.workspace_name.lower()
                next_idx = self._workspace_counters.get(ws_key, 0) + 1
                self._workspace_counters[ws_key] = next_idx
                rt.tab_index = next_idx
            self._rebalance_workspace_labels(target.workspace_name)
        self.pinned_session_id = target.session_id
        self.paused_non_vscode = False
        self.paused_hidden_claude = False

        if old_id is not None and old_id != target.session_id:
            self._preempt_session_for_switch(old_id, reason="focus_switch")

        self.active_session_id = target.session_id
        self._wake_session(target.session_id)
        if old_id is not None and old_id != target.session_id:
            self._schedule_focus_chime()

        self._notify_change()
        return target

    def interrupt_speaking(self, target: str | None = None) -> dict[str, Any]:
        """Abort active SPEAKING playback immediately (<30ms) and jump straight into LISTENING.

        Unlike `toggle_mute(True)`, this does NOT mute or park the session — it acts as a
        deterministic manual barge-in trigger (e.g. `Alt+Q` on open speakers).
        """
        sess: SessionInfo | None = None
        if target and target.strip():
            query = target.strip()
            # Prefer a SPEAKING session matching this target (critical when multiple tabs share one workspace_name)
            q_lower = query.lower()
            if query in self.sessions:
                sess = self.sessions[query]
            else:
                speaking_matches = [
                    s
                    for s in self.sessions.values()
                    if s.enrolled_voice
                    and s.state == SessionState.SPEAKING
                    and (
                        s.label.lower() == q_lower
                        or s.workspace_name.lower() == q_lower
                        or s.tab_label.strip().lower() == q_lower
                    )
                ]
                if speaking_matches:
                    sess = speaking_matches[0]
                else:
                    sess = self._find_session_by_identifier(query)
        else:
            if self.active_session_id:
                candidate = self.sessions.get(self.active_session_id)
                if candidate is not None and candidate.state == SessionState.SPEAKING:
                    sess = candidate
            if sess is None:
                for candidate in self.sessions.values():
                    if candidate.enrolled_voice and candidate.state == SessionState.SPEAKING:
                        sess = candidate
                        break
            if sess is None and self.active_session_id:
                sess = self.sessions.get(self.active_session_id)

        if sess is not None and sess.state == SessionState.SPEAKING:
            rt = self._runtimes.get(sess.session_id)
            if rt is not None:
                rt.cancel_reason = "barge_in"
                if rt.current_say:
                    sess.interrupted_say = rt.current_say
                if rt.cancel_event is not None:
                    rt.cancel_event.set()
                self._notify_change()
                return {
                    "interrupted": True,
                    "session_id": sess.session_id,
                    "state": sess.state.value,
                }

        return {
            "interrupted": False,
            "session_id": sess.session_id if sess is not None else None,
            "reason": "not_speaking",
        }

    def toggle_mute(self, muted: bool | None = None) -> bool:
        """Toggle or explicitly set Hub mute/pause state, parking active audio sessions."""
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
                    sess.state = SessionState.PARKED
        self._wake_all_sessions()
        self._notify_change()
        return self.muted

    def set_follow_focus(self, enabled: bool) -> bool:
        """Enable or disable Follow-Focus automatic window switching."""
        self.follow_focus = bool(enabled)
        if not self.follow_focus:
            self._cancel_blur_debounce()
            was_paused = self.paused_non_vscode or self.paused_hidden_claude
            self.paused_non_vscode = False
            self.paused_hidden_claude = False
            if was_paused and self.active_session_id:
                self._wake_session(self.active_session_id)
        self._notify_change()
        return self.follow_focus

    # ------------------------------------------------------------------
    # Live Voice Preset Cycling & Hot-Switching (`/control/voice`)
    # ------------------------------------------------------------------

    def _effective_voice_presets(self) -> list[VoicePreset]:
        presets = list(self.config.azure.voice_presets or [])
        if not presets:
            presets = [VoicePreset(**p) for p in DEFAULT_VOICE_PRESETS]
        return presets

    def _match_voice_preset(
        self,
        voice: str,
        style: str = "",
        role: str = "",
    ) -> VoicePreset | None:
        presets = self._effective_voice_presets()
        v_low = (voice or "").strip().lower()
        s_low = (style or "").strip().lower()
        r_low = (role or "").strip().lower()
        for preset in presets:
            if (
                preset.voice.strip().lower() == v_low
                and preset.style.strip().lower() == s_low
                and preset.role.strip().lower() == r_low
            ):
                return preset
        for preset in presets:
            if (
                preset.voice.strip().lower() == v_low
                and preset.style.strip().lower() == s_low
            ):
                return preset
        for preset in presets:
            if preset.voice.strip().lower() == v_low:
                return preset
        return None

    def _resolve_current_voice_info(self) -> tuple[str, str, str]:
        voice = (self.config.azure.default_voice or "").strip()
        style = (self.config.azure.voice_style or "").strip()
        role = (self.config.azure.voice_role or "").strip()
        matched = self._match_voice_preset(voice, style, role)
        if matched is not None:
            return voice, matched.label, matched.id
        return voice, voice, ""

    def _resolve_current_voice_label(self) -> tuple[str, str]:
        voice, label, _preset_id = self._resolve_current_voice_info()
        return voice, label

    @staticmethod
    def _validate_voice_field(name: str, value: str, *, allow_empty: bool = False) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            if allow_empty:
                return ""
            raise ValueError(f"{name} must not be empty")
        if _CONTROL_CHARS_RE.search(cleaned) or any(ch in cleaned for ch in "<>\"'&"):
            raise ValueError(f"Invalid characters in {name}")
        return cleaned

    def set_or_cycle_voice(self, req: VoiceSwitchControlRequest) -> dict[str, Any]:
        """Hot-switch active Azure TTS voice/style/role/rate or cycle configured voice presets."""
        presets = self._effective_voice_presets()
        cur_voice = (self.config.azure.default_voice or "").strip()
        cur_style = (self.config.azure.voice_style or "").strip()
        cur_role = (self.config.azure.voice_role or "").strip()
        cur_rate = (self.config.azure.speech_rate or "+5%").strip()

        chosen_preset: VoicePreset | None = None
        new_voice = cur_voice
        new_style = cur_style
        new_role = cur_role
        new_rate = cur_rate

        is_cycle = bool(req.cycle) or (req.preset_id is None and req.voice is None)
        if is_cycle:
            cur_idx = -1
            for idx, p in enumerate(presets):
                if (
                    p.voice.strip().lower() == cur_voice.lower()
                    and p.style.strip().lower() == cur_style.lower()
                    and p.role.strip().lower() == cur_role.lower()
                ):
                    cur_idx = idx
                    break
            if cur_idx < 0:
                for idx, p in enumerate(presets):
                    if (
                        p.voice.strip().lower() == cur_voice.lower()
                        and p.style.strip().lower() == cur_style.lower()
                    ):
                        cur_idx = idx
                        break
            if cur_idx < 0:
                for idx, p in enumerate(presets):
                    if p.voice.strip().lower() == cur_voice.lower():
                        cur_idx = idx
                        break
            chosen_preset = presets[(cur_idx + 1) % len(presets)]
            new_voice = chosen_preset.voice.strip()
            new_style = chosen_preset.style.strip()
            new_role = chosen_preset.role.strip()
            new_rate = (chosen_preset.rate or "+5%").strip()
        elif req.preset_id is not None:
            query = req.preset_id.strip().lower()
            if not query:
                raise ValueError("preset_id must not be empty")
            for p in presets:
                if p.id.strip().lower() == query:
                    chosen_preset = p
                    break
            if chosen_preset is None:
                for p in presets:
                    if p.label.strip().lower() == query:
                        chosen_preset = p
                        break
            if chosen_preset is None:
                available = ", ".join(p.id for p in presets)
                raise ValueError(f"Unknown voice preset: {req.preset_id!r} (available: {available})")
            new_voice = chosen_preset.voice.strip()
            new_style = chosen_preset.style.strip()
            new_role = chosen_preset.role.strip()
            new_rate = (chosen_preset.rate or "+5%").strip()
            if req.style is not None:
                new_style = self._validate_voice_field("style", req.style, allow_empty=True)
            if req.role is not None:
                new_role = self._validate_voice_field("role", req.role, allow_empty=True)
            if req.rate is not None:
                new_rate = self._validate_voice_field("rate", req.rate, allow_empty=True)
        else:
            assert req.voice is not None
            new_voice = self._validate_voice_field("voice", req.voice, allow_empty=False)
            same_voice = new_voice.lower() == cur_voice.lower()
            if req.style is not None:
                new_style = self._validate_voice_field("style", req.style, allow_empty=True)
            elif not same_voice:
                new_style = ""
            if req.role is not None:
                new_role = self._validate_voice_field("role", req.role, allow_empty=True)
            elif not same_voice:
                new_role = ""
            if req.rate is not None:
                new_rate = self._validate_voice_field("rate", req.rate, allow_empty=True)
            chosen_preset = self._match_voice_preset(new_voice, new_style, new_role)

        # Apply live in memory so the very next TTS sentence (including coach_mode and newly enrolled tabs)
        # immediately uses the hot-switched voice/style/role/rate.
        self._voice_override = new_voice
        self.config.azure.default_voice = new_voice
        self.config.azure.coach_voice = new_voice
        self.config.azure.voice_style = new_style
        self.config.azure.voice_role = new_role
        self.config.azure.speech_rate = new_rate

        # Update all registered sessions so active tabs switch voices immediately.
        for sess in self.sessions.values():
            sess.voice_name = new_voice

        persisted = False
        if req.persist and self._config_path is not None:
            persisted = persist_voice_settings(
                voice=new_voice,
                style=new_style,
                role=new_role,
                rate=new_rate,
                path=self._config_path,
            )

        preset_id = chosen_preset.id if chosen_preset is not None else ""
        label = chosen_preset.label if chosen_preset is not None else new_voice

        self._notify_change()
        return {
            "ok": True,
            "preset_id": preset_id,
            "label": label,
            "voice": new_voice,
            "style": new_style,
            "role": new_role,
            "rate": new_rate,
            "persisted": persisted,
        }

    # ------------------------------------------------------------------
    # Native Claude Messaging Pipe One-Click Start (`/control/start-voice`)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_subpath_of(sess_canon: str, ws_canon: str) -> bool:
        if not sess_canon or not ws_canon:
            return False
        if sess_canon == ws_canon:
            return True
        try:
            return Path(sess_canon).is_relative_to(Path(ws_canon))
        except (ValueError, OSError):
            return False

    @classmethod
    def _session_matches_start_request(
        cls,
        sess: SessionInfo,
        canon_paths: set[str],
        ws_names_lower: set[str],
    ) -> bool:
        if not canon_paths and not ws_names_lower:
            return False
        if canon_paths:
            sess_canon = _canonical_cwd_key(sess.cwd)
            if sess_canon and (
                sess_canon in canon_paths
                or any(cls._is_subpath_of(sess_canon, ws_canon) for ws_canon in canon_paths)
            ):
                return True
        if ws_names_lower and sess.workspace_name.strip().lower() in ws_names_lower:
            return True
        return False

    async def start_voice_in_session(self, req: StartVoiceRequest) -> dict[str, Any]:
        """Inject `/voice` into a matching Claude Code tab via its native messaging named pipe."""
        prompt = _sanitize_start_voice_prompt(req.prompt)

        raw_paths = [req.workspace_path, *req.workspace_paths]
        canon_paths = {_canonical_cwd_key(p) for p in raw_paths if p and p.strip()}
        canon_paths.discard("")

        raw_names = [req.workspace_name, *req.workspace_names]
        ws_names_lower = {n.strip().lower() for n in raw_names if n and n.strip()}
        for p in raw_paths:
            if p and p.strip():
                derived = _workspace_name_from_cwd(p).strip().lower()
                if derived:
                    ws_names_lower.add(derived)

        tab_label = (req.tab_label or "").strip()
        tab_lower = tab_label.lower()

        if not canon_paths and not ws_names_lower:
            if not tab_lower:
                return {
                    "started": False,
                    "method": "none",
                    "reason": "No workspace specified",
                }
            matching_all = [
                s
                for s in self.sessions.values()
                if s.tab_label.strip().lower() == tab_lower
            ]
        else:
            # Check all matching workspace sessions first.
            matching_all = [
                s
                for s in self.sessions.values()
                if self._session_matches_start_request(s, canon_paths, ws_names_lower)
            ]

        # When tab_label is specified, NEVER match sessions already bound to a different tab.
        if tab_lower:
            eligible_sessions = [
                s
                for s in matching_all
                if s.tab_label.strip().lower() in ("", tab_lower)
            ]
        else:
            eligible_sessions = matching_all

        # When tab_label is specified, resolve local Claude session metadata (title + transcript)
        # for eligible candidates so we never misroute `/voice` across tabs in the same workspace.
        is_blank_tab = tab_lower in CLAUDE_DEFAULT_BLANK_TAB_LABELS
        session_meta: dict[str, tuple[str, bool]] = {}
        if tab_lower and eligible_sessions:
            meta_targets = [
                (s.session_id, s.cwd, s.claude_session_id)
                for s in eligible_sessions
                if s.claude_session_id
            ]
            if meta_targets:
                claude_projects_dir = self._claude_projects_dir

                def _resolve_batch(
                    targets: list[tuple[str, str, str | None]],
                ) -> dict[str, tuple[str, bool]]:
                    return {
                        sid: resolve_claude_session_meta(
                            cwd,
                            csid,
                            claude_projects_dir=claude_projects_dir,
                        )
                        for sid, cwd, csid in targets
                    }

                try:
                    session_meta = await asyncio.wait_for(
                        asyncio.to_thread(_resolve_batch, meta_targets),
                        timeout=_CLAUDE_META_RESOLVE_TIMEOUT_SEC,
                    )
                except (asyncio.TimeoutError, Exception) as exc:
                    logger.warning("Claude session title metadata resolution failed/timed out: %s", exc)
                    session_meta = {}

            # Re-validate live membership and tab_label after awaiting thread I/O so sessions ended
            # or rebound concurrently cannot leak into `tab_active` or `pipe_candidates`.
            eligible_sessions = [
                self.sessions[s.session_id]
                for s in eligible_sessions
                if s.session_id in self.sessions
                and self.sessions[s.session_id].tab_label.strip().lower() in ("", tab_lower)
            ]

        def _has_conflicting_title(sess: SessionInfo) -> bool:
            if not tab_lower:
                return False
            resolved_title, has_transcript = session_meta.get(sess.session_id, ("", False))
            if resolved_title:
                if is_blank_tab:
                    return True
                return not _titles_match_vscode_tab(resolved_title, tab_label)
            # For a NAMED tab (Case A), a session that has a real `claude_session_id` but NO
            # transcript and NO title yet is a brand-new blank tab — never hijack it for a named tab!
            if not is_blank_tab and sess.claude_session_id and not has_transcript:
                return True
            return False

        def _has_matching_title(sess: SessionInfo) -> bool:
            if not tab_lower or is_blank_tab:
                return False
            resolved_title, _ = session_meta.get(sess.session_id, ("", False))
            return bool(resolved_title) and _titles_match_vscode_tab(resolved_title, tab_label)

        if tab_lower:
            eligible_sessions = [
                s for s in eligible_sessions if not _has_conflicting_title(s)
            ]

        # If a specific tab_label matches an already active SPEAKING/LISTENING session, return already_active.
        # For generic blank labels ("Claude Code"), only treat as already_active if there is NO newer
        # unenrolled brand-new blank standby tab waiting to be started!
        if tab_lower:
            has_fresh_blank_standby = is_blank_tab and any(
                not s.enrolled_voice
                and not session_meta.get(s.session_id, ("", False))[1]
                and (self._runtimes.get(s.session_id) is not None and self._runtimes[s.session_id].can_start_voice)
                for s in eligible_sessions
            )
            tab_active = (
                []
                if has_fresh_blank_standby
                else [
                    s
                    for s in eligible_sessions
                    if (
                        s.tab_label.strip().lower() == tab_lower
                        or _has_matching_title(s)
                    )
                    and s.enrolled_voice
                    and s.state in (SessionState.SPEAKING, SessionState.LISTENING)
                ]
            )
            if tab_active:
                chosen_active = max(tab_active, key=lambda s: (s.last_seen_ts, s.last_converse_ts))
                return {
                    "started": True,
                    "method": "already_active",
                    "session_id": chosen_active.session_id,
                    "label": chosen_active.label,
                }

        # Filter to eligible sessions with a valid in-memory messaging pipe + token.
        pipe_candidates: list[SessionInfo] = []
        for s in eligible_sessions:
            rt = self._runtimes.get(s.session_id)
            if rt is not None and rt.can_start_voice:
                pipe_candidates.append(s)

        if not pipe_candidates:
            # If no pipe candidates, check if an eligible session is already actively speaking/listening.
            active_now = [
                s
                for s in eligible_sessions
                if s.enrolled_voice and s.state in (SessionState.SPEAKING, SessionState.LISTENING)
            ]
            if active_now:
                chosen_active = max(active_now, key=lambda s: (s.last_seen_ts, s.last_converse_ts))
                return {
                    "started": True,
                    "method": "already_active",
                    "session_id": chosen_active.session_id,
                    "label": chosen_active.label,
                }
            return {
                "started": False,
                "method": "none",
                "reason": "no_standby_session_with_pipe",
            }

        def _reg_ts(s: SessionInfo) -> float:
            rt_s = self._runtimes.get(s.session_id)
            return rt_s.registered_ts if rt_s is not None else 0.0

        def _recency_key(s: SessionInfo) -> tuple[float, float]:
            return (s.last_seen_ts, s.last_converse_ts)

        ordered: list[SessionInfo] = []
        seen_ids: set[str] = set()

        if tab_lower and is_blank_tab:
            # Case B — User is on a brand-new blank tab ("Claude Code" / "Claude").
            # Already-titled older tabs were excluded above.
            # Prioritize brand-new blank sessions (IDLE, no transcript, unenrolled standby, newest registered_ts)
            # ABOVE any previously used untitled session whose generic tab_label happens to be "Claude Code".
            for s in sorted(
                pipe_candidates,
                key=lambda x: (
                    x.state == SessionState.IDLE,
                    not session_meta.get(x.session_id, ("", False))[1],
                    not x.enrolled_voice,
                    _reg_ts(x),
                    x.tab_label.strip().lower() == tab_lower,
                    x.last_seen_ts,
                ),
                reverse=True,
            ):
                ordered.append(s)
                seen_ids.add(s.session_id)
        elif tab_lower:
            # Case A — User is on a named / titled tab.
            # Conflicting known-title sessions and brand-new blank tabs were excluded above.
            # Priority 1: Explicit tab_label match.
            tab_matched = [
                s for s in pipe_candidates if s.tab_label.strip().lower() == tab_lower
            ]
            for s in sorted(
                tab_matched,
                key=lambda x: (
                    x.state == SessionState.IDLE,
                    _has_matching_title(x),
                    not x.enrolled_voice,
                    _reg_ts(x),
                    x.last_seen_ts,
                ),
                reverse=True,
            ):
                ordered.append(s)
                seen_ids.add(s.session_id)
                seen_ids.add(s.session_id)

            # Priority 2: Exact or ellipsis-truncated Claude metadata title match.
            title_matched = [
                s
                for s in pipe_candidates
                if s.session_id not in seen_ids and _has_matching_title(s)
            ]
            for s in sorted(
                title_matched,
                key=lambda x: (
                    x.state == SessionState.IDLE,
                    not x.enrolled_voice,
                    _reg_ts(x),
                    x.last_seen_ts,
                ),
                reverse=True,
            ):
                ordered.append(s)
                seen_ids.add(s.session_id)

            # Priority 3: Remaining unbound candidates with no conflicting resolved_title.
            rest = [s for s in pipe_candidates if s.session_id not in seen_ids]
            for s in sorted(
                rest,
                key=lambda x: (
                    x.state == SessionState.IDLE,
                    not x.enrolled_voice,
                    _reg_ts(x),
                    x.last_seen_ts,
                ),
                reverse=True,
            ):
                ordered.append(s)
                seen_ids.add(s.session_id)
        else:
            # Case C — Empty tab_label (sidebar-only or legacy callers): preserve workspace-scoped ordering.
            idle_rest = [
                s
                for s in pipe_candidates
                if s.session_id not in seen_ids and s.state == SessionState.IDLE
            ]
            for s in sorted(idle_rest, key=_recency_key, reverse=True):
                ordered.append(s)
                seen_ids.add(s.session_id)

            non_idle_rest = [s for s in pipe_candidates if s.session_id not in seen_ids]
            for s in sorted(non_idle_rest, key=_recency_key, reverse=True):
                ordered.append(s)
                seen_ids.add(s.session_id)

        # If every eligible candidate is already SPEAKING/LISTENING (no IDLE session),
        # treat the top candidate as already active instead of injecting a duplicate /voice prompt.
        if ordered and all(
            s.enrolled_voice and s.state in (SessionState.SPEAKING, SessionState.LISTENING)
            for s in ordered
        ):
            top = ordered[0]
            return {
                "started": True,
                "method": "already_active",
                "session_id": top.session_id,
                "label": top.label,
            }

        budget_deadline = time.monotonic() + 2.4
        last_err = "pipe_write_failed"
        for candidate in ordered:
            # Skip already-active SPEAKING/LISTENING candidate if it reached this point
            if candidate.enrolled_voice and candidate.state in (
                SessionState.SPEAKING,
                SessionState.LISTENING,
            ):
                return {
                    "started": True,
                    "method": "already_active",
                    "session_id": candidate.session_id,
                    "label": candidate.label,
                }

            remaining = budget_deadline - time.monotonic()
            if remaining <= 0.05:
                last_err = "pipe_budget_exhausted"
                break

            rt = self._runtimes.get(candidate.session_id)
            if rt is None or not rt.can_start_voice:
                continue
            pipe_path = rt.messaging_socket
            pipe_token = rt.messaging_token
            assert pipe_path is not None and pipe_token is not None

            attempt_timeout = min(remaining, 1.2)
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(_inject_claude_pipe_message, pipe_path, pipe_token, prompt),
                    timeout=attempt_timeout,
                )
            except (OSError, asyncio.TimeoutError, ValueError) as exc:
                logger.warning(
                    "Claude messaging pipe injection failed for session %s (%s); clearing stale pipe",
                    candidate.session_id,
                    type(exc).__name__,
                )
                rt.messaging_socket = None
                rt.messaging_token = None
                last_err = f"pipe_error:{type(exc).__name__}"
                continue

            # Injection succeeded: activate voice routing for this session.
            self._cancel_blur_debounce()
            old_id = self.active_session_id
            if old_id is not None and old_id != candidate.session_id:
                self._preempt_session_for_switch(old_id, reason="focus_switch")

            self.muted = False
            self.paused_non_vscode = False
            self.paused_hidden_claude = False
            was_enrolled = candidate.enrolled_voice
            candidate.enrolled_voice = True
            candidate.last_seen_ts = time.time()
            if not was_enrolled:
                candidate.voice_name = self._assign_voice(exclude_session_id=candidate.session_id)
                if rt.tab_index == 0:
                    ws_key = candidate.workspace_name.lower()
                    next_idx = self._workspace_counters.get(ws_key, 0) + 1
                    self._workspace_counters[ws_key] = next_idx
                    rt.tab_index = next_idx
                self._rebalance_workspace_labels(candidate.workspace_name)
            self.active_session_id = candidate.session_id

            if tab_label and not _has_conflicting_title(candidate):
                ws_enrolled = [
                    s
                    for s in self.sessions.values()
                    if s.enrolled_voice
                    and (
                        (not canon_paths and not ws_names_lower)
                        or self._session_matches_start_request(s, canon_paths, ws_names_lower)
                    )
                ]
                if not self._tab_label_owned_by_other(tab_label, candidate, ws_enrolled):
                    candidate.tab_label = tab_label

            self._wake_session(candidate.session_id)
            self._notify_change()
            return {
                "started": True,
                "method": "messaging_pipe",
                "session_id": candidate.session_id,
                "label": candidate.label,
            }

        self._notify_change()
        return {
            "started": False,
            "method": "none",
            "reason": last_err,
        }

    # ------------------------------------------------------------------
    # Speech Provider Dispatch (Azure Speech + Automatic Local Fallback)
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

            if not session.enrolled_voice:
                session.enrolled_voice = True
                session.voice_name = self._assign_voice(exclude_session_id=session.session_id)
                if rt.tab_index == 0:
                    ws_key = session.workspace_name.lower()
                    next_idx = self._workspace_counters.get(ws_key, 0) + 1
                    self._workspace_counters[ws_key] = next_idx
                    rt.tab_index = next_idx
                self._rebalance_workspace_labels(session.workspace_name)
            was_first_turn = session.last_converse_ts == 0.0
            session.last_converse_ts = time.time()
            session.last_seen_ts = session.last_converse_ts
            session.provider = decision.provider
            session.compliance_reason = decision.reason

            # Opportunistically bind tab_label on active/first turn if companion knows the active tab
            focused_win = self._get_focused_companion_window()
            if (
                focused_win is not None
                and focused_win.window_focused
                and focused_win.claude_visible
                and (
                    self.active_session_id == session.session_id
                    or (was_first_turn and self.active_session_id is None)
                )
                and self._window_matches_session(focused_win, session)
            ):
                self._maybe_bind_session_tab_label(session, focused_win)

            if self.muted and not req.expect_reply:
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
            max_wait = (
                float(req.max_wait_sec)
                if req.max_wait_sec is not None
                else float(self.config.hub.default_park_lease_sec)
            )
            turn_start = time.monotonic()
            overall_deadline = turn_start + min(max_wait + 60.0, 240.0)
            pause_started: float | None = None
            park_deadline: float | None = None
            tts_interrupted_in_turn = False
            tts_interrupted_by_mute = False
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

                if self.muted and not req.expect_reply:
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

                # Unified pause/wait gate covering muted, non-VS-Code, hidden Claude tab, and tab switch
                if self._is_turn_paused(session.session_id):
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)

                    if not req.expect_reply and self.muted:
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

                    now = time.monotonic()
                    if pause_started is None:
                        pause_started = now
                        park_deadline = min(pause_started + max_wait, overall_deadline)
                    if self.muted and tts_interrupted_in_turn:
                        tts_interrupted_by_mute = True

                    session.state = SessionState.PARKED
                    self._notify_change()
                    assert park_deadline is not None
                    remaining = park_deadline - now
                    if remaining <= 0.0:
                        session.state = SessionState.IDLE
                        self._notify_change()
                        if self.muted:
                            return ConverseResponse(
                                status="muted",
                                active_session_id=self.active_session_id,
                                active_label=self._label_for(self.active_session_id),
                                provider_used=provider_used,
                                compliance_note=decision.reason,
                                spoken_text=pending_say,
                                should_retry=False,
                                hint="Paused timeout reached; voice mode closed cleanly.",
                            )
                        return ConverseResponse(
                            status="parked_timeout",
                            active_session_id=self.active_session_id,
                            active_label=self._label_for(self.active_session_id),
                            provider_used=provider_used,
                            compliance_note=decision.reason,
                            spoken_text=pending_say,
                            should_retry=False,
                            hint="Paused timeout reached; voice mode closed cleanly.",
                        )

                    # Only enqueue background waiting notice when user is in ANOTHER active VS Code session
                    # (suppress completely when muted, non-VS-Code, or Claude tab is hidden).
                    if (
                        pending_say
                        and not already_spoke
                        and not rt.notified_waiting
                        and not self.muted
                        and not self.paused_non_vscode
                        and not self.paused_hidden_claude
                    ):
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
                    if not self._is_turn_paused(session.session_id):
                        continue
                    try:
                        await asyncio.wait_for(rt.wake_event.wait(), timeout=min(remaining, 0.25))
                    except asyncio.TimeoutError:
                        pass
                    continue

                # Exiting a pause episode (or zero-gap TTS-mute resume): decide whether
                # interrupted TTS should replay or skip to LISTENING, and reset flags cleanly.
                if pause_started is not None:
                    paused_duration = time.monotonic() - pause_started
                    pause_started = None
                    park_deadline = None
                else:
                    paused_duration = 0.0

                if tts_interrupted_in_turn:
                    if tts_interrupted_by_mute or paused_duration >= self._replay_cutoff_sec:
                        already_spoke = True
                    tts_interrupted_in_turn = False
                    tts_interrupted_by_mute = False

                # Yield any playing background notice so active window gets immediate hardware access
                self._cancel_background_audio()

                async with self._audio_lock:
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)

                    # Re-verify pause/focus state inside audio lock
                    if self._is_turn_paused(session.session_id):
                        continue

                    rt.notified_waiting = False
                    session.pending_notice = None
                    barged_wav: bytes | None = None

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

                        manual_barge_in = (
                            rt.cancel_reason == "barge_in"
                            and not self._is_turn_paused(session.session_id)
                        )
                        if manual_barge_in:
                            rt.cancel_event = None
                            rt.cancel_reason = ""
                            rt.current_say = ""
                            already_spoke = True
                            session.interrupted_say = pending_say
                            rt.last_spoken_turn_ts = time.monotonic()
                        elif stop_event.is_set() or self._is_turn_paused(session.session_id):
                            rt.cancel_event = None
                            rt.current_say = ""
                            session.interrupted_say = pending_say
                            tts_interrupted_in_turn = True
                            tts_interrupted_by_mute = self.muted or rt.cancel_reason == "muted"
                            if not req.expect_reply:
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
                                session.state = SessionState.IDLE
                                self._notify_change()
                                return ConverseResponse(
                                    status="paused",
                                    active_session_id=self.active_session_id,
                                    active_label=self._label_for(self.active_session_id),
                                    provider_used=provider_used,
                                    compliance_note=decision.reason,
                                    spoken_text=pending_say,
                                    hint="Playback paused due to window focus switch.",
                                )
                            session.state = SessionState.PARKED
                            self._notify_change()
                            continue

                        if not manual_barge_in:
                            playback_warning = ""
                            use_barge_in = (
                                req.expect_reply
                                and req.test_audio_wav_b64 is None
                                and self.config.audio.barge_in_enabled
                                and self.config.audio.barge_in_mode != "off"
                                and hasattr(self._audio, "play_wav_with_barge_in")
                            )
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
                            elif use_barge_in:
                                try:
                                    completed, barged_wav = await asyncio.to_thread(
                                        self._audio.play_wav_with_barge_in,
                                        wav_bytes,
                                        stop_event,
                                        self.config.audio,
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

                            if (
                                rt.cancel_reason == "barge_in"
                                and not self._is_turn_paused(session.session_id)
                            ):
                                # Manual interrupt mid-speech (`POST /control/interrupt`):
                                # cut speaker immediately and fall straight into LISTENING without parking.
                                barged_wav = None
                                rt.cancel_reason = ""
                                rt.current_say = ""
                                already_spoke = True
                                session.interrupted_say = pending_say
                                rt.last_spoken_turn_ts = time.monotonic()
                            elif (
                                barged_wav is not None
                                and not stop_event.is_set()
                                and not self._is_turn_paused(session.session_id)
                            ):
                                # User spoke over TTS via headphone full-duplex barge-in:
                                # skip record_utterance() and send captured WAV straight to STT.
                                already_spoke = True
                                session.interrupted_say = None
                                rt.current_say = ""
                                rt.last_spoken_turn_ts = time.monotonic()
                            elif not completed or stop_event.is_set() or self._is_turn_paused(session.session_id):
                                barged_wav = None
                                rt.current_say = ""
                                session.interrupted_say = pending_say
                                tts_interrupted_in_turn = True
                                tts_interrupted_by_mute = self.muted or rt.cancel_reason == "muted"
                                if not req.expect_reply:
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
                                    session.state = SessionState.IDLE
                                    self._notify_change()
                                    return ConverseResponse(
                                        status="paused",
                                        active_session_id=self.active_session_id,
                                        active_label=self._label_for(self.active_session_id),
                                        provider_used=provider_used,
                                        compliance_note=decision.reason,
                                        spoken_text=pending_say,
                                        hint="Playback interrupted because focus switched.",
                                    )
                                session.state = SessionState.PARKED
                                self._notify_change()
                                continue
                            else:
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
                    if self._is_turn_paused(session.session_id):
                        continue

                    if barged_wav is not None:
                        wav_in: bytes | None = barged_wav
                        rec_status = "ok"
                        session.state = SessionState.LISTENING
                        self._notify_change()
                    else:
                        session.state = SessionState.LISTENING
                        stop_event = threading.Event()
                        rt.cancel_event = stop_event
                        rt.cancel_reason = ""
                        self._notify_change()

                        if req.test_audio_wav_b64 is not None:
                            try:
                                wav_in = base64.b64decode(req.test_audio_wav_b64)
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

                        # Lossless State-2 interruption: discard partial audio completely and park!
                        if (
                            rec_status == "interrupted"
                            or stop_event.is_set()
                            or self._is_turn_paused(session.session_id)
                        ):
                            wav_in = None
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

                    # Check again in case session ended, was superseded, or paused while STT was in flight
                    if _is_ended():
                        return _ended_response()
                    if _is_superseded():
                        return _superseded_response(pending_say)
                    if self._is_turn_paused(session.session_id):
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
                        already_spoke = True
                        session.state = SessionState.PARKED
                        self._notify_change()
                        continue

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
                        target = self._find_session_by_identifier(cmd.target, enrolled_only=True)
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
            not self.paused_non_vscode
            and not self.paused_hidden_claude
            and self.active_session_id == session.session_id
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
            if self.muted or self.paused_non_vscode or self.paused_hidden_claude:
                return
            if not self._audio_lock.locked() and not self._any_session_using_audio():
                break
            if time.monotonic() >= wait_deadline:
                return
            await asyncio.sleep(0.08)

        if self._shutdown_requested or self.muted or self.paused_non_vscode or self.paused_hidden_claude:
            return

        async with self._audio_lock:
            if (
                self._shutdown_requested
                or self.muted
                or self.paused_non_vscode
                or self.paused_hidden_claude
                or self._any_session_using_audio()
            ):
                return

            decision = evaluate_workspace_compliance(item.cwd, self.config.compliance)
            voice = item.voice or self.config.azure.default_voice
            stop_event = threading.Event()
            self._bg_cancel_event = stop_event
            try:
                wav, _ = await self._synthesize_with_fallback(item.text, voice, decision)
                if (
                    stop_event.is_set()
                    or self.muted
                    or self.paused_non_vscode
                    or self.paused_hidden_claude
                ):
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
        fresh_windows = self._prune_stale_companion_windows()
        companion_connected = bool(fresh_windows)
        overlay_suppressed = companion_connected and any(
            w.overlay_suppressed for w in fresh_windows
        )
        paused = self.muted or self.paused_non_vscode or self.paused_hidden_claude
        current_voice, current_voice_label, current_voice_preset_id = (
            self._resolve_current_voice_info()
        )
        voice_presets = [
            VoicePresetInfo(
                id=p.id,
                label=p.label,
                voice=p.voice,
                style=p.style,
                role=p.role,
                rate=p.rate,
            )
            for p in self._effective_voice_presets()
        ]
        return HubStatusResponse(
            version=__version__,
            pid=os.getpid(),
            port=self.port,
            muted=self.muted,
            follow_focus=self.follow_focus,
            paused_non_vscode=self.paused_non_vscode,
            paused_hidden_claude=self.paused_hidden_claude,
            paused=paused,
            companion_connected=companion_connected,
            overlay_suppressed=overlay_suppressed,
            active_session_id=self.active_session_id,
            pinned_session_id=self.pinned_session_id,
            foreground_title=self.foreground_title,
            foreground_workspace=self.foreground_workspace,
            azure_ready=self._azure_provider.is_ready(),
            azure_region=self.config.azure.region,
            current_voice=current_voice,
            current_voice_label=current_voice_label,
            current_voice_preset_id=current_voice_preset_id,
            voice_presets=voice_presets,
            sessions=[s.model_copy(deep=True) for s in self.sessions.values()],
            queue_depth=self._tts_queue.qsize(),
        )


# Alias for callers referencing the state machine by its descriptive name.
VoiceHubStateMachine = VoiceHubEngine
