"""Complex real-world end-to-end scenarios against the real FastAPI Voice Hub over ASGI/HTTP.

Covers 6 scenario groups end-to-end via real localhost Bearer-authenticated endpoints
(`/sessions/register`, `/converse`, `/speak`, `/status`, `/hooks/stop`,
`/control/vscode-focus`, `/control/interrupt`, `/control/mute`, `/control/voice`,
`/control/start-voice`) with deterministic scripted async speech & audio backends:

1. Multi-tab switching within the same workspace (Alpha, Beta, Gamma-Standby)
2. Split-screen visible vs same-group covered occlusion
3. Multi-window switching & external app focus races
4. Mid-speech Alt+Q interrupt + multi-turn conversation + live voice hot-switch
5. Unified pause lease expiry & manual mute/unmute
6. Real cross-edge-case checks (concurrent HTTP `/converse` across tabs, voice hot-switch
   persistence isolation, and stale blur / standby isolation invariants)
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from codewhisper.config import (
    DEFAULT_VOICE_PRESETS,
    AudioSettings,
    AzureSpeechSettings,
    CodeWhisperConfig,
    HubSettings,
    SummarizerSettings,
    VoicePreset,
)
from codewhisper.hub.server import create_app
from codewhisper.hub.state_machine import VoiceHubEngine
from codewhisper.models import RecognitionResult, SessionState
from codewhisper.speech.audio_io import generate_chime_wav
from codewhisper.speech.base import SpeechProvider

_TEST_TOKEN = "e2e-complex-bearer-token-987654321"
_TEST_PORT = 18765
_BASE_URL = f"http://127.0.0.1:{_TEST_PORT}"
_AUTH_HEADERS = {
    "Authorization": f"Bearer {_TEST_TOKEN}",
    "Host": f"127.0.0.1:{_TEST_PORT}",
}


@dataclass
class _AudioEventRecord:
    kind: str  # "play" | "record"
    interrupted: bool
    index: int


class ScriptedSpeechProvider(SpeechProvider):
    """Deterministic async speech provider recording every TTS voice/text and yielding scripted transcripts."""

    def __init__(self, transcripts: list[str | RecognitionResult] | None = None) -> None:
        self.name = "azure_personal_f0"
        self._transcripts: list[str | RecognitionResult] = list(transcripts or [])
        self.synthesized: list[tuple[str, str | None]] = []
        self.recognized_calls: int = 0
        self._ready = True

    def push_transcript(self, item: str | RecognitionResult) -> None:
        self._transcripts.append(item)

    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        self.synthesized.append((text, voice))
        return generate_chime_wav(freq_hz=440.0, duration_ms=25)

    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        _ = wav_bytes, language, coach_mode
        self.recognized_calls += 1
        if self._transcripts:
            item = self._transcripts.pop(0)
            if isinstance(item, RecognitionResult):
                return item
            return RecognitionResult(
                text=item,
                detected_language="en-US",
                provider=self.name,
                status="ok",
            )
        return RecognitionResult(
            text="default reply",
            detected_language="en-US",
            provider=self.name,
            status="ok",
        )

    def is_ready(self) -> bool:
        return self._ready


class DeterministicAudioController:
    """Thread/asyncio-synchronized audio double using asyncio.Event bridges for zero-flaky tests.

    Playback and recording run inside `asyncio.to_thread` in `VoiceHubEngine`, so each gate
    bridges cleanly between the event loop (`asyncio.Event`) and the worker thread
    (`threading.Event`) without blind sleeps.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._lock = threading.Lock()

        self.play_calls: int = 0
        self.play_interrupted: int = 0
        self.record_calls: int = 0
        self.record_interrupted: int = 0
        self.events: list[_AudioEventRecord] = []

        self._play_hold = False
        self._play_release = threading.Event()
        self._play_started_async = asyncio.Event()
        self._play_aborted_async = asyncio.Event()

        self._record_hold = False
        self._record_release = threading.Event()
        self._record_started_async = asyncio.Event()
        self._record_aborted_async = asyncio.Event()

        self._wav = generate_chime_wav(freq_hz=520.0, duration_ms=25)

    def _signal_async(self, ev: asyncio.Event) -> None:
        self._loop.call_soon_threadsafe(ev.set)

    def arm_play_hold(self) -> None:
        with self._lock:
            self._play_hold = True
            self._play_release.clear()
        self._play_started_async.clear()
        self._play_aborted_async.clear()

    def release_play(self, *, keep_unblocked: bool = True) -> None:
        with self._lock:
            if keep_unblocked:
                self._play_hold = False
            self._play_release.set()

    def arm_record_hold(self) -> None:
        with self._lock:
            self._record_hold = True
            self._record_release.clear()
        self._record_started_async.clear()
        self._record_aborted_async.clear()

    def release_record(self, *, keep_unblocked: bool = True) -> None:
        with self._lock:
            if keep_unblocked:
                self._record_hold = False
            self._record_release.set()

    async def wait_play_started(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._play_started_async.wait(), timeout=timeout)

    async def wait_play_aborted(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._play_aborted_async.wait(), timeout=timeout)

    async def wait_record_started(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._record_started_async.wait(), timeout=timeout)

    async def wait_record_aborted(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._record_aborted_async.wait(), timeout=timeout)

    def play_wav_interruptible(
        self,
        wav_bytes: bytes,
        stop_event: threading.Event,
        chunk_ms: int = 30,
    ) -> bool:
        _ = wav_bytes, chunk_ms
        with self._lock:
            self.play_calls += 1
            call_idx = self.play_calls
            hold = self._play_hold
        self._signal_async(self._play_started_async)

        if hold:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    with self._lock:
                        self.play_interrupted += 1
                        self.events.append(_AudioEventRecord("play", True, call_idx))
                    self._signal_async(self._play_aborted_async)
                    return False
                if self._play_release.wait(timeout=0.005):
                    break

        if stop_event.is_set():
            with self._lock:
                self.play_interrupted += 1
                self.events.append(_AudioEventRecord("play", True, call_idx))
            self._signal_async(self._play_aborted_async)
            return False

        with self._lock:
            self.events.append(_AudioEventRecord("play", False, call_idx))
        return True

    def record_utterance(
        self,
        stop_event: threading.Event,
        cfg: AudioSettings,
    ) -> tuple[bytes | None, str]:
        _ = cfg
        with self._lock:
            self.record_calls += 1
            call_idx = self.record_calls
            hold = self._record_hold
        self._signal_async(self._record_started_async)

        if hold:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    with self._lock:
                        self.record_interrupted += 1
                        self.events.append(_AudioEventRecord("record", True, call_idx))
                    self._signal_async(self._record_aborted_async)
                    return None, "interrupted"
                if self._record_release.wait(timeout=0.005):
                    break

        if stop_event.is_set():
            with self._lock:
                self.record_interrupted += 1
                self.events.append(_AudioEventRecord("record", True, call_idx))
            self._signal_async(self._record_aborted_async)
            return None, "interrupted"

        with self._lock:
            self.events.append(_AudioEventRecord("record", False, call_idx))
        return self._wav, "ok"

    def list_devices(self) -> dict[str, Any]:
        return {"ok": True, "inputs": [], "outputs": []}


@dataclass
class _HubHarness:
    client: httpx.AsyncClient
    engine: VoiceHubEngine
    speech: ScriptedSpeechProvider
    audio: DeterministicAudioController
    config_path: Path | None = None
    data_dir: Path | None = None

    async def get_status(self) -> dict[str, Any]:
        resp = await self.client.get("/status", headers=_AUTH_HEADERS)
        assert resp.status_code == 200
        return resp.json()

    async def register(
        self,
        *,
        session_id: str,
        cwd: str,
        enrolled_voice: bool = True,
        claude_session_id: str | None = None,
        label_hint: str | None = None,
        messaging_socket: str | None = None,
        messaging_token: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": session_id,
            "cwd": cwd,
            "enrolled_voice": enrolled_voice,
        }
        if claude_session_id is not None:
            payload["claude_session_id"] = claude_session_id
        if label_hint is not None:
            payload["label_hint"] = label_hint
        if messaging_socket is not None:
            payload["messaging_socket"] = messaging_socket
        if messaging_token is not None:
            payload["messaging_token"] = messaging_token
        resp = await self.client.post("/sessions/register", headers=_AUTH_HEADERS, json=payload)
        assert resp.status_code == 200
        return resp.json()

    async def vscode_focus(
        self,
        *,
        window_id: str,
        workspace_path: str,
        workspace_name: str,
        window_focused: bool,
        has_claude_tabs: bool = True,
        claude_visible: bool = True,
        active_claude_tab_label: str = "",
        visible_claude_tabs: list[str] | None = None,
        all_claude_tab_labels: list[str] | None = None,
        overlay_suppressed: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "window_id": window_id,
            "workspace_path": workspace_path,
            "workspace_name": workspace_name,
            "window_focused": window_focused,
            "has_claude_tabs": has_claude_tabs,
            "claude_visible": claude_visible,
            "active_claude_tab_label": active_claude_tab_label,
            "visible_claude_tabs": list(visible_claude_tabs or []),
            "all_claude_tab_labels": list(all_claude_tab_labels or []),
            "overlay_suppressed": overlay_suppressed,
        }
        resp = await self.client.post("/control/vscode-focus", headers=_AUTH_HEADERS, json=payload)
        assert resp.status_code == 200
        return resp.json()

    async def wait_session_state(
        self,
        session_id: str,
        expected: SessionState,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """Poll `/status` asynchronously until `session_id` reaches `expected`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = await self.get_status()
            for sess in st["sessions"]:
                if sess["session_id"] == session_id and sess["state"] == expected.value:
                    return sess
            await asyncio.sleep(0.01)
        st_final = await self.get_status()
        raise AssertionError(
            f"Session {session_id!r} did not reach state {expected.value!r} within {timeout}s; "
            f"last status={st_final}"
        )


@asynccontextmanager
async def _open_hub(
    tmp_path: Path,
    *,
    transcripts: list[str | RecognitionResult] | None = None,
    with_config_file: bool = False,
    default_park_lease_sec: float = 180.0,
    stop_dedup_window_sec: float = 15.0,
    blur_debounce_sec: float = 0.06,
    barge_in_enabled: bool = False,
    claude_projects_dir: Path | None = None,
) -> AsyncIterator[_HubHarness]:
    loop = asyncio.get_running_loop()
    data_dir = tmp_path / "codewhisper_data"
    data_dir.mkdir(parents=True, exist_ok=True)

    config_path: Path | None = None
    if with_config_file:
        config_path = data_dir / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "hub": {"port": _TEST_PORT, "custom_preserve": "isolated-tmp"},
                    "azure": {
                        "region": "eastus2",
                        "account_name": "test-speech-account",
                        "default_voice": "en-US-Ava:DragonHDV3Neural",
                        "voice_style": "",
                        "voice_role": "",
                        "speech_rate": "+5%",
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    cfg = CodeWhisperConfig(
        hub=HubSettings(
            port=_TEST_PORT,
            enable_overlay=False,
            follow_focus=True,
            default_park_lease_sec=default_park_lease_sec,
            stop_dedup_window_sec=stop_dedup_window_sec,
        ),
        azure=AzureSpeechSettings(
            region="eastus2",
            default_voice="en-US-Ava:DragonHDV3Neural",
            voice_style="",
            voice_role="",
            speech_rate="+5%",
            voice_presets=[VoicePreset(**p) for p in DEFAULT_VOICE_PRESETS],
        ),
        audio=AudioSettings(
            play_chimes=False,
            barge_in_enabled=barge_in_enabled,
        ),
        summarizer=SummarizerSettings(enabled=False),
    )

    speech = ScriptedSpeechProvider(transcripts=transcripts)
    audio = DeterministicAudioController(loop)
    engine = VoiceHubEngine(
        cfg,
        azure_provider=speech,
        fallback_provider=ScriptedSpeechProvider(),
        audio_manager=audio,
        port=_TEST_PORT,
        config_path=config_path,
        claude_projects_dir=claude_projects_dir,
    )
    engine._blur_debounce_sec = blur_debounce_sec

    app = create_app(
        engine,
        bearer_token=_TEST_TOKEN,
        port=_TEST_PORT,
        allow_test_host=False,
        enable_lifespan_tasks=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_BASE_URL, timeout=15.0) as client:
        harness = _HubHarness(
            client=client,
            engine=engine,
            speech=speech,
            audio=audio,
            config_path=config_path,
            data_dir=data_dir,
        )
        try:
            yield harness
        finally:
            audio.release_play(keep_unblocked=True)
            audio.release_record(keep_unblocked=True)
            await engine.shutdown()


def _session_by_id(status_json: dict[str, Any], session_id: str) -> dict[str, Any]:
    for sess in status_json["sessions"]:
        if sess["session_id"] == session_id:
            return sess
    raise KeyError(f"Session {session_id!r} not found in /status")


# ======================================================================
# Scenario Group 1: Multi-Tab Switching within Same Workspace
# ======================================================================


@pytest.mark.asyncio
async def test_multitab_switch_while_speaking_parks_and_resumes(tmp_path: Path) -> None:
    """Alpha SPEAKING -> focus switch to Beta aborts Alpha (focus_switch), Beta converses, switch back resumes Alpha."""
    ws_path = str(tmp_path / "WorkspaceOne")
    ws_name = "WorkspaceOne"

    async with _open_hub(
        tmp_path,
        transcripts=["beta reply confirmed", "alpha resumed reply"],
    ) as hub:
        # Focus Alpha, register Alpha -> binds tab_label="Alpha"
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta", "Gamma"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        # Focus Beta, register Beta -> binds tab_label="Beta"
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta", "Gamma"],
        )
        await hub.register(session_id="tab-beta", cwd=ws_path, enrolled_voice=True)

        # Verify distinct tab bindings
        st_init = await hub.get_status()
        assert _session_by_id(st_init, "tab-alpha")["tab_label"] == "Alpha"
        assert _session_by_id(st_init, "tab-beta")["tab_label"] == "Beta"

        # Return focus to Alpha and hold playback so Alpha sits deterministically in SPEAKING
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta", "Gamma"],
        )
        hub.audio.arm_play_hold()

        alpha_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Alpha long architecture summary.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_play_started()
        alpha_speaking = await hub.wait_session_state("tab-alpha", SessionState.SPEAKING)
        assert alpha_speaking["state"] == "speaking"

        # Switch active Claude tab to Beta while Alpha is actively SPEAKING
        ack_beta = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta", "Gamma"],
        )
        assert ack_beta["active_session_id"] == "tab-beta"

        # Verify Alpha playback aborted immediately with cancel_reason="focus_switch" and preserved interrupted_say
        await hub.audio.wait_play_aborted()
        assert hub.engine._runtimes["tab-alpha"].cancel_reason == "focus_switch"
        alpha_parked = await hub.wait_session_state("tab-alpha", SessionState.PARKED)
        assert alpha_parked["interrupted_say"] == "Alpha long architecture summary."
        assert not alpha_task.done()

        # Unblock playback so Beta can run a full concurrent POST /converse without deadlock
        hub.audio.release_play(keep_unblocked=True)
        beta_resp = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-beta",
                "cwd": ws_path,
                "say": "Beta status check.",
                "expect_reply": True,
                "max_wait_sec": 30.0,
            },
        )
        assert beta_resp.status_code == 200
        beta_data = beta_resp.json()
        assert beta_data["status"] == "ok"
        assert beta_data["transcript"] == "beta reply confirmed"

        # Switch focus back to Alpha -> Alpha's still-pending POST /converse auto-resumes & finishes cleanly
        ack_alpha = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta", "Gamma"],
        )
        assert ack_alpha["active_session_id"] == "tab-alpha"

        alpha_resp = await asyncio.wait_for(alpha_task, timeout=3.0)
        assert alpha_resp.status_code == 200
        alpha_data = alpha_resp.json()
        assert alpha_data["status"] == "ok"
        assert alpha_data["transcript"] == "alpha resumed reply"
        assert hub.audio.play_interrupted == 1
        # Alpha replayed its briefly-interrupted TTS (<15s) before listening
        alpha_tts = [text for text, _ in hub.speech.synthesized if text == "Alpha long architecture summary."]
        assert len(alpha_tts) == 2


@pytest.mark.asyncio
async def test_multitab_switch_while_listening_to_standby_tab_parks_without_stealing_voice(
    tmp_path: Path,
) -> None:
    """Alpha LISTENING + Gamma standby registration -> Gamma steals nothing; switching to Gamma parks Alpha & discards partial audio; switching back resumes Alpha."""
    ws_path = str(tmp_path / "WorkspaceTwo")
    ws_name = "WorkspaceTwo"

    async with _open_hub(tmp_path, transcripts=["after returning from gamma"]) as hub:
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha", "Gamma"],
        )
        s_alpha = await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)
        pool_0 = hub.engine.config.hub.voice_pool[0]
        assert s_alpha["voice_name"] == pool_0

        # Start Alpha converse and hold in LISTENING
        hub.audio.arm_record_hold()
        alpha_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Listening on Alpha.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("tab-alpha", SessionState.LISTENING)

        # Register Gamma as standby (enrolled_voice=False) while Alpha is actively LISTENING
        s_gamma = await hub.register(
            session_id="tab-gamma",
            cwd=ws_path,
            enrolled_voice=False,
        )
        assert s_gamma["enrolled_voice"] is False
        # Gamma did NOT steal pool[0] from Alpha and did NOT disrupt Alpha's active session
        assert s_gamma["voice_name"] != pool_0
        st_mid = await hub.get_status()
        assert st_mid["active_session_id"] == "tab-alpha"
        assert _session_by_id(st_mid, "tab-alpha")["state"] == "listening"
        assert _session_by_id(st_mid, "tab-alpha")["voice_name"] == pool_0
        assert hub.audio.record_interrupted == 0

        # Switch active Claude tab to standby/unenrolled tab "Gamma"
        ack_gamma = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Gamma",
            visible_claude_tabs=["Gamma"],
            all_claude_tab_labels=["Alpha", "Gamma"],
        )
        assert ack_gamma["active_session_id"] is None

        # Alpha aborts capture immediately, partial audio discarded (STT NOT called), state becomes PARKED
        await hub.audio.wait_record_aborted()
        assert hub.engine._runtimes["tab-alpha"].cancel_reason == "focus_switch"
        assert hub.audio.record_interrupted == 1
        assert hub.speech.recognized_calls == 0
        await hub.wait_session_state("tab-alpha", SessionState.PARKED)
        assert not alpha_task.done()

        # Switch focus back to Alpha -> auto-resumes listening cleanly without re-speaking TTS
        hub.audio.release_record(keep_unblocked=True)
        ack_alpha = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha", "Gamma"],
        )
        assert ack_alpha["active_session_id"] == "tab-alpha"

        alpha_resp = await asyncio.wait_for(alpha_task, timeout=3.0)
        assert alpha_resp.status_code == 200
        alpha_data = alpha_resp.json()
        assert alpha_data["status"] == "ok"
        assert alpha_data["transcript"] == "after returning from gamma"
        assert hub.speech.recognized_calls == 1
        assert [t for t, _ in hub.speech.synthesized] == ["Listening on Alpha."]


@pytest.mark.asyncio
async def test_multitab_busy_session_survives_switch_and_queues_stop_hook(tmp_path: Path) -> None:
    """Alpha finishes listening -> BUSY; switch to Beta; Alpha Stop hook queues without interrupting Beta."""
    ws_path = str(tmp_path / "WorkspaceThree")
    ws_name = "WorkspaceThree"

    async with _open_hub(
        tmp_path,
        transcripts=["alpha task start", "beta active reply"],
        stop_dedup_window_sec=0.0,
    ) as hub:
        # Register Alpha & Beta with distinct tab bindings
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        await hub.register(session_id="tab-beta", cwd=ws_path, enrolled_voice=True)

        # Alpha completes a voice turn and enters BUSY
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        r_alpha = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-alpha",
                "cwd": ws_path,
                "say": "What should Alpha work on?",
                "expect_reply": True,
            },
        )
        assert r_alpha.status_code == 200
        assert r_alpha.json()["status"] == "ok"
        assert _session_by_id(await hub.get_status(), "tab-alpha")["state"] == "busy"

        # Switch focus to Beta -> Alpha MUST remain BUSY (State 3 lossless background work)
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        assert _session_by_id(await hub.get_status(), "tab-alpha")["state"] == "busy"

        # Start Beta conversing and hold Beta in LISTENING so Beta owns audio hardware
        hub.audio.arm_record_hold()
        beta_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-beta",
                    "cwd": ws_path,
                    "say": "Beta is ready.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("tab-beta", SessionState.LISTENING)

        # Fire POST /hooks/stop for background Tab Alpha while Beta is actively LISTENING
        r_stop = await hub.client.post(
            "/hooks/stop",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-alpha",
                "cwd": ws_path,
                "text": "Alpha background refactoring completed cleanly.",
                "already_used_voice_tool": False,
            },
        )
        assert r_stop.status_code == 200
        stop_body = r_stop.json()
        assert stop_body["queued"] is True
        assert stop_body["reason"] == "scheduled"

        # Wait for async summarizer to enqueue Alpha's notice into the background FIFO queue
        await hub.engine.drain_background_tasks(timeout=2.0)

        # Beta MUST NOT be interrupted while LISTENING; Alpha's stop notice waits cleanly in background
        st_during_beta = await hub.get_status()
        assert _session_by_id(st_during_beta, "tab-beta")["state"] == "listening"
        assert _session_by_id(st_during_beta, "tab-alpha")["state"] == "busy"
        assert hub.audio.record_interrupted == 0
        # Notice is either queued in _tts_queue or held by background worker awaiting audio_lock release
        assert (
            st_during_beta["queue_depth"] >= 1
            or (hub.engine._queue_task is not None and not hub.engine._queue_task.done())
        )
        assert not any("Alpha background refactoring" in text for text, _ in hub.speech.synthesized)

        # Release Beta's recording -> Beta finishes cleanly, THEN queued Alpha Stop notice plays!
        hub.audio.release_record(keep_unblocked=True)
        beta_resp = await asyncio.wait_for(beta_task, timeout=3.0)
        assert beta_resp.status_code == 200
        assert beta_resp.json()["status"] == "ok"
        assert beta_resp.json()["transcript"] == "beta active reply"

        # Wait until the background TTS worker plays Alpha's queued Stop notice after Beta yields audio
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if any("Alpha background refactoring" in text for text, _ in hub.speech.synthesized):
                break
            await asyncio.sleep(0.02)
        assert any("Alpha background refactoring" in text for text, _ in hub.speech.synthesized)


# ======================================================================
# Scenario Group 2: Split-Screen Visible vs Same-Group Covered Occlusion
# ======================================================================


@pytest.mark.asyncio
async def test_split_screen_code_plus_claude_keeps_listening_uninterrupted(tmp_path: Path) -> None:
    """Split-screen (code focused left, Claude visible right) keeps Alpha LISTENING without pause."""
    ws_path = str(tmp_path / "SplitRepo")
    ws_name = "SplitRepo"

    async with _open_hub(tmp_path, transcripts=["keep editing left pane"]) as hub:
        await hub.vscode_focus(
            window_id="win-split",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        hub.audio.arm_record_hold()
        converse_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Standing by while you read code.",
                    "expect_reply": True,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("tab-alpha", SessionState.LISTENING)

        # User focuses the left code editor while Claude stays visible in the right split pane
        ack_split = await hub.vscode_focus(
            window_id="win-split",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        assert ack_split["paused_hidden_claude"] is False
        assert ack_split["paused_non_vscode"] is False
        assert ack_split["paused"] is False

        st = await hub.get_status()
        assert st["paused_hidden_claude"] is False
        assert st["paused_non_vscode"] is False
        assert _session_by_id(st, "tab-alpha")["state"] == "listening"
        assert hub.audio.record_interrupted == 0

        hub.audio.release_record(keep_unblocked=True)
        resp = await asyncio.wait_for(converse_task, timeout=3.0)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["transcript"] == "keep editing left pane"


@pytest.mark.asyncio
async def test_covered_claude_tab_pauses_immediately_and_resumes_on_uncover(tmp_path: Path) -> None:
    """Covering Claude with main.py in the same editor group pauses both SPEAKING & LISTENING, and uncovering auto-resumes."""
    ws_path = str(tmp_path / "CoverRepo")
    ws_name = "CoverRepo"

    async with _open_hub(
        tmp_path,
        transcripts=["resumed after speaking cover", "resumed after listening cover"],
    ) as hub:
        await hub.vscode_focus(
            window_id="win-cov",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        # ---- Phase A: Occlusion while SPEAKING ----
        hub.audio.arm_play_hold()
        speak_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Explaining the diff before occlusion.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_play_started()
        await hub.wait_session_state("tab-alpha", SessionState.SPEAKING)

        # Open main.py in SAME editor group covering Claude (`claude_visible=False`)
        ack_cover_1 = await hub.vscode_focus(
            window_id="win-cov",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            active_claude_tab_label="",
            visible_claude_tabs=[],
            all_claude_tab_labels=["Alpha"],
        )
        assert ack_cover_1["paused_hidden_claude"] is True
        await hub.audio.wait_play_aborted()
        assert hub.engine._runtimes["tab-alpha"].cancel_reason == "hidden_claude"

        st_cov_1 = await hub.get_status()
        assert st_cov_1["paused_hidden_claude"] is True
        assert _session_by_id(st_cov_1, "tab-alpha")["state"] == "parked"
        assert _session_by_id(st_cov_1, "tab-alpha")["interrupted_say"] == "Explaining the diff before occlusion."
        assert not speak_task.done()

        # Uncover Claude tab -> paused_hidden_claude clears and pending /converse auto-resumes!
        hub.audio.release_play(keep_unblocked=True)
        ack_uncover_1 = await hub.vscode_focus(
            window_id="win-cov",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        assert ack_uncover_1["paused_hidden_claude"] is False

        resp_a = await asyncio.wait_for(speak_task, timeout=3.0)
        assert resp_a.status_code == 200
        assert resp_a.json()["status"] == "ok"
        assert resp_a.json()["transcript"] == "resumed after speaking cover"

        # ---- Phase B: Occlusion while LISTENING ----
        hub.audio.arm_record_hold()
        listen_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Ready for second question.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("tab-alpha", SessionState.LISTENING)
        rec_before = hub.speech.recognized_calls

        # Cover Claude again mid-capture
        await hub.vscode_focus(
            window_id="win-cov",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            active_claude_tab_label="",
            visible_claude_tabs=[],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.audio.wait_record_aborted()
        assert hub.engine._runtimes["tab-alpha"].cancel_reason == "hidden_claude"
        assert hub.speech.recognized_calls == rec_before  # partial audio discarded!
        st_cov_2 = await hub.get_status()
        assert st_cov_2["paused_hidden_claude"] is True
        assert _session_by_id(st_cov_2, "tab-alpha")["state"] == "parked"

        # Uncover Claude -> auto-resumes listening cleanly
        hub.audio.release_record(keep_unblocked=True)
        await hub.vscode_focus(
            window_id="win-cov",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        resp_b = await asyncio.wait_for(listen_task, timeout=3.0)
        assert resp_b.status_code == 200
        assert resp_b.json()["status"] == "ok"
        assert resp_b.json()["transcript"] == "resumed after listening cover"
        assert (await hub.get_status())["paused_hidden_claude"] is False


# ======================================================================
# Scenario Group 3: Multi-Window Switching & External App Focus Races
# ======================================================================


@pytest.mark.asyncio
async def test_multiwindow_stale_blur_after_new_window_focus_does_not_pause(tmp_path: Path) -> None:
    """Window 2 gains focus FIRST, then stale blur from Window 1 arrives -> Window 2 stays active & uninterrupted."""
    repo_a = str(tmp_path / "RepoA")
    repo_b = str(tmp_path / "RepoB")

    async with _open_hub(tmp_path, transcripts=["repo b stays uninterrupted"], blur_debounce_sec=0.05) as hub:
        await hub.register(session_id="sess-a", cwd=repo_a, enrolled_voice=True)
        await hub.register(session_id="sess-b", cwd=repo_b, enrolled_voice=True)

        # Window 1 initially focused
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=repo_a,
            workspace_name="RepoA",
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="TabA",
            visible_claude_tabs=["TabA"],
            all_claude_tab_labels=["TabA"],
        )
        assert (await hub.get_status())["active_session_id"] == "sess-a"

        # User switches to Window 2: win-2 focus arrives FIRST
        ack_w2 = await hub.vscode_focus(
            window_id="win-2",
            workspace_path=repo_b,
            workspace_name="RepoB",
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="TabB",
            visible_claude_tabs=["TabB"],
            all_claude_tab_labels=["TabB"],
        )
        assert ack_w2["active_session_id"] == "sess-b"
        assert ack_w2["paused_non_vscode"] is False

        # Start active /converse on Window 2 (held in LISTENING)
        hub.audio.arm_record_hold()
        w2_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "sess-b",
                    "cwd": repo_b,
                    "say": "Listening in RepoB.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("sess-b", SessionState.LISTENING)

        # Delayed stale blur from Window 1 arrives AFTER Window 2 is already focused & listening
        ack_stale_blur = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=repo_a,
            workspace_name="RepoA",
            window_focused=False,
            claude_visible=True,
            active_claude_tab_label="TabA",
            visible_claude_tabs=["TabA"],
            all_claude_tab_labels=["TabA"],
        )
        # Wait past blur debounce window to confirm no deferred pause fires
        await asyncio.sleep(0.08)

        assert ack_stale_blur["paused_non_vscode"] is False
        st = await hub.get_status()
        assert st["paused_non_vscode"] is False
        assert st["active_session_id"] == "sess-b"
        assert _session_by_id(st, "sess-b")["state"] == "listening"
        assert hub.audio.record_interrupted == 0

        hub.audio.release_record(keep_unblocked=True)
        resp = await asyncio.wait_for(w2_task, timeout=3.0)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["transcript"] == "repo b stays uninterrupted"


@pytest.mark.asyncio
async def test_switch_to_external_app_pauses_and_stale_unfocused_heartbeat_cannot_wake(
    tmp_path: Path,
) -> None:
    """Alt+Tab to Chrome pauses Window 1; background heartbeat from Window 2 cannot wake; Alt+Tab back resumes."""
    repo_a = str(tmp_path / "RepoA")
    repo_b = str(tmp_path / "RepoB")

    async with _open_hub(tmp_path, transcripts=["back from chrome"], blur_debounce_sec=0.05) as hub:
        await hub.register(session_id="sess-a", cwd=repo_a, enrolled_voice=True)
        await hub.register(session_id="sess-b", cwd=repo_b, enrolled_voice=True)

        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=repo_a,
            workspace_name="RepoA",
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="TabA",
            visible_claude_tabs=["TabA"],
            all_claude_tab_labels=["TabA"],
        )
        await hub.vscode_focus(
            window_id="win-2",
            workspace_path=repo_b,
            workspace_name="RepoB",
            window_focused=False,
            claude_visible=True,
            active_claude_tab_label="TabB",
            visible_claude_tabs=["TabB"],
            all_claude_tab_labels=["TabB"],
        )

        # Window 1 actively LISTENING
        hub.audio.arm_record_hold()
        w1_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "sess-a",
                    "cwd": repo_a,
                    "say": "Listening in RepoA.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("sess-a", SessionState.LISTENING)

        # User Alt+Tabs to Chrome -> Window 1 loses focus
        await hub.vscode_focus(
            window_id="win-1",
            workspace_path=repo_a,
            workspace_name="RepoA",
            window_focused=False,
            claude_visible=True,
            active_claude_tab_label="TabA",
            visible_claude_tabs=["TabA"],
            all_claude_tab_labels=["TabA"],
        )

        # After blur debounce expires, paused_non_vscode=True and sess-a aborts & parks
        await hub.audio.wait_record_aborted()
        assert hub.engine._runtimes["sess-a"].cancel_reason == "non_vscode"
        await hub.wait_session_state("sess-a", SessionState.PARKED)
        assert (await hub.get_status())["paused_non_vscode"] is True
        assert hub.speech.recognized_calls == 0

        # Background unfocused heartbeat from Window 2 MUST NOT wake paused_non_vscode
        ack_bg = await hub.vscode_focus(
            window_id="win-2",
            workspace_path=repo_b,
            workspace_name="RepoB",
            window_focused=False,
            claude_visible=True,
            active_claude_tab_label="TabB",
            visible_claude_tabs=["TabB"],
            all_claude_tab_labels=["TabB"],
        )
        assert ack_bg["paused_non_vscode"] is True
        st_still_paused = await hub.get_status()
        assert st_still_paused["paused_non_vscode"] is True
        assert _session_by_id(st_still_paused, "sess-a")["state"] == "parked"
        assert not w1_task.done()

        # User Alt+Tabs back to Window 1 -> paused_non_vscode clears and sess-a auto-resumes!
        hub.audio.release_record(keep_unblocked=True)
        ack_back = await hub.vscode_focus(
            window_id="win-1",
            workspace_path=repo_a,
            workspace_name="RepoA",
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="TabA",
            visible_claude_tabs=["TabA"],
            all_claude_tab_labels=["TabA"],
        )
        assert ack_back["paused_non_vscode"] is False

        resp = await asyncio.wait_for(w1_task, timeout=3.0)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["transcript"] == "back from chrome"


# ======================================================================
# Scenario Group 4: Mid-Speech Alt+Q Interrupt & Live Voice Hot-Switch
# ======================================================================


@pytest.mark.asyncio
async def test_mid_speech_alt_q_interrupt_jumps_to_listening_without_parking(tmp_path: Path) -> None:
    """Alt+Q (`POST /control/interrupt`) mid-TTS aborts playback with barge_in, skips parking, and listens immediately."""
    ws_path = str(tmp_path / "RepoA")
    ws_name = "RepoA"

    async with _open_hub(tmp_path, transcripts=["skip details and deploy now"]) as hub:
        await hub.vscode_focus(
            window_id="win-a",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        # Hold both play and record so we can observe SPEAKING -> interrupt -> LISTENING deterministically
        hub.audio.arm_play_hold()
        hub.audio.arm_record_hold()

        long_say = "Let me walk you through all twelve refactoring steps one by one."
        converse_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": long_say,
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_play_started()
        await hub.wait_session_state("tab-alpha", SessionState.SPEAKING)

        # Companion sends POST /control/interrupt targeting workspace "RepoA"
        # Track state transitions AND cancel_reason snapshot to prove barge_in & zero parking/muting
        observed_states: list[str] = []
        observed_cancel_reasons: list[str] = []

        def _capture_snapshot(snap: Any) -> None:
            for s in snap.sessions:
                if s.session_id == "tab-alpha":
                    observed_states.append(s.state.value)
                    rt = hub.engine._runtimes.get("tab-alpha")
                    if rt is not None and rt.cancel_reason:
                        observed_cancel_reasons.append(rt.cancel_reason)

        hub.engine.add_status_listener(_capture_snapshot)
        try:
            # Verify workspace_name lookup works cleanly via target="RepoA"
            r_int = await hub.client.post(
                "/control/interrupt",
                headers=_AUTH_HEADERS,
                json={"target": "RepoA"},
            )
            assert r_int.status_code == 200
            int_body = r_int.json()
            assert int_body["interrupted"] is True
            assert int_body["session_id"] == "tab-alpha"
            assert "barge_in" in observed_cancel_reasons
            # Wait until TTS aborts and session jumps directly into LISTENING
            await hub.audio.wait_play_aborted()
            await hub.audio.wait_record_started()

            st_listening = await hub.get_status()
            assert st_listening["muted"] is False
            assert st_listening["paused"] is False
            alpha_now = _session_by_id(st_listening, "tab-alpha")
            assert alpha_now["state"] == "listening"
            assert alpha_now["interrupted_say"] == long_say
            assert "parked" not in observed_states

            # Release recording -> converse returns status="ok" with user's interrupting transcript
            hub.audio.release_record(keep_unblocked=True)
            resp = await asyncio.wait_for(converse_task, timeout=3.0)
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "ok"
        finally:
            hub.engine.remove_status_listener(_capture_snapshot)
        assert body["transcript"] == "skip details and deploy now"
        assert hub.audio.play_interrupted == 1


@pytest.mark.asyncio
async def test_live_voice_preset_cycle_and_custom_role_across_multiturn_conversation(
    tmp_path: Path,
) -> None:
    """POST /control/voice cycles ava -> xiaochen -> meera -> ava live across turns, plus custom Xiaomo role/style & clean reset."""
    ws_path = str(tmp_path / "VoiceCycleRepo")
    ws_name = "VoiceCycleRepo"

    async with _open_hub(
        tmp_path,
        transcripts=["turn 1 ok", "turn 2 ok", "turn 3 ok", "turn 4 ok", "turn 5 ok"],
        with_config_file=True,
    ) as hub:
        assert hub.config_path is not None
        await hub.vscode_focus(
            window_id="win-v",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        # Turn 1: default preset -> Ava HD V3
        r1 = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={"session_id": "tab-alpha", "cwd": ws_path, "say": "Turn one.", "expect_reply": True},
        )
        assert r1.status_code == 200 and r1.json()["status"] == "ok"
        assert hub.speech.synthesized[-1] == ("Turn one.", "en-US-Ava:DragonHDV3Neural")

        # Voice cycle #1 -> Xiaochen HD V3
        rv1 = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={"cycle": True, "persist": True},
        )
        assert rv1.status_code == 200
        assert rv1.json()["ok"] is True
        assert rv1.json()["voice"] == "zh-CN-Xiaochen:DragonHDV3Neural"
        assert rv1.json()["label"] == "晓辰 (中文 HD V3)"
        assert rv1.json()["persisted"] is True

        st1 = await hub.get_status()
        assert st1["current_voice"] == "zh-CN-Xiaochen:DragonHDV3Neural"
        assert st1["current_voice_label"] == "晓辰 (中文 HD V3)"
        assert st1["current_voice_preset_id"] == "xiaochen"
        assert [p["id"] for p in st1["voice_presets"]] == ["ava", "xiaochen", "meera"]

        # Turn 2 immediately receives Xiaochen
        r2 = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={"session_id": "tab-alpha", "cwd": ws_path, "say": "Turn two.", "expect_reply": True},
        )
        assert r2.status_code == 200 and r2.json()["status"] == "ok"
        assert hub.speech.synthesized[-1] == ("Turn two.", "zh-CN-Xiaochen:DragonHDV3Neural")

        # Voice cycle #2 -> Meera HD V3
        rv2 = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={"cycle": True, "persist": True},
        )
        assert rv2.status_code == 200
        assert rv2.json()["voice"] == "en-IN-Meera:DragonHDV3Neural"
        assert rv2.json()["label"] == "Meera (印度英语 HD V3)"

        # Turn 3 immediately receives Meera
        r3 = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={"session_id": "tab-alpha", "cwd": ws_path, "say": "Turn three.", "expect_reply": True},
        )
        assert r3.status_code == 200 and r3.json()["status"] == "ok"
        assert hub.speech.synthesized[-1] == ("Turn three.", "en-IN-Meera:DragonHDV3Neural")

        # Voice cycle #3 -> wraps cleanly back to Ava HD V3
        rv3 = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={"cycle": True, "persist": True},
        )
        assert rv3.status_code == 200
        assert rv3.json()["preset_id"] == "ava"
        assert rv3.json()["voice"] == "en-US-Ava:DragonHDV3Neural"

        r4 = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={"session_id": "tab-alpha", "cwd": ws_path, "say": "Turn four.", "expect_reply": True},
        )
        assert r4.status_code == 200 and r4.json()["status"] == "ok"
        assert hub.speech.synthesized[-1] == ("Turn four.", "en-US-Ava:DragonHDV3Neural")

        # Custom voice + style + role + rate -> persisted atomically into tmp_path/config.json
        rv_custom = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={
                "voice": "zh-CN-XiaomoNeural",
                "style": "cheerful",
                "role": "Girl",
                "rate": "+0%",
                "persist": True,
            },
        )
        assert rv_custom.status_code == 200
        assert rv_custom.json() == {
            "ok": True,
            "preset_id": "",
            "label": "zh-CN-XiaomoNeural",
            "voice": "zh-CN-XiaomoNeural",
            "style": "cheerful",
            "role": "Girl",
            "rate": "+0%",
            "persisted": True,
        }
        disk_custom = json.loads(hub.config_path.read_text(encoding="utf-8"))
        assert disk_custom["hub"]["custom_preserve"] == "isolated-tmp"
        assert disk_custom["azure"]["account_name"] == "test-speech-account"
        assert disk_custom["azure"]["default_voice"] == "zh-CN-XiaomoNeural"
        assert disk_custom["azure"]["voice_style"] == "cheerful"
        assert disk_custom["azure"]["voice_role"] == "Girl"
        assert disk_custom["azure"]["speech_rate"] == "+0%"

        r5 = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={"session_id": "tab-alpha", "cwd": ws_path, "say": "Turn five.", "expect_reply": True},
        )
        assert r5.status_code == 200 and r5.json()["status"] == "ok"
        assert hub.speech.synthesized[-1] == ("Turn five.", "zh-CN-XiaomoNeural")

        # Switch back to preset_id="ava" -> clears style/role and restores rate="+5%" both live and on disk
        rv_ava = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={"preset_id": "ava", "persist": True},
        )
        assert rv_ava.status_code == 200
        assert rv_ava.json() == {
            "ok": True,
            "preset_id": "ava",
            "label": "Ava (美式 HD V3)",
            "voice": "en-US-Ava:DragonHDV3Neural",
            "style": "",
            "role": "",
            "rate": "+5%",
            "persisted": True,
        }
        disk_ava = json.loads(hub.config_path.read_text(encoding="utf-8"))
        assert disk_ava["azure"]["default_voice"] == "en-US-Ava:DragonHDV3Neural"
        assert disk_ava["azure"]["voice_style"] == ""
        assert disk_ava["azure"]["voice_role"] == ""
        assert disk_ava["azure"]["speech_rate"] == "+5%"


# ======================================================================
# Scenario Group 5: 180s Unified Pause Lease Expiry & Manual Mute/Unmute
# ======================================================================


@pytest.mark.asyncio
async def test_manual_mute_pause_and_unmute_resume_within_lease(tmp_path: Path) -> None:
    """LISTENING -> POST /control/mute(true) aborts capture & parks -> unmute resumes listening cleanly."""
    ws_path = str(tmp_path / "MuteRepo")
    ws_name = "MuteRepo"

    async with _open_hub(tmp_path, transcripts=["resumed after manual unmute"]) as hub:
        await hub.vscode_focus(
            window_id="win-m",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        hub.audio.arm_record_hold()
        converse_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Listening before mute.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        await hub.audio.wait_record_started()
        await hub.wait_session_state("tab-alpha", SessionState.LISTENING)

        # Manual mute via HTTP endpoint
        r_mute = await hub.client.post("/control/mute", headers=_AUTH_HEADERS, json={"muted": True})
        assert r_mute.status_code == 200
        assert r_mute.json() == {"muted": True}

        await hub.audio.wait_record_aborted()
        assert hub.engine._runtimes["tab-alpha"].cancel_reason == "muted"
        assert hub.speech.recognized_calls == 0
        await hub.wait_session_state("tab-alpha", SessionState.PARKED)
        st_muted = await hub.get_status()
        assert st_muted["muted"] is True
        assert st_muted["paused"] is True
        assert not converse_task.done()

        # Unmute within lease -> auto-resumes listening without re-speaking TTS
        hub.audio.release_record(keep_unblocked=True)
        r_unmute = await hub.client.post("/control/mute", headers=_AUTH_HEADERS, json={"muted": False})
        assert r_unmute.status_code == 200
        assert r_unmute.json() == {"muted": False}

        resp = await asyncio.wait_for(converse_task, timeout=3.0)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["transcript"] == "resumed after manual unmute"
        assert [t for t, _ in hub.speech.synthesized] == ["Listening before mute."]


@pytest.mark.asyncio
async def test_park_lease_timeout_returns_clean_status_and_allows_reenroll(tmp_path: Path) -> None:
    """Short park lease expires cleanly via HTTP 200 parked_timeout; uncovering & calling /converse succeeds immediately."""
    ws_path = str(tmp_path / "LeaseRepo")
    ws_name = "LeaseRepo"

    async with _open_hub(
        tmp_path,
        transcripts=["fresh turn after lease timeout"],
        default_park_lease_sec=0.35,
    ) as hub:
        await hub.vscode_focus(
            window_id="win-lease",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        # Cover Claude BEFORE converse enters the pause gate
        ack_cov = await hub.vscode_focus(
            window_id="win-lease",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            active_claude_tab_label="",
            visible_claude_tabs=[],
            all_claude_tab_labels=["Alpha"],
        )
        assert ack_cov["paused_hidden_claude"] is True

        # Send POST /converse omitting max_wait_sec so the Hub honors config.hub.default_park_lease_sec (0.35s)
        t0 = time.monotonic()
        r_timeout = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-alpha",
                "cwd": ws_path,
                "say": "Waiting while hidden.",
                "expect_reply": True,
            },
        )
        elapsed = time.monotonic() - t0
        assert r_timeout.status_code == 200
        body_timeout = r_timeout.json()
        assert body_timeout["status"] == "parked_timeout"
        assert body_timeout["should_retry"] is False
        assert elapsed < 2.0  # proved 0.35s configured default lease expired promptly instead of 180s!
        assert _session_by_id(await hub.get_status(), "tab-alpha")["state"] == "idle"

        # Uncover Claude tab and start a fresh POST /converse -> succeeds immediately with status="ok"
        ack_vis = await hub.vscode_focus(
            window_id="win-lease",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha"],
        )
        assert ack_vis["paused_hidden_claude"] is False

        r_fresh = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-alpha",
                "cwd": ws_path,
                "say": "Welcome back.",
                "expect_reply": True,
            },
        )
        assert r_fresh.status_code == 200
        fresh_body = r_fresh.json()
        assert fresh_body["status"] == "ok"
        assert fresh_body["transcript"] == "fresh turn after lease timeout"


# ======================================================================
# Scenario Group 6: Real Cross-Edge-Case Checks (Concurrent Multi-Tab,
# Interrupt Target Edge Cases, Standby Pipe + Hot-Switch Interaction)
# ======================================================================


@pytest.mark.asyncio
async def test_concurrent_multitab_converse_gather_and_interrupt_workspace_name_alias(
    tmp_path: Path,
) -> None:
    """True concurrent asyncio.gather POST /converse across 2 tabs + /control/interrupt workspace_name fallback."""
    ws_path = str(tmp_path / "ConcurrentRepo")
    ws_name = "ConcurrentRepo"

    async with _open_hub(
        tmp_path,
        transcripts=["alpha concurrent reply", "beta concurrent reply"],
    ) as hub:
        # Register Alpha & Beta bound to distinct tabs
        await hub.vscode_focus(
            window_id="win-c",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)

        await hub.vscode_focus(
            window_id="win-c",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        await hub.register(session_id="tab-beta", cwd=ws_path, enrolled_voice=True)

        # Focus Alpha and launch BOTH Alpha and Beta POST /converse concurrently over ASGI
        await hub.vscode_focus(
            window_id="win-c",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        hub.audio.arm_play_hold()

        alpha_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-alpha",
                    "cwd": ws_path,
                    "say": "Alpha speaking concurrently.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )
        beta_task = asyncio.create_task(
            hub.client.post(
                "/converse",
                headers=_AUTH_HEADERS,
                json={
                    "session_id": "tab-beta",
                    "cwd": ws_path,
                    "say": "Beta queued while parked.",
                    "expect_reply": True,
                    "max_wait_sec": 30.0,
                },
            )
        )

        # Alpha enters SPEAKING while Beta deterministically parks waiting for focus
        await hub.audio.wait_play_started()
        await hub.wait_session_state("tab-alpha", SessionState.SPEAKING)
        await hub.wait_session_state("tab-beta", SessionState.PARKED)

        # Send POST /control/interrupt with {"workspace_name": ws_name} (alternate companion payload)
        # Alpha must still be interrupted cleanly (resolves active SPEAKING session via workspace_name)!
        r_int = await hub.client.post(
            "/control/interrupt",
            headers=_AUTH_HEADERS,
            json={"workspace_name": ws_name},
        )
        assert r_int.status_code == 200
        assert r_int.json()["interrupted"] is True
        assert r_int.json()["session_id"] == "tab-alpha"

        await hub.audio.wait_play_aborted()
        # Alpha finishes its turn cleanly after manual barge-in
        alpha_resp = await asyncio.wait_for(alpha_task, timeout=3.0)
        assert alpha_resp.status_code == 200
        assert alpha_resp.json()["status"] == "ok"
        assert alpha_resp.json()["transcript"] == "alpha concurrent reply"

        # Now switch focus to Beta -> Beta wakes from PARKED and begins SPEAKING while Alpha is BUSY!
        # Keep play held so we can also prove the multi-tab regression:
        # tab-alpha was registered FIRST (now BUSY), tab-beta is SECOND (now SPEAKING),
        # and POST /control/interrupt {"workspace_name": ws_name} MUST interrupt tab-beta (the SPEAKING tab)!
        hub.audio.arm_play_hold()
        await hub.vscode_focus(
            window_id="win-c",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Beta",
            visible_claude_tabs=["Alpha", "Beta"],
            all_claude_tab_labels=["Alpha", "Beta"],
        )
        await hub.audio.wait_play_started()
        await hub.wait_session_state("tab-beta", SessionState.SPEAKING)
        assert _session_by_id(await hub.get_status(), "tab-alpha")["state"] == "busy"

        r_int_beta = await hub.client.post(
            "/control/interrupt",
            headers=_AUTH_HEADERS,
            json={"workspace_name": ws_name},
        )
        assert r_int_beta.status_code == 200
        assert r_int_beta.json()["interrupted"] is True
        assert r_int_beta.json()["session_id"] == "tab-beta"
        await hub.audio.wait_play_aborted()

        beta_resp = await asyncio.wait_for(beta_task, timeout=3.0)
        assert beta_resp.status_code == 200
        assert beta_resp.json()["status"] == "ok"
        assert beta_resp.json()["transcript"] == "beta concurrent reply"


@pytest.mark.asyncio
async def test_multitab_voice_hotswitch_followed_by_new_tab_enrollment_and_standby_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After POST /control/voice hot-switches voice to Meera, `/control/start-voice` upgrading a standby tab works seamlessly."""
    from codewhisper.hub import state_machine as sm_mod

    ws_path = str(tmp_path / "StartVoiceRepo")
    ws_name = "StartVoiceRepo"
    pipe_gamma = r"\\.\pipe\LOCAL\cc-msg-1234567890abcdef1234567890abcdef"
    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    async with _open_hub(tmp_path, transcripts=["gamma spoke"], with_config_file=True) as hub:
        await hub.vscode_focus(
            window_id="win-sv",
            workspace_path=ws_path,
            workspace_name=ws_name,
            window_focused=True,
            active_claude_tab_label="Alpha",
            visible_claude_tabs=["Alpha"],
            all_claude_tab_labels=["Alpha", "Gamma"],
        )
        await hub.register(session_id="tab-alpha", cwd=ws_path, enrolled_voice=True)
        await hub.register(
            session_id="tab-gamma",
            cwd=ws_path,
            enrolled_voice=False,
            messaging_socket=pipe_gamma,
            messaging_token="tok-gamma-secret",
        )

        # Hot-switch voice to Meera via POST /control/voice
        rv = await hub.client.post(
            "/control/voice",
            headers=_AUTH_HEADERS,
            json={"preset_id": "meera", "persist": True},
        )
        assert rv.status_code == 200
        assert rv.json()["voice"] == "en-IN-Meera:DragonHDV3Neural"

        # User focuses Gamma tab and triggers one-click Start Voice via POST /control/start-voice
        r_start = await hub.client.post(
            "/control/start-voice",
            headers=_AUTH_HEADERS,
            json={
                "workspace_path": ws_path,
                "workspace_name": ws_name,
                "tab_label": "Gamma",
                "prompt": "/voice",
            },
        )
        assert r_start.status_code == 200
        start_body = r_start.json()
        assert start_body["started"] is True
        assert start_body["method"] == "messaging_pipe"
        assert start_body["session_id"] == "tab-gamma"
        assert injected == [(pipe_gamma, "tok-gamma-secret", "/voice")]

        # Confirm secret pipe token never leaked in /status
        st_raw = await hub.client.get("/status", headers=_AUTH_HEADERS)
        assert "tok-gamma-secret" not in st_raw.text
        assert pipe_gamma not in st_raw.text
        assert st_raw.json()["active_session_id"] == "tab-gamma"

        # Gamma immediately converses cleanly AND inherits the hot-switched Meera voice (both normal & coach_mode!)
        r_conv = await hub.client.post(
            "/converse",
            headers=_AUTH_HEADERS,
            json={
                "session_id": "tab-gamma",
                "cwd": ws_path,
                "say": "Gamma voice started.",
                "expect_reply": True,
                "coach_mode": True,
            },
        )
        assert r_conv.status_code == 200
        assert r_conv.json()["status"] == "ok"
        assert r_conv.json()["transcript"] == "gamma spoke"
        assert hub.speech.synthesized[-1] == (
            "Gamma voice started.",
            "en-IN-Meera:DragonHDV3Neural",
        )
        # Newly registered Tab Delta also inherits Meera instead of reverting to voice_pool[0] (Ava)
        reg_delta = await hub.register(session_id="tab-delta", cwd=ws_path, enrolled_voice=True)
        assert reg_delta["voice_name"] == "en-IN-Meera:DragonHDV3Neural"


@pytest.mark.asyncio
async def test_multitab_http_start_voice_isolates_blank_and_named_tabs_by_claude_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full HTTP `/control/start-voice` E2E: blank 'Claude Code' waits for its own pipe and named tabs route accurately."""
    import re
    from codewhisper.hub import state_machine as sm_mod

    ws_path = str(tmp_path / "MultiTabWorkspace")
    ws_name = "MultiTabWorkspace"
    claude_projects = tmp_path / "claude_projects"
    slug = re.sub(r"[^a-zA-Z0-9]", "-", ws_path.rstrip("/\\"))
    proj_dir = claude_projects / slug
    proj_dir.mkdir(parents=True, exist_ok=True)

    sid_alpha = "1111aaaa-1111-1111-1111-111111111111"
    sid_beta = "2222bbbb-2222-2222-2222-222222222222"
    sid_blank = "3333cccc-3333-3333-3333-333333333333"

    # Alpha has sidecar custom title; Beta has JSONL AI title
    (proj_dir / sid_alpha).mkdir(parents=True, exist_ok=True)
    (proj_dir / sid_alpha / "custom-title.json").write_text(
        json.dumps({"customTitle": "claude-voice"}),
        encoding="utf-8",
    )
    (proj_dir / f"{sid_beta}.jsonl").write_text(
        json.dumps({"type": "ai-title", "aiTitle": "科研skill自我优化"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    pipe_alpha = r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111"
    pipe_beta = r"\\.\pipe\LOCAL\cc-msg-22222222222222222222222222222222"
    pipe_blank = r"\\.\pipe\LOCAL\cc-msg-33333333333333333333333333333333"

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    async with _open_hub(tmp_path, claude_projects_dir=claude_projects) as hub:
        await hub.register(
            session_id="tab-alpha",
            cwd=ws_path,
            enrolled_voice=False,
            claude_session_id=sid_alpha,
            messaging_socket=pipe_alpha,
            messaging_token="tok-alpha",
        )
        await hub.register(
            session_id="tab-beta",
            cwd=ws_path,
            enrolled_voice=False,
            claude_session_id=sid_beta,
            messaging_socket=pipe_beta,
            messaging_token="tok-beta",
        )

        # 1. User opens blank 'Claude Code' tab and presses Alt+Q before its MCP finishes booting:
        # Hub MUST return no_standby_session_with_pipe (triggering extension wait_pipe) without hijacking Beta or Alpha.
        r_wait = await hub.client.post(
            "/control/start-voice",
            headers=_AUTH_HEADERS,
            json={
                "workspace_path": ws_path,
                "workspace_name": ws_name,
                "tab_label": "Claude Code",
                "prompt": "/voice",
            },
        )
        assert r_wait.status_code == 200
        assert r_wait.json() == {
            "started": False,
            "method": "none",
            "reason": "no_standby_session_with_pipe",
        }
        assert injected == []

        # 2. Blank tab's own MCP registers; next retry injects strictly into tab-blank.
        await hub.register(
            session_id="tab-blank",
            cwd=ws_path,
            enrolled_voice=False,
            claude_session_id=sid_blank,
            messaging_socket=pipe_blank,
            messaging_token="tok-blank",
        )
        r_blank = await hub.client.post(
            "/control/start-voice",
            headers=_AUTH_HEADERS,
            json={
                "workspace_path": ws_path,
                "workspace_name": ws_name,
                "tab_label": "Claude Code",
                "prompt": "/voice",
            },
        )
        assert r_blank.status_code == 200
        assert r_blank.json()["started"] is True
        assert r_blank.json()["session_id"] == "tab-blank"
        assert injected == [(pipe_blank, "tok-blank", "/voice")]

        # 3. User switches to Alpha ('claude-voice') and presses Alt+Q -> injects strictly into tab-alpha.
        r_alpha = await hub.client.post(
            "/control/start-voice",
            headers=_AUTH_HEADERS,
            json={
                "workspace_path": ws_path,
                "workspace_name": ws_name,
                "tab_label": "claude-voice",
                "prompt": "/voice",
            },
        )
        assert r_alpha.status_code == 200
        assert r_alpha.json()["started"] is True
        assert r_alpha.json()["session_id"] == "tab-alpha"
        assert injected[-1] == (pipe_alpha, "tok-alpha", "/voice")

        # 4. User switches to Beta ('科研skill自我优化') and presses Alt+Q -> injects strictly into tab-beta.
        r_beta = await hub.client.post(
            "/control/start-voice",
            headers=_AUTH_HEADERS,
            json={
                "workspace_path": ws_path,
                "workspace_name": ws_name,
                "tab_label": "科研skill自我优化",
                "prompt": "/voice",
            },
        )
        assert r_beta.status_code == 200
        assert r_beta.json()["started"] is True
        assert r_beta.json()["session_id"] == "tab-beta"
        assert injected[-1] == (pipe_beta, "tok-beta", "/voice")

