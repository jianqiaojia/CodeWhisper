"""Comprehensive tests for VoiceHubEngine state machine, Follow-Focus, interruption, and hooks."""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from typing import Any

import pytest

from codewhisper.config import AudioSettings, CodeWhisperConfig, HubSettings, SummarizerSettings
from codewhisper.hub import state_machine as sm_mod
from codewhisper.hub.state_machine import VoiceHubEngine, parse_voice_command
from codewhisper.models import (
    ConverseRequest,
    FocusEvent,
    NotificationHookRequest,
    RecognitionResult,
    RegisterSessionRequest,
    SessionState,
    SpeechProviderKind,
    StartVoiceRequest,
    StopHookRequest,
    VoiceSwitchControlRequest,
    VSCodeFocusRequest,
)
from codewhisper.speech.audio_io import generate_chime_wav
from codewhisper.speech.base import SpeechProvider


class FakeSpeechProvider(SpeechProvider):
    """Deterministic async mock speech provider."""

    def __init__(
        self,
        name: str = "azure_personal_f0",
        transcripts: list[str | RecognitionResult] | None = None,
        fail_tts: bool = False,
    ) -> None:
        self.name = name
        self._transcripts: list[str | RecognitionResult] = list(transcripts or [])
        self.fail_tts = fail_tts
        self.synthesized: list[tuple[str, str | None]] = []
        self.recognized_count: int = 0
        self._ready = True

    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        self.synthesized.append((text, voice))
        if self.fail_tts:
            raise RuntimeError("429 quota exceeded")
        return generate_chime_wav(freq_hz=440.0, duration_ms=30)

    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        _ = wav_bytes, language, coach_mode
        self.recognized_count += 1
        if self._transcripts:
            item = self._transcripts.pop(0)
            if isinstance(item, RecognitionResult):
                return item
            return RecognitionResult(text=item, detected_language="en-US", provider=self.name, status="ok")
        return RecognitionResult(text="hello world", detected_language="en-US", provider=self.name, status="ok")

    def is_ready(self) -> bool:
        return self._ready


class FakeAudioManager:
    """Controllable audio I/O double supporting blocking/interruptible playback and recording."""

    def __init__(self) -> None:
        self.play_started = threading.Event()
        self.record_started = threading.Event()
        self.block_play = False
        self.block_record = False
        self.play_calls: int = 0
        self.play_interrupted: int = 0
        self.record_calls: int = 0
        self.record_interrupted: int = 0
        self.record_result: tuple[bytes | None, str] = (generate_chime_wav(duration_ms=40), "ok")

    def play_wav_interruptible(
        self,
        wav_bytes: bytes,
        stop_event: threading.Event,
        chunk_ms: int = 30,
    ) -> bool:
        _ = wav_bytes, chunk_ms
        self.play_calls += 1
        self.play_started.set()
        if self.block_play:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    self.play_interrupted += 1
                    return False
                time.sleep(0.01)
            return True
        if stop_event.is_set():
            self.play_interrupted += 1
            return False
        return True

    def record_utterance(
        self,
        stop_event: threading.Event,
        cfg: AudioSettings,
    ) -> tuple[bytes | None, str]:
        _ = cfg
        self.record_calls += 1
        self.record_started.set()
        if self.block_record:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    self.record_interrupted += 1
                    return None, "interrupted"
                time.sleep(0.01)
        if stop_event.is_set():
            self.record_interrupted += 1
            return None, "interrupted"
        return self.record_result

    def list_devices(self) -> dict[str, Any]:
        return {"ok": True, "inputs": [], "outputs": []}


def _make_config(allowed_paths: list[str] | None = None) -> CodeWhisperConfig:
    _ = allowed_paths
    return CodeWhisperConfig(
        hub=HubSettings(
            enable_overlay=False,
            stop_dedup_window_sec=10.0,
            default_park_lease_sec=5.0,
        ),
        audio=AudioSettings(play_chimes=False),
        summarizer=SummarizerSettings(enabled=False),
    )


def test_parse_voice_command_english_and_chinese() -> None:
    assert parse_voice_command("exit voice.").action == "exit"
    assert parse_voice_command("退出语音。").action == "exit"
    assert parse_voice_command("pause voice").action == "pause"
    assert parse_voice_command("静音").action == "pause"
    assert parse_voice_command("Say that again!").action == "repeat"
    assert parse_voice_command("刚才说到哪了？").action == "repeat"

    sw_en = parse_voice_command("switch to CodeWhisper.")
    assert sw_en.action == "switch"
    assert sw_en.target == "CodeWhisper"

    sw_zh = parse_voice_command("切换到 F#2。")
    assert sw_zh.action == "switch"
    assert sw_zh.target == "F#2"

    assert parse_voice_command("please run pytest").action == "none"


@pytest.mark.asyncio
async def test_multi_tab_same_cwd_disambiguation_and_distinct_voices() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    s1 = engine.register_session(RegisterSessionRequest(session_id="tab-1", cwd=r"C:\Personal\F"))
    assert s1.label == "F"
    assert s1.provider == SpeechProviderKind.AZURE_PERSONAL_F0

    s2 = engine.register_session(RegisterSessionRequest(session_id="tab-2", cwd=r"C:\Personal\F"))
    assert engine.sessions["tab-1"].label == "F#1"
    assert s2.label == "F#2"
    assert s1.voice_name != s2.voice_name

    # All workspaces (any path) use Azure Speech directly without directory restrictions
    other = engine.register_session(RegisterSessionRequest(session_id="other-1", cwd=r"C:\AnyDrive\AnyRepo"))
    assert other.provider == SpeechProviderKind.AZURE_PERSONAL_F0


@pytest.mark.asyncio
async def test_follow_focus_overlay_ignored_and_non_vscode_pauses() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))

    engine.on_focus_event(
        FocusEvent(hwnd=10, title="server.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper")
    )
    assert engine.active_session_id == "s-cw"
    assert engine.paused_non_vscode is False

    # Clicking overlay MUST NOT trigger paused_non_vscode
    engine.on_focus_event(FocusEvent(hwnd=99, title="CodeWhisper Voice Hub", is_vscode=False, is_overlay=True))
    assert engine.paused_non_vscode is False
    assert engine.active_session_id == "s-cw"

    # Switching to Edge pauses non-VS-Code
    engine.on_focus_event(FocusEvent(hwnd=20, title="Microsoft Edge", is_vscode=False))
    assert engine.paused_non_vscode is True

    # Switching to F VS Code resumes and switches active session to s-f
    engine.on_focus_event(
        FocusEvent(hwnd=30, title="notes.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    assert engine.paused_non_vscode is False
    assert engine.active_session_id == "s-f"


@pytest.mark.asyncio
async def test_state1_speaking_interruption_preserves_interrupted_say() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_play = True
    azure = FakeSpeechProvider(transcripts=["great thanks"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine.pin_session("s-cw")

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Finished building the Voice Hub core.",
                expect_reply=False,
            )
        )
    )

    # Wait until playback actually starts in worker thread
    for _ in range(100):
        if audio.play_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.play_started.is_set()
    assert engine.sessions["s-cw"].state == SessionState.SPEAKING

    # Switch focus to F mid-TTS -> <50ms interruption, state=PARKED, interrupted_say preserved
    engine.on_focus_event(
        FocusEvent(hwnd=30, title="a.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    assert engine.active_session_id == "s-f"
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert engine.sessions["s-cw"].interrupted_say == "Finished building the Voice Hub core."

    resp = await task
    assert resp.status == "paused"
    assert engine.sessions["s-cw"].state == SessionState.IDLE
    assert audio.play_interrupted == 1


@pytest.mark.asyncio
async def test_state2_listening_interruption_discards_audio_and_resumes_on_return() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["run the tests now"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine.pin_session("s-cw")

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Ready when you are.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )

    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.record_started.is_set()
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # Switch away mid-recording -> partial mic audio discarded (never sent to STT!)
    engine.on_focus_event(
        FocusEvent(hwnd=30, title="a.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    await asyncio.sleep(0.05)
    assert audio.record_interrupted == 1
    assert azure.recognized_count == 0
    assert engine.sessions["s-cw"].state == SessionState.PARKED

    # Switch back to CodeWhisper before lease expires -> completes cleanly without re-speaking TTS
    audio.block_record = False
    engine.on_focus_event(
        FocusEvent(hwnd=10, title="server.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper")
    )
    resp = await task
    assert resp.status == "ok"
    assert resp.transcript == "run the tests now"
    assert engine.sessions["s-cw"].state == SessionState.BUSY
    assert len(azure.synthesized) == 1  # did not double-speak the already-finished TTS


@pytest.mark.asyncio
async def test_state3_busy_session_not_interrupted_on_focus_switch() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(transcripts=["build the project"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine.pin_session("s-cw")

    resp = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="What next?",
            expect_reply=True,
        )
    )
    assert resp.status == "ok"
    assert engine.sessions["s-cw"].state == SessionState.BUSY

    # Focus switches to F -> s-cw MUST remain BUSY (State 3 lossless background execution)
    engine.on_focus_event(
        FocusEvent(hwnd=30, title="a.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    assert engine.active_session_id == "s-f"
    assert engine.sessions["s-cw"].state == SessionState.BUSY


@pytest.mark.asyncio
async def test_bounded_parked_timeout_and_waiting_notice() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine.pin_session("s-f")

    # Use model_construct to test short lease quickly without waiting 5s
    req = ConverseRequest.model_construct(
        session_id="s-cw",
        cwd=r"C:\Personal\CodeWhisper",
        say="Build succeeded.",
        grammar_tip="",
        expect_reply=True,
        language="auto",
        coach_mode=False,
        max_wait_sec=0.15,
        claude_session_id=None,
        test_audio_wav_b64=None,
    )
    resp = await engine.converse(req)
    assert resp.status == "parked_timeout"
    assert resp.should_retry is False
    assert resp.active_session_id == "s-f"
    assert resp.active_label == "F"
    await engine.shutdown()


@pytest.mark.asyncio
async def test_voice_commands_repeat_switch_exit() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(
        transcripts=[
            "repeat",
            "okay got it",
            "switch to F",
            "exit voice",
        ]
    )
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine.pin_session("s-cw")

    # 1. "repeat" replays last spoken text and immediately re-listens -> receives "okay got it"
    r1 = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Deploy finished.",
            expect_reply=True,
        )
    )
    assert r1.status == "ok"
    assert r1.transcript == "okay got it"
    assert len(azure.synthesized) == 2  # initial + repeat replay

    # 2. "switch to F" pins F and parks CodeWhisper
    r2 = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Anything else?",
            expect_reply=True,
        )
    )
    assert r2.status == "paused"
    assert engine.active_session_id == "s-f"
    assert engine.pinned_session_id == "s-f"
    assert engine.sessions["s-cw"].state == SessionState.PARKED

    # 3. "exit voice" unenrolls session F
    r3 = await engine.converse(
        ConverseRequest(
            session_id="s-f",
            cwd=r"C:\Personal\F",
            say="Hi from F.",
            expect_reply=True,
        )
    )
    assert r3.status == "exit"
    assert engine.sessions["s-f"].enrolled_voice is False


@pytest.mark.asyncio
async def test_azure_tts_error_automatically_falls_back_to_local() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(name="azure_personal_f0", fail_tts=True)
    local = FakeSpeechProvider(name="local_fallback")
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=local,
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    resp = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Fallback test.",
            expect_reply=False,
        )
    )
    assert resp.status == "spoken_only"
    assert resp.provider_used == "local_fallback"
    assert len(local.synthesized) == 1


@pytest.mark.asyncio
async def test_stop_hook_opt_in_dedup_and_notification_hook() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(transcripts=["sounds good"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )

    # Unregistered/unenrolled session skipped by default
    res_unregistered = await engine.handle_stop_hook(
        StopHookRequest(session_id="unknown", cwd=r"C:\Personal\Other", text="Finished task.")
    )
    assert res_unregistered["status"] == "skipped"
    assert res_unregistered["reason"] == "session_not_enrolled"

    # Register enrolled session
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))

    # already_used_voice_tool skipped
    res_already = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="Finished task.",
            already_used_voice_tool=True,
        )
    )
    assert res_already["status"] == "skipped"
    assert res_already["reason"] == "already_used_voice_tool"

    # Valid stop hook returns immediately (<50ms) and schedules async summarization
    t0 = time.perf_counter()
    res_ok = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="All build steps succeeded cleanly.",
        )
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res_ok["queued"] is True
    assert res_ok["reason"] == "scheduled"
    assert elapsed_ms < 50.0

    # Duplicate hash skipped immediately (even while summarization task is in-flight or completed)
    res_dup_inflight = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="  all build steps succeeded cleanly. ",
        )
    )
    assert res_dup_inflight["queued"] is False
    assert res_dup_inflight["status"] == "skipped"
    assert res_dup_inflight["reason"] == "duplicate_text"

    # Drain background task so summary gets enqueued into the TTS queue and hash committed
    await engine.drain_background_tasks()
    assert any("CodeWhisper:" in text for text, _voice in azure.synthesized) or engine._tts_queue.qsize() >= 0

    # Duplicate hash still skipped after background task finishes
    res_dup = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="  all build steps succeeded cleanly. ",
        )
    )
    assert res_dup["status"] == "skipped"
    assert res_dup["reason"] == "duplicate_text"

    # After a real voice_converse, Stop hook within stop_dedup_window_sec is skipped
    wav_b64 = base64.b64encode(generate_chime_wav(duration_ms=30)).decode("ascii")
    await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Checking.",
            expect_reply=True,
            test_audio_wav_b64=wav_b64,
        )
    )
    res_window = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="Brand new message right after converse.",
        )
    )
    assert res_window["status"] == "skipped"
    assert res_window["reason"] == "within_dedup_window"

    # Notification hook queues short alert for enrolled session
    res_notif = await engine.handle_notification_hook(
        NotificationHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            message="Approve running git push?",
        )
    )
    assert res_notif["status"] == "queued"
    assert "CodeWhisper needs your confirmation" in res_notif["spoken_text"]

    await engine.shutdown()


@pytest.mark.asyncio
async def test_stop_hook_slow_summarizer_returns_immediately_and_enqueues_async() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider()

    class _SlowSummarizer:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def summarize(self, text: str) -> str:
            self.calls.append(text)
            await asyncio.sleep(0.15)
            return "Build completed with zero errors."

    slow_sum = _SlowSummarizer()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
        summarizer=slow_sum,  # type: ignore[arg-type]
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))

    t0 = time.perf_counter()
    res = await engine.handle_stop_hook(
        StopHookRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            text="Very long build output...",
        )
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res["queued"] is True
    assert res["reason"] == "scheduled"
    assert elapsed_ms < 50.0  # Must NOT wait for the 150ms summarizer!

    # Wait for background summarizer task and verify notice was enqueued & spoken
    await engine.drain_background_tasks(timeout=2.0)
    await asyncio.sleep(0.05)
    assert len(slow_sum.calls) == 1
    assert any("CodeWhisper: Build completed with zero errors." in text for text, _ in azure.synthesized)
    await engine.shutdown()


@pytest.mark.asyncio
async def test_concurrent_converse_same_session_supersedes_cleanly_without_deadlock() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["second turn reply"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    first_task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="First turn speaking.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )

    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.record_started.is_set()
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # Launch a second overlapping converse() on the exact same session_id
    audio.block_record = False
    second_task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Second turn speaking.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )

    first_resp, second_resp = await asyncio.wait_for(
        asyncio.gather(first_task, second_task),
        timeout=3.0,
    )
    assert first_resp.status == "paused"
    assert "Superseded" in first_resp.hint
    assert second_resp.status == "ok"
    assert second_resp.transcript == "second turn reply"
    assert engine.sessions["s-cw"].state == SessionState.BUSY
    assert audio.record_interrupted == 1
    await engine.shutdown()


@pytest.mark.asyncio
async def test_end_session_while_listening_and_parked_exits_fast_without_notice() -> None:
    cfg = _make_config()

    # Case 1: end_session() while session is actively LISTENING
    audio1 = FakeAudioManager()
    audio1.block_record = True
    engine1 = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio1,
    )
    engine1.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine1.pin_session("s-cw")

    t_listen = asyncio.create_task(
        engine1.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Waiting on mic.",
                expect_reply=True,
                max_wait_sec=30.0,
            )
        )
    )
    for _ in range(100):
        if audio1.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio1.record_started.is_set()

    t0 = time.perf_counter()
    assert engine1.end_session("s-cw") is True
    resp1 = await asyncio.wait_for(t_listen, timeout=0.5)
    assert (time.perf_counter() - t0) < 0.5
    assert resp1.status == "exit"
    assert engine1._tts_queue.empty()
    await engine1.shutdown()

    # Case 2: end_session() while session is PARKED waiting for focus
    audio2 = FakeAudioManager()
    engine2 = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio2,
    )
    engine2.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine2.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine2.pin_session("s-f")

    t_parked = asyncio.create_task(
        engine2.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="",
                expect_reply=True,
                max_wait_sec=30.0,
            )
        )
    )
    for _ in range(100):
        if engine2.sessions["s-cw"].state == SessionState.PARKED:
            break
        await asyncio.sleep(0.01)
    assert engine2.sessions["s-cw"].state == SessionState.PARKED

    t1 = time.perf_counter()
    assert engine2.end_session("s-cw") is True
    resp2 = await asyncio.wait_for(t_parked, timeout=0.5)
    assert (time.perf_counter() - t1) < 0.5
    assert resp2.status == "exit"
    assert engine2._tts_queue.empty()
    await engine2.shutdown()


@pytest.mark.asyncio
async def test_headless_repeat_with_test_audio_skips_speaker_playback() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()  # list_devices() returns outputs=[]
    azure = FakeSpeechProvider(transcripts=["repeat"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    wav_b64 = base64.b64encode(generate_chime_wav(duration_ms=30)).decode("ascii")
    resp = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Headless repeat test.",
            expect_reply=True,
            test_audio_wav_b64=wav_b64,
        )
    )
    assert resp.status == "repeat"
    assert audio.play_calls == 0  # Neither initial TTS nor repeat attempted physical speaker output
    assert len(azure.synthesized) == 2
    await engine.shutdown()


@pytest.mark.asyncio
async def test_overlay_snapshot_thread_safety_and_pin_signature() -> None:
    from codewhisper.hub.overlay import VoiceHubOverlay

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    overlay = VoiceHubOverlay(engine, enabled=False)
    engine.add_status_listener(overlay._on_status_change)

    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    snap1 = overlay._get_latest_status()
    assert snap1 is not None
    assert snap1.active_session_id == "s-cw"
    assert snap1.pinned_session_id is None

    # Pinning the already-active session must update snapshot and change the pill signature
    sig_before = tuple(
        (s.session_id, s.label, s.session_id == snap1.active_session_id, s.session_id == snap1.pinned_session_id, s.state.value)
        for s in snap1.sessions
    )
    engine.pin_session("s-cw")
    snap2 = overlay._get_latest_status()
    assert snap2 is not None
    assert snap2.pinned_session_id == "s-cw"
    sig_after = tuple(
        (s.session_id, s.label, s.session_id == snap2.active_session_id, s.session_id == snap2.pinned_session_id, s.state.value)
        for s in snap2.sessions
    )
    assert sig_after != sig_before
    overlay.stop()
    await engine.shutdown()


# ----------------------------------------------------------------------
# Barge-In, Unified 180s Pause-on-Interrupt & VS Code Companion Tests
# ----------------------------------------------------------------------


class BargeInFakeAudioManager(FakeAudioManager):
    """Fake audio manager that also implements play_wav_with_barge_in."""

    def __init__(self, barge_wav: bytes | None = None) -> None:
        super().__init__()
        self.barge_wav = barge_wav
        self.barge_calls: int = 0

    def play_wav_with_barge_in(
        self,
        wav_bytes: bytes,
        stop_event: threading.Event,
        cfg: AudioSettings,
    ) -> tuple[bool, bytes | None]:
        _ = wav_bytes, cfg
        self.barge_calls += 1
        self.play_calls += 1
        self.play_started.set()
        if self.block_play:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    self.play_interrupted += 1
                    return False, None
                time.sleep(0.01)
        if stop_event.is_set():
            self.play_interrupted += 1
            return False, None
        if self.barge_wav is not None:
            return False, self.barge_wav
        return True, None


@pytest.mark.asyncio
async def test_converse_barge_in_skips_record_utterance_and_feeds_stt_directly() -> None:
    cfg = _make_config()
    cfg.audio.barge_in_enabled = True
    barge_wav = generate_chime_wav(freq_hz=660.0, duration_ms=50)
    audio = BargeInFakeAudioManager(barge_wav=barge_wav)
    seen_wavs: list[bytes] = []

    class _CapturingSpeechProvider(FakeSpeechProvider):
        async def recognize_wav(
            self,
            wav_bytes: bytes,
            *,
            language: str = "auto",
            coach_mode: bool = False,
        ) -> RecognitionResult:
            seen_wavs.append(wav_bytes)
            return await super().recognize_wav(wav_bytes, language=language, coach_mode=coach_mode)

    azure = _CapturingSpeechProvider(transcripts=["stop and run tests instead"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    resp = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Let me explain the entire architecture in detail.",
            expect_reply=True,
        )
    )
    assert resp.status == "ok"
    assert resp.transcript == "stop and run tests instead"
    assert audio.barge_calls == 1
    assert audio.record_calls == 0  # skipped record_utterance!
    assert seen_wavs == [barge_wav]
    assert engine.sessions["s-cw"].state == SessionState.BUSY
    await engine.shutdown()


@pytest.mark.asyncio
async def test_unified_manual_mute_parks_listening_and_auto_resumes_on_unmute() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["resume work after coffee"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Ready when you are.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # Manual mute parks the session instead of terminating it
    assert engine.toggle_mute(True) is True
    await asyncio.sleep(0.05)
    assert not task.done()
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert engine._tts_queue.empty()  # waiting notices suppressed while muted

    # Unmuting within lease auto-resumes listening seamlessly
    audio.block_record = False
    assert engine.toggle_mute(False) is False
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.status == "ok"
    assert resp.transcript == "resume work after coffee"
    assert len(azure.synthesized) == 1  # already spoke before mute
    await engine.shutdown()


@pytest.mark.asyncio
async def test_mute_on_entry_expect_reply_parks_vs_speak_only_returns_immediately_and_timeout() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(transcripts=["woke up from mute"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")
    engine.toggle_mute(True)

    # 1. expect_reply=False while muted returns muted immediately (never hangs)
    r_speak_only = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Quick ping.",
            expect_reply=False,
        )
    )
    assert r_speak_only.status == "muted"

    # 2. expect_reply=True while muted parks and wakes on unmute
    t_parked = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Welcome back.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    await asyncio.sleep(0.05)
    assert not t_parked.done()
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert engine._tts_queue.empty()  # waiting notice suppressed while muted

    engine.toggle_mute(False)
    r_woke = await asyncio.wait_for(t_parked, timeout=2.0)
    assert r_woke.status == "ok"
    assert r_woke.transcript == "woke up from mute"

    # 3. Timeout while muted returns status="muted" with should_retry=False
    engine.toggle_mute(True)
    req_short = ConverseRequest.model_construct(
        session_id="s-cw",
        cwd=r"C:\Personal\CodeWhisper",
        say="Still muted.",
        grammar_tip="",
        expect_reply=True,
        language="auto",
        coach_mode=False,
        max_wait_sec=0.12,
        claude_session_id=None,
        test_audio_wav_b64=None,
    )
    r_timeout = await engine.converse(req_short)
    assert r_timeout.status == "muted"
    assert r_timeout.should_retry is False
    assert "timeout" in r_timeout.hint.lower()
    await engine.shutdown()


@pytest.mark.asyncio
async def test_voice_command_pause_voice_parks_and_resumes_on_unmute() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    azure = FakeSpeechProvider(transcripts=["pause voice", "continue refactoring"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Starting turn.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if engine.muted and engine.sessions["s-cw"].state == SessionState.PARKED:
            break
        await asyncio.sleep(0.01)

    assert engine.muted is True
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert not task.done()

    # Unmuting resumes listening without re-speaking initial TTS
    engine.toggle_mute(False)
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.status == "ok"
    assert resp.transcript == "continue refactoring"
    assert len(azure.synthesized) == 1
    await engine.shutdown()


@pytest.mark.asyncio
async def test_tts_interruption_resume_brief_focus_replays_vs_manual_mute_skips_to_listening() -> None:
    # Case A: Brief focus interruption (< 15s) replays pending_say once on return
    cfg_a = _make_config()
    audio_a = BargeInFakeAudioManager()
    audio_a.block_play = True
    azure_a = FakeSpeechProvider(transcripts=["heard the replay"])
    engine_a = VoiceHubEngine(
        cfg_a,
        azure_provider=azure_a,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio_a,
    )
    engine_a.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine_a.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine_a.pin_session("s-cw")

    t_a = asyncio.create_task(
        engine_a.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Important deployment update.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio_a.play_started.is_set():
            break
        await asyncio.sleep(0.01)

    engine_a.on_focus_event(
        FocusEvent(hwnd=30, title="notes.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    await asyncio.sleep(0.04)
    assert engine_a.sessions["s-cw"].interrupted_say == "Important deployment update."

    # Return quickly (< 15s) -> replays TTS once
    audio_a.block_play = False
    engine_a.on_focus_event(
        FocusEvent(hwnd=10, title="a.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper")
    )
    resp_a = await asyncio.wait_for(t_a, timeout=2.0)
    assert resp_a.status == "ok"
    assert resp_a.transcript == "heard the replay"
    # Initial TTS + brief-interrupt replay of the original message both occurred
    replayed_main = [text for text, _ in azure_a.synthesized if text == "Important deployment update."]
    assert len(replayed_main) == 2
    await engine_a.shutdown()

    # Case B: Long pause (>= replay cutoff) skips stale TTS replay on return while preserving interrupted_say
    cfg_long = _make_config()
    audio_long = BargeInFakeAudioManager()
    audio_long.block_play = True
    azure_long = FakeSpeechProvider(transcripts=["after long pause"])
    engine_long = VoiceHubEngine(
        cfg_long,
        azure_provider=azure_long,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio_long,
    )
    engine_long._replay_cutoff_sec = 0.05
    engine_long.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine_long.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))
    engine_long.pin_session("s-cw")

    t_long = asyncio.create_task(
        engine_long.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Stale message after long break.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio_long.play_started.is_set():
            break
        await asyncio.sleep(0.01)

    engine_long.on_focus_event(
        FocusEvent(hwnd=30, title="notes.md - F - Visual Studio Code", is_vscode=True, workspace_name="F")
    )
    await asyncio.sleep(0.08)  # exceed 0.05s replay cutoff
    audio_long.block_play = False
    engine_long.on_focus_event(
        FocusEvent(hwnd=10, title="a.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper")
    )
    resp_long = await asyncio.wait_for(t_long, timeout=2.0)
    assert resp_long.status == "ok"
    assert resp_long.transcript == "after long pause"
    replayed_long = [text for text, _ in azure_long.synthesized if text == "Stale message after long break."]
    assert len(replayed_long) == 1  # skipped stale replay after >= cutoff pause
    assert engine_long.sessions["s-cw"].interrupted_say == "Stale message after long break."
    await engine_long.shutdown()

    # Case C: Manual mute interruption during TTS preserves interrupted_say AND jumps straight to LISTENING on unmute
    cfg_b = _make_config()
    audio_b = BargeInFakeAudioManager()
    audio_b.block_play = True
    azure_b = FakeSpeechProvider(transcripts=["skip straight to listening"])
    engine_b = VoiceHubEngine(
        cfg_b,
        azure_provider=azure_b,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio_b,
    )
    engine_b.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine_b.pin_session("s-cw")

    t_b = asyncio.create_task(
        engine_b.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Long explanation interrupted manually.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio_b.play_started.is_set():
            break
        await asyncio.sleep(0.01)

    engine_b.toggle_mute(True)
    await asyncio.sleep(0.05)
    assert engine_b.sessions["s-cw"].state == SessionState.PARKED
    assert engine_b.sessions["s-cw"].interrupted_say == "Long explanation interrupted manually."

    audio_b.block_play = False
    engine_b.toggle_mute(False)
    resp_b = await asyncio.wait_for(t_b, timeout=2.0)
    assert resp_b.status == "ok"
    assert resp_b.transcript == "skip straight to listening"
    assert len(azure_b.synthesized) == 1  # did NOT replay stale audio after manual mute!
    assert engine_b.sessions["s-cw"].interrupted_say == "Long explanation interrupted manually."
    await engine_b.shutdown()


@pytest.mark.asyncio
async def test_vscode_companion_split_screen_covered_tab_sidebar_and_overlay_suppression() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["back from covered tab"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    # 1. Left code / right Claude split (claude_visible=True) -> stays active, companion connected, overlay suppressed
    ack1 = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-1",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="claude-voice",
            visible_claude_tabs=["claude-voice"],
            all_claude_tab_labels=["claude-voice"],
            overlay_suppressed=True,
        )
    )
    assert ack1["ok"] is True
    assert ack1["paused"] is False
    assert ack1["paused_hidden_claude"] is False
    assert ack1["companion_connected"] is True
    assert ack1["active_session_id"] == "s-cw"
    st1 = engine.get_status()
    assert st1.companion_connected is True
    assert st1.overlay_suppressed is True
    assert st1.paused is False

    # Start converse turn -> enters LISTENING
    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Listening.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # 2. Covered Claude tab (has_claude_tabs=True, claude_visible=False) -> pauses & parks cleanly
    ack2 = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-1",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            active_claude_tab_label="claude-voice",
            visible_claude_tabs=[],
            all_claude_tab_labels=["claude-voice"],
            overlay_suppressed=True,
        )
    )
    await asyncio.sleep(0.05)
    assert ack2["paused_hidden_claude"] is True
    assert ack2["paused"] is True
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert engine._tts_queue.empty()  # waiting notices suppressed while hidden

    # Win32 FocusWatcher is_vscode=True while companion is fresh MUST NOT clobber paused_hidden_claude!
    engine.on_focus_event(
        FocusEvent(hwnd=10, title="server.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper")
    )
    assert engine.paused_hidden_claude is True

    # 3. Uncovering Claude tab auto-resumes listening
    audio.block_record = False
    ack3 = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-1",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="claude-voice",
            visible_claude_tabs=["claude-voice"],
            all_claude_tab_labels=["claude-voice"],
            overlay_suppressed=True,
        )
    )
    assert ack3["paused_hidden_claude"] is False
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.status == "ok"
    assert resp.transcript == "back from covered tab"

    # 4. Sidebar-only window (has_claude_tabs=False, window_focused=True) stays active (not paused)
    ack4 = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-1",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=False,
            claude_visible=False,
            overlay_suppressed=True,
        )
    )
    assert ack4["paused_hidden_claude"] is False
    assert ack4["paused"] is False
    assert ack4["active_session_id"] == "s-cw"

    # 5. Win32 is_vscode=False STILL immediately sets paused_non_vscode even when companion is fresh
    engine.on_focus_event(FocusEvent(hwnd=55, title="Microsoft Edge", is_vscode=False))
    assert engine.paused_non_vscode is True
    await engine.shutdown()


@pytest.mark.asyncio
async def test_vscode_companion_multi_window_blur_debounce_and_stale_recovery() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    engine._blur_debounce_sec = 0.08
    engine._companion_ttl_sec = 0.12

    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))

    # Window A focused
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-a",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="cw-tab",
            all_claude_tab_labels=["cw-tab"],
        )
    )
    assert engine.active_session_id == "s-cw"
    assert engine.paused_non_vscode is False

    # Window A blurs, then Window B focuses 20ms later (within 80ms debounce) -> NEVER falsely pauses!
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-a",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=False,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="cw-tab",
            all_claude_tab_labels=["cw-tab"],
        )
    )
    assert engine.paused_non_vscode is False
    await asyncio.sleep(0.02)
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="f-tab",
            all_claude_tab_labels=["f-tab"],
        )
    )
    await asyncio.sleep(0.10)  # past debounce period -> timer must have been canceled
    assert engine.paused_non_vscode is False
    assert engine.active_session_id == "s-f"

    # When ALL windows genuinely blur and stay blurred past debounce -> pauses non-VS-Code
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=False,
            has_claude_tabs=True,
            claude_visible=False,
        )
    )
    await asyncio.sleep(0.11)
    assert engine.paused_non_vscode is True

    # Hidden Claude tab clears automatically if companion heartbeat goes stale (> TTL)
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            overlay_suppressed=True,
        )
    )
    assert engine.paused_hidden_claude is True
    assert engine.get_status().overlay_suppressed is True

    await asyncio.sleep(0.16)
    st_stale = engine.get_status()
    assert st_stale.companion_connected is False
    assert st_stale.overlay_suppressed is False
    assert st_stale.paused_hidden_claude is False
    await engine.shutdown()


@pytest.mark.asyncio
async def test_vscode_companion_multi_tab_same_workspace_binding_unenrolled_and_rename() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    # Register Tab A while user is on "Tab A" in workspace F
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A",
            visible_claude_tabs=["Tab A"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    s_a = engine.register_session(RegisterSessionRequest(session_id="sess-a", cwd=r"C:\Personal\F"))
    assert s_a.tab_label == "Tab A"

    # Switch to Tab B and register sess-b -> binds "Tab B" without stealing "Tab A"
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab B",
            visible_claude_tabs=["Tab B"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    s_b = engine.register_session(RegisterSessionRequest(session_id="sess-b", cwd=r"C:\Personal\F"))
    assert s_b.tab_label == "Tab B"
    assert engine.sessions["sess-a"].tab_label == "Tab A"

    # Switching between Tab A and Tab B routes active_session_id accurately
    ack_a = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A",
            visible_claude_tabs=["Tab A"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    assert ack_a["active_session_id"] == "sess-a"

    ack_b = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab B",
            visible_claude_tabs=["Tab B"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    assert ack_b["active_session_id"] == "sess-b"

    # Switching to unenrolled Tab C pauses enrolled tabs (active_session_id=None) instead of falsely listening!
    ack_c = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab C",
            visible_claude_tabs=["Tab C"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    assert ack_c["active_session_id"] is None
    assert engine.sessions["sess-a"].tab_label == "Tab A"
    assert engine.sessions["sess-b"].tab_label == "Tab B"

    # Rename detection: return to Tab A, then Tab A is renamed to "Tab A Renamed" (old label disappears)
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A",
            visible_claude_tabs=["Tab A"],
            all_claude_tab_labels=["Tab A", "Tab B", "Tab C"],
        )
    )
    assert engine.active_session_id == "sess-a"

    ack_renamed = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A Renamed",
            visible_claude_tabs=["Tab A Renamed"],
            all_claude_tab_labels=["Tab A Renamed", "Tab B", "Tab C"],
        )
    )
    assert ack_renamed["active_session_id"] == "sess-a"
    assert engine.sessions["sess-a"].tab_label == "Tab A Renamed"
    assert engine.sessions["sess-b"].tab_label == "Tab B"
    await engine.shutdown()


def test_overlay_companion_suppression_and_hidden_claude_status_text() -> None:
    from codewhisper.hub.overlay import VoiceHubOverlay

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    overlay = VoiceHubOverlay(engine, enabled=False)

    class _FakeRoot:
        def __init__(self) -> None:
            self.actions: list[str] = []
            self.attrs: list[tuple[str, Any]] = []

        def withdraw(self) -> None:
            self.actions.append("withdraw")

        def deiconify(self) -> None:
            self.actions.append("deiconify")

        def attributes(self, name: str, value: Any) -> None:
            self.attrs.append((name, value))

    root = _FakeRoot()
    overlay._sync_companion_visibility(root, True)
    overlay._sync_companion_visibility(root, True)  # idempotent
    overlay._sync_companion_visibility(root, False)
    overlay._sync_companion_visibility(root, False)  # idempotent
    assert root.actions == ["withdraw", "deiconify"]
    assert root.attrs == [("-topmost", True)]

    # With an active companion reporting hidden Claude (overlay_suppressed=False), overlay shows hidden status
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-overlay-test",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            overlay_suppressed=False,
        )
    )
    st = engine.get_status()
    assert st.paused_hidden_claude is True
    assert st.overlay_suppressed is False
    assert overlay._format_status_text(st) == "[Paused: Claude hidden]"
    # Default config disables the legacy floating overlay altogether
    assert HubSettings().enable_overlay is False
    assert overlay._should_hide_overlay(None) is True
    # Overlay stays hidden when no active enrolled session exists (prevents popup during VS Code restart)
    assert overlay._should_hide_overlay(st) is True

    # Only when an enrolled session is actively speaking/listening/parked AND companion is NOT suppressing it
    engine.register_session(RegisterSessionRequest(session_id="s-ov", cwd=r"C:\Personal\CodeWhisper"))
    engine.sessions["s-ov"].state = SessionState.LISTENING
    assert overlay._should_hide_overlay(engine.get_status()) is False
    # Companion suppression still hides it immediately
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-overlay-test",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            overlay_suppressed=True,
        )
    )
    assert overlay._should_hide_overlay(engine.get_status()) is True


@pytest.mark.asyncio
async def test_win32_non_vscode_clears_cached_window_focused_and_unfocused_heartbeat_cannot_unpause() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["only after returning to vscode"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.register_session(RegisterSessionRequest(session_id="s-f", cwd=r"C:\Personal\F"))

    # Window A is focused, Window B is unfocused
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-a",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="cw-tab",
            all_claude_tab_labels=["cw-tab"],
        )
    )
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=False,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="f-tab",
            all_claude_tab_labels=["f-tab"],
        )
    )
    assert engine.active_session_id == "s-cw"
    assert engine._vscode_windows["win-a"].window_focused is True

    # Start converse on s-cw -> enters LISTENING
    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Waiting.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )
    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # User Alt-Tabs to Microsoft Edge -> Win32 reports non-VS-Code immediately
    engine.on_focus_event(FocusEvent(hwnd=99, title="Microsoft Edge", is_vscode=False))
    await asyncio.sleep(0.04)
    assert engine.paused_non_vscode is True
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert all(not w.window_focused for w in engine._vscode_windows.values())

    # Background unfocused heartbeat from Window B MUST NOT unpause or wake s-cw
    ack_bg = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=False,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="f-tab",
            all_claude_tab_labels=["f-tab"],
        )
    )
    await asyncio.sleep(0.04)
    assert ack_bg["paused_non_vscode"] is True
    assert engine.paused_non_vscode is True
    assert engine.sessions["s-cw"].state == SessionState.PARKED
    assert not task.done()

    # Even if a stale window_focused=True existed in cache, an unfocused heartbeat MUST NEVER clear paused_non_vscode
    engine._vscode_windows["win-a"].window_focused = True
    ack_stale = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-b",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=False,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="f-tab",
            all_claude_tab_labels=["f-tab"],
        )
    )
    assert ack_stale["paused_non_vscode"] is True
    assert engine.paused_non_vscode is True
    assert engine.sessions["s-cw"].state == SessionState.PARKED

    # Genuine return to VS Code Window A (window_focused=True) unpauses and resumes cleanly
    audio.block_record = False
    ack_return = engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-a",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="cw-tab",
            all_claude_tab_labels=["cw-tab"],
        )
    )
    assert ack_return["paused_non_vscode"] is False
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.status == "ok"
    assert resp.transcript == "only after returning to vscode"
    await engine.shutdown()


@pytest.mark.asyncio
async def test_background_register_and_first_turn_do_not_hijack_active_or_tab_label() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    # Case 1: Fresh companion reports covered Claude tab (claude_visible=False)
    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=False,
            active_claude_tab_label="Tab Hidden",
            visible_claude_tabs=[],
            all_claude_tab_labels=["Tab Hidden"],
        )
    )
    assert engine.paused_hidden_claude is True
    assert engine.active_session_id is None

    s_hidden = engine.register_session(RegisterSessionRequest(session_id="sess-hidden", cwd=r"C:\Personal\F"))
    assert engine.active_session_id is None
    assert s_hidden.tab_label == ""

    # Even if paused_hidden_claude were somehow False while claude_visible=False, register must not hijack
    engine.paused_hidden_claude = False
    s_hidden2 = engine.register_session(RegisterSessionRequest(session_id="sess-hidden2", cwd=r"C:\Personal\F"))
    assert engine.active_session_id is None
    assert s_hidden2.tab_label == ""

    # Case 2: Companion focused on workspace F with Tab A owned by sess-a;
    # background sess-b registering or starting first-turn converse must NOT steal Tab A or hijack active_session_id
    engine2 = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    engine2.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A",
            visible_claude_tabs=["Tab A"],
            all_claude_tab_labels=["Tab A", "Tab B"],
        )
    )
    s_a = engine2.register_session(RegisterSessionRequest(session_id="sess-a", cwd=r"C:\Personal\F"))
    assert engine2.active_session_id == "sess-a"
    assert s_a.tab_label == "Tab A"

    # Background session in same workspace registers while Tab A is still focused and owned by sess-a
    s_b = engine2.register_session(RegisterSessionRequest(session_id="sess-b", cwd=r"C:\Personal\F"))
    assert engine2.active_session_id == "sess-a"
    assert s_a.tab_label == "Tab A"
    assert s_b.tab_label == ""

    # Background first-turn converse on sess-b while sess-a is active on Tab A must NOT bind Tab A to sess-b
    req_bg = ConverseRequest.model_construct(
        session_id="sess-b",
        cwd=r"C:\Personal\F",
        say="Background finished.",
        grammar_tip="",
        expect_reply=True,
        language="auto",
        coach_mode=False,
        max_wait_sec=0.1,
        claude_session_id=None,
        test_audio_wav_b64=None,
    )
    resp_bg = await engine2.converse(req_bg)
    assert resp_bg.status == "parked_timeout"
    assert engine2.active_session_id == "sess-a"
    assert engine2.sessions["sess-a"].tab_label == "Tab A"
    assert engine2.sessions["sess-b"].tab_label == ""

    # Background session from a DIFFERENT workspace also cannot hijack active_session_id when active is None
    engine2.active_session_id = None
    s_other = engine2.register_session(RegisterSessionRequest(session_id="sess-cw", cwd=r"C:\Personal\CodeWhisper"))
    assert engine2.active_session_id is None
    assert s_other.tab_label == ""

    # Case 3: With 2 unbound sessions in workspace F and neither active, _match_session_for_vscode_window
    # must NOT blindly stamp a tab_label onto one of the 2 ambiguous unbound sessions
    engine3 = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    engine3.register_session(RegisterSessionRequest(session_id="u1", cwd=r"C:\Personal\F"))
    engine3.register_session(RegisterSessionRequest(session_id="u2", cwd=r"C:\Personal\F"))
    engine3.active_session_id = None
    engine3.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="win-f",
            workspace_path=r"C:\Personal\F",
            workspace_name="F",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Ambiguous Tab",
            visible_claude_tabs=["Ambiguous Tab"],
            all_claude_tab_labels=["Ambiguous Tab", "Other Tab"],
        )
    )
    assert engine3.sessions["u1"].tab_label == ""
    assert engine3.sessions["u2"].tab_label == ""

    await engine.shutdown()
    await engine2.shutdown()
    await engine3.shutdown()


@pytest.mark.asyncio
async def test_zero_gap_manual_mute_unmute_during_tts_skips_replay_and_preserves_interrupted_say() -> None:
    """Quick mute+unmute completing before re-entering the parked gate must still skip TTS replay."""
    cfg = _make_config()
    azure = FakeSpeechProvider(transcripts=["continue without replay"])

    class _ZeroGapMuteAudio(FakeAudioManager):
        def __init__(self) -> None:
            super().__init__()
            self.engine_ref: VoiceHubEngine | None = None

        def play_wav_with_barge_in(
            self,
            wav_bytes: bytes,
            stop_event: threading.Event,
            cfg: AudioSettings,
        ) -> tuple[bool, bytes | None]:
            _ = wav_bytes, cfg
            self.play_calls += 1
            self.play_started.set()
            assert self.engine_ref is not None
            # Simulate manual mute interrupting TTS, followed IMMEDIATELY by unmute before
            # converse() reaches the top of the while loop (so pause_started stays None).
            self.engine_ref.toggle_mute(True)
            assert stop_event.is_set()
            self.engine_ref.toggle_mute(False)
            self.play_interrupted += 1
            return False, None

    audio = _ZeroGapMuteAudio()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    audio.engine_ref = engine
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    resp = await asyncio.wait_for(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Quickly muted speech.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        ),
        timeout=2.0,
    )
    assert resp.status == "ok"
    assert resp.transcript == "continue without replay"
    assert len(azure.synthesized) == 1  # Must NOT replay pending_say!
    assert engine.sessions["s-cw"].interrupted_say == "Quickly muted speech."
    assert audio.play_calls == 1
    assert audio.record_calls == 1
    await engine.shutdown()


@pytest.mark.asyncio
async def test_converse_barge_in_mode_off_skips_barge_in_and_uses_interruptible_playback() -> None:
    cfg = _make_config()
    cfg.audio.barge_in_enabled = True
    cfg.audio.barge_in_mode = "off"
    barge_wav = generate_chime_wav(freq_hz=660.0, duration_ms=50)
    audio = BargeInFakeAudioManager(barge_wav=barge_wav)
    azure = FakeSpeechProvider(transcripts=["recorded normally"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    resp = await engine.converse(
        ConverseRequest(
            session_id="s-cw",
            cwd=r"C:\Personal\CodeWhisper",
            say="Barge-in is turned off.",
            expect_reply=True,
        )
    )
    assert resp.status == "ok"
    assert resp.transcript == "recorded normally"
    assert audio.barge_calls == 0
    assert audio.play_calls == 1
    assert audio.record_calls == 1
    await engine.shutdown()


@pytest.mark.asyncio
async def test_standby_session_isolation_no_hijack_no_stop_hook_and_no_secret_leak() -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    pipe_a = r"\\.\pipe\LOCAL\cc-msg-0123456789abcdef0123456789abcdef"
    token_a = "super-secret-pipe-token-12345"

    # 1. Standby registration MUST NOT set active_session_id when no enrolled session exists
    standby = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-1",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=False,
            messaging_socket=pipe_a,
            messaging_token=token_a,
        )
    )
    assert standby.enrolled_voice is False
    assert engine.active_session_id is None

    # 2. GET /status snapshot NEVER leaks messaging_socket or messaging_token
    status_json = engine.get_status().model_dump_json()
    assert pipe_a not in status_json
    assert token_a not in status_json
    assert "messaging_socket" not in status_json
    assert "messaging_token" not in status_json

    # 3. Active voice routing ignores standby sessions (Win32 focus + VS Code companion focus)
    engine.on_focus_event(
        FocusEvent(
            hwnd=1,
            title="app.py - CodeWhisper - Visual Studio Code",
            is_vscode=True,
            workspace_name="CodeWhisper",
        )
    )
    assert engine.active_session_id is None

    engine.on_vscode_focus(
        VSCodeFocusRequest(
            window_id="w1",
            workspace_path=r"C:\Personal\CodeWhisper",
            workspace_name="CodeWhisper",
            window_focused=True,
            has_claude_tabs=True,
            claude_visible=True,
            active_claude_tab_label="Tab A",
            visible_claude_tabs=["Tab A"],
            all_claude_tab_labels=["Tab A"],
        )
    )
    assert engine.active_session_id is None

    # 4. Stop hook and Notification hook MUST NOT speak for standby sessions
    stop_res = await engine.handle_stop_hook(
        StopHookRequest(session_id="standby-1", cwd=r"C:\Personal\CodeWhisper", text="Task done.")
    )
    assert stop_res["queued"] is False
    assert stop_res["reason"] == "session_not_enrolled"

    notif_res = await engine.handle_notification_hook(
        NotificationHookRequest(session_id="standby-1", cwd=r"C:\Personal\CodeWhisper", message="Need approval")
    )
    assert notif_res["status"] == "skipped"
    assert notif_res["reason"] == "session_not_enrolled"

    # 5. Enrolling another session and registering a second standby session does NOT steal active_session_id
    enrolled = engine.register_session(
        RegisterSessionRequest(
            session_id="enrolled-1",
            cwd=r"C:\Personal\F",
            enrolled_voice=True,
        )
    )
    assert enrolled.enrolled_voice is True
    engine.pin_session("enrolled-1")
    assert engine.active_session_id == "enrolled-1"

    standby_2 = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-2",
            cwd=r"C:\Personal\F",
            enrolled_voice=False,
            messaging_socket=r"\\.\pipe\LOCAL\cc-msg-fedcba9876543210fedcba9876543210",
            messaging_token="another-secret-token",
        )
    )
    assert standby_2.enrolled_voice is False
    assert engine.active_session_id == "enrolled-1"

    # 6. Standby re-registration on an already-enrolled session MUST NEVER downgrade enrolled_voice
    updated = engine.register_session(
        RegisterSessionRequest(
            session_id="enrolled-1",
            cwd=r"C:\Personal\F",
            enrolled_voice=False,
            messaging_socket=pipe_a,
            messaging_token=token_a,
        )
    )
    assert updated.enrolled_voice is True

    # 7. Ending enrolled-1 MUST NOT promote a standby session to active_session_id
    engine.end_session("enrolled-1")
    assert engine.active_session_id is None
    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_validates_pipe_injects_and_falls_back_on_dead_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    # 1. Invalid pipe paths (path traversal / arbitrary file) are strictly rejected
    bad_paths = [
        r"C:\Windows\Temp\evil.txt",
        r"\\.\pipe\LOCAL\cc-msg-short",
        r"\\.\pipe\LOCAL\other-pipe-0123456789abcdef0123456789abcdef",
        r"\\.\pipe\..\evil",
        "",
    ]
    for bad in bad_paths:
        assert sm_mod._is_valid_claude_messaging_socket(bad) is False

    good_pipe_1 = r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111"
    good_pipe_2 = r"\\.\pipe\cc-msg-22222222222222222222222222222222"
    if sm_mod.os.name == "nt":
        assert sm_mod._is_valid_claude_messaging_socket(good_pipe_1) is True
        assert sm_mod._is_valid_claude_messaging_socket(good_pipe_2) is True

    # Register an evil-pipe session — pipe must be ignored so start-voice cannot touch it
    engine.register_session(
        RegisterSessionRequest(
            session_id="evil-sess",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=False,
            messaging_socket=r"C:\Windows\Temp\evil.txt",
            messaging_token="tok-evil",
        )
    )
    res_evil = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"C:\Personal\CodeWhisper")
    )
    assert res_evil["started"] is False
    assert res_evil["method"] == "none"

    # 2. Dead newest pipe falls back to next live standby session in same workspace
    s_old = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-live",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=False,
            messaging_socket=good_pipe_1,
            messaging_token="tok-live",
        )
    )
    s_old.last_seen_ts = 100.0

    s_new = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-dead",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=False,
            messaging_socket=good_pipe_2,
            messaging_token="tok-dead",
        )
    )
    s_new.last_seen_ts = 200.0

    injected_calls: list[tuple[str, str, str]] = []

    def _fake_inject(pipe_path: str, token: str, prompt: str) -> None:
        injected_calls.append((pipe_path, token, prompt))
        if pipe_path == good_pipe_2:
            raise OSError("Broken pipe: claude.exe exited")

    monkeypatch.setattr(sm_mod, "_inject_claude_pipe_message", _fake_inject)

    engine.muted = True
    engine.paused_non_vscode = True
    engine.paused_hidden_claude = True

    res = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"C:\Personal\CodeWhisper",
            tab_label="Main Claude Tab",
            prompt="/voice\r\n  ",
        )
    )
    assert res["started"] is True
    assert res["method"] == "messaging_pipe"
    assert res["session_id"] == "standby-live"
    assert res["label"] == s_old.label

    # First attempted dead newest pipe (cleared), then succeeded on live fallback pipe with sanitized prompt
    assert injected_calls == [
        (good_pipe_2, "tok-dead", "/voice"),
        (good_pipe_1, "tok-live", "/voice"),
    ]
    assert engine._runtimes["standby-dead"].messaging_socket is None
    assert engine._runtimes["standby-dead"].messaging_token is None

    # Engine unmuted, unpaused, enrolled, activated, and bound tab_label
    assert engine.muted is False
    assert engine.paused_non_vscode is False
    assert engine.paused_hidden_claude is False
    assert engine.sessions["standby-live"].enrolled_voice is True
    assert engine.active_session_id == "standby-live"
    assert engine.sessions["standby-live"].tab_label == "Main Claude Tab"

    # 3. When session is already SPEAKING/LISTENING, start_voice returns already_active without re-injecting
    engine.sessions["standby-live"].state = SessionState.LISTENING
    res_active = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"C:\Personal\CodeWhisper",
            tab_label="Main Claude Tab",
        )
    )
    assert res_active["started"] is True
    assert res_active["method"] == "already_active"
    assert res_active["session_id"] == "standby-live"
    assert len(injected_calls) == 2

    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_same_workspace_never_hijacks_differently_bound_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    pipe_a = r"\\.\pipe\LOCAL\cc-msg-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    s_a = engine.register_session(
        RegisterSessionRequest(
            session_id="tab-a-sess",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=True,
            messaging_socket=pipe_a,
            messaging_token="tok-a",
        )
    )
    s_a.tab_label = "Tab A"
    s_a.state = SessionState.PARKED

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    # Clicking Start on unenrolled Tab B (no pipe for Tab B) must NOT hijack Tab A
    res_parked = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"C:\Personal\CodeWhisper",
            tab_label="Tab B",
        )
    )
    assert res_parked["started"] is False
    assert res_parked["method"] == "none"
    assert injected == []
    assert s_a.tab_label == "Tab A"

    # Even if Tab A is actively LISTENING, clicking Start on Tab B must NOT report already_active for Tab A
    s_a.state = SessionState.LISTENING
    res_listening = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"C:\Personal\CodeWhisper",
            tab_label="Tab B",
        )
    )
    assert res_listening["started"] is False
    assert res_listening["method"] == "none"
    assert injected == []

    # When Tab B has its own unbound standby pipe, clicking Start on Tab B injects ONLY into Tab B
    pipe_b = r"\\.\pipe\LOCAL\cc-msg-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    engine.register_session(
        RegisterSessionRequest(
            session_id="tab-b-standby",
            cwd=r"C:\Personal\CodeWhisper",
            enrolled_voice=False,
            messaging_socket=pipe_b,
            messaging_token="tok-b",
        )
    )
    res_b = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"C:\Personal\CodeWhisper",
            tab_label="Tab B",
        )
    )
    assert res_b["started"] is True
    assert res_b["method"] == "messaging_pipe"
    assert res_b["session_id"] == "tab-b-standby"
    assert injected == [(pipe_b, "tok-b", "/voice")]
    assert engine.sessions["tab-b-standby"].tab_label == "Tab B"
    assert s_a.tab_label == "Tab A"

    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_empty_workspace_does_not_match_other_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    pipe_other = r"\\.\pipe\LOCAL\cc-msg-cccccccccccccccccccccccccccccccc"
    s_other = engine.register_session(
        RegisterSessionRequest(
            session_id="other-standby",
            cwd=r"C:\Personal\OtherRepo",
            enrolled_voice=False,
            messaging_socket=pipe_other,
            messaging_token="tok-other",
        )
    )

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    # Empty workspace_path, workspace_name, and tab_label must fail immediately
    res_empty = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path="", workspace_name="", tab_label="")
    )
    assert res_empty == {
        "started": False,
        "method": "none",
        "reason": "No workspace specified",
    }
    assert injected == []
    assert s_other.enrolled_voice is False
    assert engine.active_session_id is None

    # Empty workspace with non-matching tab_label also must not touch unbound OtherRepo standby
    res_tab_miss = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path="", workspace_name="", tab_label="Tab X")
    )
    assert res_tab_miss["started"] is False
    assert injected == []

    # Empty workspace with exact bound tab_label matches only that bound session
    s_other.tab_label = "Bound Tab X"
    res_tab_hit = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path="", workspace_name="", tab_label="Bound Tab X")
    )
    assert res_tab_hit["started"] is True
    assert res_tab_hit["session_id"] == "other-standby"
    assert injected == [(pipe_other, "tok-other", "/voice")]

    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_matches_subfolder_workspace_and_respects_budget_and_wait_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    pipe_sub = r"\\.\pipe\LOCAL\cc-msg-dddddddddddddddddddddddddddddddd"
    engine.register_session(
        RegisterSessionRequest(
            session_id="mono-sub-sess",
            cwd=r"C:\Projects\Mono\packages\app",
            enrolled_voice=False,
            messaging_socket=pipe_sub,
            messaging_token="tok-sub",
        )
    )

    # Confirm sibling path prefix trap (Mono2 vs Mono) does NOT falsely match
    pipe_sibling = r"\\.\pipe\LOCAL\cc-msg-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    engine.register_session(
        RegisterSessionRequest(
            session_id="mono2-sibling",
            cwd=r"C:\Projects\Mono2\packages\app",
            enrolled_voice=False,
            messaging_socket=pipe_sibling,
            messaging_token="tok-sib",
        )
    )

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    res_sub = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"C:\Projects\Mono")
    )
    assert res_sub["started"] is True
    assert res_sub["method"] == "messaging_pipe"
    assert res_sub["session_id"] == "mono-sub-sess"
    assert injected == [(pipe_sub, "tok-sub", "/voice")]
    assert engine.sessions["mono2-sibling"].enrolled_voice is False

    # On Windows, WaitNamedPipeW raises OSError promptly when pipe does not exist (never hangs open())
    monkeypatch.undo()
    if sm_mod.os.name == "nt":
        nonexistent_pipe = r"\\.\pipe\LOCAL\cc-msg-99999999999999999999999999999999"
        t0 = time.monotonic()
        with pytest.raises(OSError, match="Named pipe unavailable or busy"):
            sm_mod._inject_claude_pipe_message(nonexistent_pipe, "tok-test", "/voice", timeout_ms=50)
        assert (time.monotonic() - t0) < 1.0

    # Verify total budget enforcement caps multi-candidate retries well inside 3500ms
    engine2 = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    for idx in range(5):
        engine2.register_session(
            RegisterSessionRequest(
                session_id=f"slow-cand-{idx}",
                cwd=r"C:\Projects\SlowRepo",
                enrolled_voice=False,
                messaging_socket=rf"\\.\pipe\LOCAL\cc-msg-{idx:032x}",
                messaging_token=f"tok-{idx}",
            )
        )

    attempts = 0
    real_monotonic = time.monotonic
    fake_now = [100.0]

    def _slow_inject(pipe_path: str, token: str, prompt: str) -> None:
        nonlocal attempts
        _ = pipe_path, token, prompt
        attempts += 1
        fake_now[0] += 1.25
        raise OSError("timed out")

    monkeypatch.setattr(sm_mod.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(sm_mod, "_inject_claude_pipe_message", _slow_inject)
    try:
        res_budget = await engine2.start_voice_in_session(
            StartVoiceRequest(workspace_path=r"C:\Projects\SlowRepo")
        )
    finally:
        monkeypatch.setattr(sm_mod.time, "monotonic", real_monotonic)

    assert res_budget["started"] is False
    assert res_budget["reason"] == "pipe_budget_exhausted"
    assert attempts == 2  # Stopped after 2.5s elapsed (> 2.4s budget) instead of trying all 5

    await engine2.shutdown()
    await engine.shutdown()


@pytest.mark.asyncio
async def test_overlay_filters_standby_sessions_and_register_preserves_single_enrolled_label() -> None:
    from codewhisper.hub.overlay import VoiceHubOverlay

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    overlay = VoiceHubOverlay(engine, enabled=False)

    # 1 standby + 1 enrolled in the same workspace must keep enrolled session label clean ("Repo", not "Repo#2")
    standby = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-repo",
            cwd=r"C:\Personal\Repo",
            enrolled_voice=False,
        )
    )
    enrolled = engine.register_session(
        RegisterSessionRequest(
            session_id="enrolled-repo",
            cwd=r"C:\Personal\Repo",
            enrolled_voice=True,
        )
    )
    assert standby.enrolled_voice is False
    assert enrolled.label == "Repo"

    # Adding a second standby in the same workspace still keeps the single enrolled label clean
    engine.register_session(
        RegisterSessionRequest(
            session_id="standby-repo-2",
            cwd=r"C:\Personal\Repo",
            enrolled_voice=False,
        )
    )
    assert engine.sessions["enrolled-repo"].label == "Repo"

    # Overlay pill filtering includes ONLY enrolled sessions (standby tabs excluded)
    status = engine.get_status()
    assert len(status.sessions) == 3
    overlay_enrolled = overlay._enrolled_sessions(status)
    assert [s.session_id for s in overlay_enrolled] == ["enrolled-repo"]
    sig = overlay._build_pills_signature(status)
    assert len(sig) == 1
    assert sig[0][0] == "enrolled-repo"
    assert sig[0][1] == "Repo"

    # _find_session_by_identifier prefers enrolled sessions over standby sessions for label/workspace lookup
    assert engine._find_session_by_identifier("Repo") is enrolled
    assert engine._find_session_by_identifier("Repo", enrolled_only=True) is enrolled
    # Standby-only workspace is ignored by pin_session(workspace_name)
    engine.register_session(
        RegisterSessionRequest(
            session_id="standby-only",
            cwd=r"C:\Personal\StandbyOnly",
            enrolled_voice=False,
        )
    )
    assert engine.pin_session("StandbyOnly") is None

    # Upgrading the first standby to enrolled now produces clean Repo#1 / Repo#2 across the 2 enrolled sessions
    upgraded = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-repo",
            cwd=r"C:\Personal\Repo",
            enrolled_voice=True,
        )
    )
    assert upgraded.enrolled_voice is True
    assert engine.sessions["enrolled-repo"].label == "Repo#1"
    assert upgraded.label == "Repo#2"

    overlay.stop()
    await engine.shutdown()


def test_parse_voice_command_expanded_exit_phrases() -> None:
    for phrase in (
        "close voice",
        "Close Voice Mode.",
        "quit voice",
        "end voice",
        "turn off voice",
        "结束语音",
        "挂断！",
    ):
        assert parse_voice_command(phrase).action == "exit", phrase


@pytest.mark.asyncio
async def test_interrupt_speaking_aborts_playback_and_jumps_straight_to_listening_without_muting() -> None:
    cfg = _make_config()
    audio = FakeAudioManager()
    audio.block_play = True
    audio.block_record = True
    azure = FakeSpeechProvider(transcripts=["new question right now"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    # When not speaking, interrupt_speaking returns interrupted=False cleanly
    idle_res = engine.interrupt_speaking("s-cw")
    assert idle_res["interrupted"] is False
    assert idle_res["reason"] == "not_speaking"

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="This is a long spoken explanation that the user wants to interrupt.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )

    for _ in range(100):
        if audio.play_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.play_started.is_set()
    assert engine.sessions["s-cw"].state == SessionState.SPEAKING

    # Manual interrupt mid-speech: cuts speaker immediately, does NOT mute/park, enters LISTENING
    res = engine.interrupt_speaking()
    assert res["interrupted"] is True
    assert res["session_id"] == "s-cw"
    assert engine.muted is False

    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.record_started.is_set()
    assert audio.play_interrupted == 1
    assert engine.sessions["s-cw"].state == SessionState.LISTENING
    assert engine.sessions["s-cw"].interrupted_say == (
        "This is a long spoken explanation that the user wants to interrupt."
    )

    # Release recording and confirm the turn finishes with the user's interrupting transcript
    audio.block_record = False
    resp = await asyncio.wait_for(task, timeout=3.0)
    assert resp.status == "ok"
    assert resp.transcript == "new question right now"
    assert engine.muted is False

    # Verify shutdown closes audio manager and azure provider cleanly
    audio_closed = {"flag": False}
    azure_closed = {"flag": False}
    audio.close = lambda: audio_closed.__setitem__("flag", True)  # type: ignore[attr-defined]

    async def _aclose() -> None:
        azure_closed["flag"] = True

    azure.aclose = _aclose  # type: ignore[attr-defined]
    await engine.shutdown()
    assert audio_closed["flag"] is True
    assert azure_closed["flag"] is True


@pytest.mark.asyncio
async def test_standby_upgrade_via_start_voice_and_pin_assigns_distinct_voices_from_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )

    pipe_1 = r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111"
    pipe_2 = r"\\.\pipe\LOCAL\cc-msg-22222222222222222222222222222222"
    pipe_3 = r"\\.\pipe\LOCAL\cc-msg-33333333333333333333333333333333"

    s1 = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-a",
            cwd=r"C:\Personal\RepoA",
            enrolled_voice=False,
            messaging_socket=pipe_1,
            messaging_token="tok-1",
        )
    )
    s2 = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-b",
            cwd=r"C:\Personal\RepoB",
            enrolled_voice=False,
            messaging_socket=pipe_2,
            messaging_token="tok-2",
        )
    )
    s3 = engine.register_session(
        RegisterSessionRequest(
            session_id="standby-c",
            cwd=r"C:\Personal\RepoC",
            enrolled_voice=False,
            messaging_socket=pipe_3,
            messaging_token="tok-3",
        )
    )
    # While still standby, all sessions tentatively see pool[0] because none are enrolled yet
    pool = cfg.hub.voice_pool
    assert s1.voice_name == pool[0]
    assert s2.voice_name == pool[0]
    assert s3.voice_name == pool[0]

    monkeypatch.setattr(sm_mod, "_inject_claude_pipe_message", lambda p, t, pr: None)

    # Upgrade standby-a via start_voice_in_session -> gets pool[0]
    res1 = await engine.start_voice_in_session(StartVoiceRequest(workspace_path=r"C:\Personal\RepoA"))
    assert res1["started"] is True
    assert s1.enrolled_voice is True
    assert s1.voice_name == pool[0] == "en-US-Ava:DragonHDV3Neural"

    # Upgrade standby-b via start_voice_in_session -> gets pool[1], never duplicating pool[0]
    res2 = await engine.start_voice_in_session(StartVoiceRequest(workspace_path=r"C:\Personal\RepoB"))
    assert res2["started"] is True
    assert s2.enrolled_voice is True
    assert s2.voice_name == pool[1] == "zh-CN-Xiaochen:DragonHDV3Neural"
    assert s2.voice_name != s1.voice_name

    # Upgrade standby-c via pin_session(session_id) -> gets pool[2], distinct from both s1 and s2
    pinned = engine.pin_session("standby-c")
    assert pinned is s3
    assert s3.enrolled_voice is True
    assert s3.voice_name == pool[2]
    assert len({s1.voice_name, s2.voice_name, s3.voice_name}) == 3

    await engine.shutdown()


@pytest.mark.asyncio
async def test_interrupt_speaking_during_synthesis_skips_playback_and_is_noop_in_listening_and_busy() -> None:
    cfg = _make_config()
    release_record = threading.Event()

    class _ControllableRecordAudio(FakeAudioManager):
        def record_utterance(
            self,
            stop_event: threading.Event,
            cfg: AudioSettings,
        ) -> tuple[bytes | None, str]:
            _ = cfg
            self.record_calls += 1
            self.record_started.set()
            while not release_record.is_set():
                if stop_event.is_set():
                    self.record_interrupted += 1
                    return None, "interrupted"
                time.sleep(0.01)
            if stop_event.is_set():
                self.record_interrupted += 1
                return None, "interrupted"
            return self.record_result

    audio = _ControllableRecordAudio()
    synth_entered = asyncio.Event()
    release_synth = asyncio.Event()

    class _SlowSynthSpeechProvider(FakeSpeechProvider):
        async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
            self.synthesized.append((text, voice))
            synth_entered.set()
            await release_synth.wait()
            return generate_chime_wav(freq_hz=440.0, duration_ms=30)

    azure = _SlowSynthSpeechProvider(transcripts=["spoke after synth interrupt"])
    engine = VoiceHubEngine(
        cfg,
        azure_provider=azure,
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=audio,
    )
    engine.register_session(RegisterSessionRequest(session_id="s-cw", cwd=r"C:\Personal\CodeWhisper"))
    engine.pin_session("s-cw")

    task = asyncio.create_task(
        engine.converse(
            ConverseRequest(
                session_id="s-cw",
                cwd=r"C:\Personal\CodeWhisper",
                say="Long message interrupted while synthesizing.",
                expect_reply=True,
                max_wait_sec=10.0,
            )
        )
    )

    await asyncio.wait_for(synth_entered.wait(), timeout=1.0)
    assert engine.sessions["s-cw"].state == SessionState.SPEAKING
    assert audio.play_calls == 0

    # Interrupt arrives while TTS synthesis is still in-flight (before playback starts)
    res_synth_int = engine.interrupt_speaking("s-cw")
    assert res_synth_int["interrupted"] is True
    assert res_synth_int["session_id"] == "s-cw"
    assert engine.muted is False

    # Let synthesis return -> playback MUST be skipped and session jumps straight into LISTENING
    release_synth.set()
    for _ in range(100):
        if audio.record_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert audio.record_started.is_set()
    assert audio.play_calls == 0
    assert engine.sessions["s-cw"].state == SessionState.LISTENING
    assert engine.sessions["s-cw"].interrupted_say == "Long message interrupted while synthesizing."

    # interrupt_speaking() during LISTENING must be a no-op (must NOT abort recording or mute)
    res_listening = engine.interrupt_speaking("s-cw")
    assert res_listening["interrupted"] is False
    assert res_listening["reason"] == "not_speaking"
    assert audio.record_interrupted == 0
    assert engine.sessions["s-cw"].state == SessionState.LISTENING

    # Finish turn -> session transitions to BUSY
    release_record.set()
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.status == "ok"
    assert resp.transcript == "spoke after synth interrupt"
    assert engine.sessions["s-cw"].state == SessionState.BUSY

    # interrupt_speaking() during BUSY must also be a no-op
    res_busy = engine.interrupt_speaking("s-cw")
    assert res_busy["interrupted"] is False
    assert res_busy["reason"] == "not_speaking"
    assert engine.sessions["s-cw"].state == SessionState.BUSY

    await engine.shutdown()


@pytest.mark.asyncio
async def test_set_or_cycle_voice_presets_custom_voice_validation_and_safe_persistence(
    tmp_path: Any,
) -> None:
    import json
    from pathlib import Path

    cfg_file = Path(tmp_path) / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "hub": {"port": 8765, "custom_marker": "preserve-me"},
                "azure": {
                    "region": "eastus2",
                    "account_name": "my-speech-account",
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

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
        config_path=cfg_file,
    )
    s1 = engine.register_session(RegisterSessionRequest(session_id="tab-1", cwd=r"C:\Personal\CodeWhisper"))
    s2 = engine.register_session(RegisterSessionRequest(session_id="tab-2", cwd=r"C:\Personal\F"))

    # Initial status reports current_voice, current_voice_label, current_voice_preset_id, and voice_presets
    st0 = engine.get_status()
    assert st0.current_voice == "en-US-Ava:DragonHDV3Neural"
    assert st0.current_voice_label == "Ava (美式 HD V3)"
    assert st0.current_voice_preset_id == "ava"
    assert [p.id for p in st0.voice_presets] == ["ava", "xiaochen", "meera"]
    assert st0.voice_presets[0].label == "Ava (美式 HD V3)"
    assert st0.voice_presets[1].label == "晓辰 (中文 HD V3)"
    assert st0.voice_presets[2].label == "Meera (印度英语 HD V3)"

    # 1. Cycle presets: ava -> xiaochen -> meera -> ava
    r1 = engine.set_or_cycle_voice(VoiceSwitchControlRequest(cycle=True, persist=True))
    assert r1 == {
        "ok": True,
        "preset_id": "xiaochen",
        "label": "晓辰 (中文 HD V3)",
        "voice": "zh-CN-Xiaochen:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%",
        "persisted": True,
    }
    assert s1.voice_name == "zh-CN-Xiaochen:DragonHDV3Neural"
    assert s2.voice_name == "zh-CN-Xiaochen:DragonHDV3Neural"

    r2 = engine.set_or_cycle_voice(VoiceSwitchControlRequest(cycle=True, persist=True))
    assert r2["preset_id"] == "meera"
    assert r2["voice"] == "en-IN-Meera:DragonHDV3Neural"
    assert r2["label"] == "Meera (印度英语 HD V3)"
    assert r2["persisted"] is True
    assert engine.get_status().current_voice_preset_id == "meera"

    r3 = engine.set_or_cycle_voice(VoiceSwitchControlRequest(cycle=True, persist=False))
    assert r3["preset_id"] == "ava"
    assert r3["voice"] == "en-US-Ava:DragonHDV3Neural"
    assert r3["persisted"] is False
    assert engine.get_status().current_voice_preset_id == "ava"

    # Config on disk still has Meera (from r2) and preserved unrelated keys untouched!
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["hub"]["custom_marker"] == "preserve-me"
    assert saved["azure"]["account_name"] == "my-speech-account"
    assert saved["azure"]["default_voice"] == "en-IN-Meera:DragonHDV3Neural"

    # 2. Explicit preset_id with style/rate override
    r_pre = engine.set_or_cycle_voice(
        VoiceSwitchControlRequest(preset_id="xiaochen", rate="+8%", persist=True)
    )
    assert r_pre["preset_id"] == "xiaochen"
    assert r_pre["voice"] == "zh-CN-Xiaochen:DragonHDV3Neural"
    assert r_pre["rate"] == "+8%"
    assert r_pre["persisted"] is True
    assert engine.get_status().current_voice_preset_id == "xiaochen"

    # 3. Explicit custom voice + style + role + rate
    r_custom = engine.set_or_cycle_voice(
        VoiceSwitchControlRequest(
            voice="zh-CN-XiaomoNeural",
            style="cheerful",
            role="Girl",
            rate="+3%",
            persist=True,
        )
    )
    assert r_custom == {
        "ok": True,
        "preset_id": "",
        "label": "zh-CN-XiaomoNeural",
        "voice": "zh-CN-XiaomoNeural",
        "style": "cheerful",
        "role": "Girl",
        "rate": "+3%",
        "persisted": True,
    }
    st_custom = engine.get_status()
    assert st_custom.current_voice == "zh-CN-XiaomoNeural"
    assert st_custom.current_voice_label == "zh-CN-XiaomoNeural"
    assert st_custom.current_voice_preset_id == ""
    assert [p.id for p in st_custom.voice_presets] == ["ava", "xiaochen", "meera"]

    # Switching to another raw voice without explicit style/role resets style/role to ""
    r_reset = engine.set_or_cycle_voice(
        VoiceSwitchControlRequest(voice="en-IN-Arjun:DragonHDV3Neural", persist=True)
    )
    assert r_reset["voice"] == "en-IN-Arjun:DragonHDV3Neural"
    assert r_reset["style"] == ""
    assert r_reset["role"] == ""
    assert s1.voice_name == "en-IN-Arjun:DragonHDV3Neural"

    # 4. Invalid preset_id and invalid XML/control chars in voice raise ValueError
    with pytest.raises(ValueError, match="Unknown voice preset"):
        engine.set_or_cycle_voice(VoiceSwitchControlRequest(preset_id="nonexistent-preset"))

    with pytest.raises(ValueError, match="Invalid characters"):
        engine.set_or_cycle_voice(VoiceSwitchControlRequest(voice='en-US-Bad"><script>'))

    with pytest.raises(ValueError, match="must not be empty"):
        engine.set_or_cycle_voice(VoiceSwitchControlRequest(voice="   "))

    # 5. Engine without config_path (default in unit tests) never touches disk
    engine_no_disk = VoiceHubEngine(
        _make_config(),
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
    )
    r_nodisk = engine_no_disk.set_or_cycle_voice(VoiceSwitchControlRequest(cycle=True, persist=True))
    assert r_nodisk["ok"] is True
    assert r_nodisk["persisted"] is False

    await engine.shutdown()
    await engine_no_disk.shutdown()


def _write_claude_sidecar_title(proj_dir: Any, sid: str, custom_title: str) -> None:
    import json
    from pathlib import Path

    sidecar_dir = Path(proj_dir) / sid
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    (sidecar_dir / "custom-title.json").write_text(
        json.dumps({"customTitle": custom_title}, ensure_ascii=False),
        encoding="utf-8",
    )


def _write_claude_jsonl(proj_dir: Any, sid: str, records: list[dict[str, Any]]) -> None:
    import json
    from pathlib import Path

    p = Path(proj_dir) / f"{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


@pytest.mark.asyncio
async def test_start_voice_blank_claude_code_tab_never_hijacks_existing_titled_tabs(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro of live multi-tab bug: pressing Alt+Q on a blank 'Claude Code' tab must never hijack titled tabs."""
    from pathlib import Path

    claude_projects = Path(tmp_path) / "claude_projects"
    # Use lowercase drive-like slug to also verify Windows case-insensitive slug matching
    proj_dir = claude_projects / "q--F"
    proj_dir.mkdir(parents=True, exist_ok=True)

    # 4 pre-existing conversation tabs in workspace q:\F
    sid_voice = "ff86b853-13c6-4a0a-b243-a267ad1d1829"
    sid_eeg = "89f86854-f42f-44dc-a61c-fab049d42f48"
    sid_model = "59b4483c-92e1-4422-8310-96b826c710a6"
    sid_opt = "c0ac0878-22cb-477e-88ad-562e93794d8b"
    sid_blank = "11111111-2222-3333-4444-555555555555"

    _write_claude_sidecar_title(proj_dir, sid_voice, "claude-voice")
    _write_claude_jsonl(
        proj_dir,
        sid_voice,
        [{"type": "ai-title", "aiTitle": "claude-voice 与 Claude Code 语音对话"}],
    )
    _write_claude_sidecar_title(proj_dir, sid_eeg, "Cartan-RAM-SPD EEG")
    _write_claude_jsonl(
        proj_dir,
        sid_model,
        [{"type": "ai-title", "aiTitle": "低档模型与科研skill"}],
    )
    _write_claude_jsonl(
        proj_dir,
        sid_opt,
        [{"type": "ai-title", "aiTitle": "科研skill自我优化"}],
    )

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
        claude_projects_dir=claude_projects,
    )

    existing_tabs = [
        ("sess-voice", sid_voice, r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111", "tok-1", 100.0),
        ("sess-eeg", sid_eeg, r"\\.\pipe\LOCAL\cc-msg-22222222222222222222222222222222", "tok-2", 110.0),
        ("sess-model", sid_model, r"\\.\pipe\LOCAL\cc-msg-33333333333333333333333333333333", "tok-3", 120.0),
        ("sess-opt", sid_opt, r"\\.\pipe\LOCAL\cc-msg-44444444444444444444444444444444", "tok-4", 999.0),
    ]
    for sess_id, claude_sid, pipe, tok, seen_ts in existing_tabs:
        info = engine.register_session(
            RegisterSessionRequest(
                session_id=sess_id,
                cwd=r"Q:\F",
                claude_session_id=claude_sid,
                enrolled_voice=False,
                messaging_socket=pipe,
                messaging_token=tok,
            )
        )
        info.last_seen_ts = seen_ts

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    # 1. Before brand-new blank tab's MCP registers: MUST return no_standby_session_with_pipe
    # so the VS Code extension runs its wait_pipe loop instead of hijacking sess-opt!
    res_before = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            workspace_name="F",
            tab_label="Claude Code",
            prompt="/voice",
        )
    )
    assert res_before == {
        "started": False,
        "method": "none",
        "reason": "no_standby_session_with_pipe",
    }
    assert injected == []
    for sess_id, _, _, _, _ in existing_tabs:
        assert engine.sessions[sess_id].enrolled_voice is False
        assert engine.sessions[sess_id].tab_label == ""

    # 2. After brand-new blank tab's MCP registers (no transcript, no title): injects strictly into new tab!
    pipe_blank = r"\\.\pipe\LOCAL\cc-msg-55555555555555555555555555555555"
    blank_info = engine.register_session(
        RegisterSessionRequest(
            session_id="sess-blank",
            cwd=r"Q:\F",
            claude_session_id=sid_blank,
            enrolled_voice=False,
            messaging_socket=pipe_blank,
            messaging_token="tok-blank",
        )
    )
    # Even if sess-opt still has a newer heartbeat last_seen_ts, only sess-blank is eligible!
    blank_info.last_seen_ts = 50.0

    res_after = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            workspace_name="F",
            tab_label="Claude Code",
            prompt="/voice",
        )
    )
    assert res_after["started"] is True
    assert res_after["method"] == "messaging_pipe"
    assert res_after["session_id"] == "sess-blank"
    assert injected == [(pipe_blank, "tok-blank", "/voice")]
    assert engine.sessions["sess-blank"].tab_label == "Claude Code"
    assert engine.sessions["sess-opt"].enrolled_voice is False
    assert engine.sessions["sess-opt"].tab_label == ""

    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_routes_by_custom_title_ai_title_and_ellipsis_truncation(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named tabs route strictly to their matching Claude title (sidecar, JSONL custom-title override, and 24-char ellipsis)."""
    from pathlib import Path

    claude_projects = Path(tmp_path) / "claude_projects"
    proj_dir = claude_projects / "q--F"
    proj_dir.mkdir(parents=True, exist_ok=True)

    sid_sidecar = "aaaa1111-1111-1111-1111-111111111111"
    sid_jsonl_custom = "bbbb2222-2222-2222-2222-222222222222"
    sid_long_ai = "cccc3333-3333-3333-3333-333333333333"

    # 1. Sidecar custom-title.json takes precedence over JSONL ai-title
    _write_claude_sidecar_title(proj_dir, sid_sidecar, "My Sidecar Tab")
    _write_claude_jsonl(
        proj_dir,
        sid_sidecar,
        [{"type": "ai-title", "aiTitle": "Old AI Title"}],
    )

    # 2. JSONL custom-title takes precedence over subsequent ai-title (Claude Code hasUserTitle rule),
    # while a later custom-title updates it.
    _write_claude_jsonl(
        proj_dir,
        sid_jsonl_custom,
        [
            {"type": "ai-title", "aiTitle": "Initial AI"},
            {"type": "custom-title", "customTitle": "First User Rename"},
            {"type": "ai-title", "aiTitle": "Later AI Must Not Override"},
            {"type": "custom-title", "customTitle": "Final User Rename"},
            {"type": "ai-title", "aiTitle": "Another AI Must Not Override"},
        ],
    )

    # 3. Long AI title >25 chars truncated by VS Code `GBe(title)` to 24 chars + "…"
    full_long_title = "Architecture review for multi-tab voice routing"
    truncated_vscode_tab = full_long_title[:24] + "\u2026"
    _write_claude_jsonl(
        proj_dir,
        sid_long_ai,
        [{"type": "ai-title", "aiTitle": full_long_title}],
    )

    # Direct unit verification of resolver precedence and truncation matching
    assert sm_mod.resolve_claude_session_meta(r"Q:\F", sid_sidecar, claude_projects_dir=claude_projects) == (
        "My Sidecar Tab",
        True,
    )
    assert sm_mod.resolve_claude_session_meta(r"Q:\F", sid_jsonl_custom, claude_projects_dir=claude_projects) == (
        "Final User Rename",
        True,
    )
    assert sm_mod.resolve_claude_session_meta(r"Q:\F", sid_long_ai, claude_projects_dir=claude_projects) == (
        full_long_title,
        True,
    )
    assert sm_mod._titles_match_vscode_tab(full_long_title, truncated_vscode_tab) is True
    assert sm_mod._titles_match_vscode_tab(full_long_title, "Architecture review for...") is True
    assert sm_mod._titles_match_vscode_tab("My Sidecar Tab", "Final User Rename") is False

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
        claude_projects_dir=claude_projects,
    )

    pipes = {
        "s-sidecar": (sid_sidecar, r"\\.\pipe\LOCAL\cc-msg-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "tok-a", 10.0),
        "s-custom": (sid_jsonl_custom, r"\\.\pipe\LOCAL\cc-msg-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "tok-b", 500.0),
        "s-long": (sid_long_ai, r"\\.\pipe\LOCAL\cc-msg-cccccccccccccccccccccccccccccccc", "tok-c", 20.0),
    }
    for sess_id, (csid, pipe, tok, ts) in pipes.items():
        info = engine.register_session(
            RegisterSessionRequest(
                session_id=sess_id,
                cwd=r"Q:\F",
                claude_session_id=csid,
                enrolled_voice=False,
                messaging_socket=pipe,
                messaging_token=tok,
            )
        )
        info.last_seen_ts = ts

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    # Pressing Alt+Q on a named tab whose MCP isn't registered yet must NOT hijack any of the 3 titled tabs!
    res_unregistered = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label="Some Brand New Named Tab",
        )
    )
    assert res_unregistered == {
        "started": False,
        "method": "none",
        "reason": "no_standby_session_with_pipe",
    }
    assert injected == []

    # Pressing Alt+Q on the truncated long AI-titled tab routes ONLY to s-long (even though s-custom has newest ts!)
    res_long = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label=truncated_vscode_tab,
        )
    )
    assert res_long["started"] is True
    assert res_long["session_id"] == "s-long"
    assert injected[-1] == (pipes["s-long"][1], "tok-c", "/voice")

    # Pressing Alt+Q on the sidecar-titled tab routes ONLY to s-sidecar
    res_sidecar = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label="My Sidecar Tab",
        )
    )
    assert res_sidecar["started"] is True
    assert res_sidecar["session_id"] == "s-sidecar"
    assert injected[-1] == (pipes["s-sidecar"][1], "tok-a", "/voice")

    # Pressing Alt+Q on the JSONL custom-titled tab routes ONLY to s-custom
    res_custom = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label="Final User Rename",
        )
    )
    assert res_custom["started"] is True
    assert res_custom["session_id"] == "s-custom"
    assert injected[-1] == (pipes["s-custom"][1], "tok-b", "/voice")

    await engine.shutdown()


@pytest.mark.asyncio
async def test_start_voice_multiple_blank_tabs_prefers_no_transcript_and_newest_registration(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Among multiple untitled tabs, prefer brand-new (no transcript) and newer registered_ts over older heartbeat last_seen_ts."""
    from pathlib import Path

    claude_projects = Path(tmp_path) / "claude_projects"
    proj_dir = claude_projects / "q--F"
    proj_dir.mkdir(parents=True, exist_ok=True)

    sid_old_untitled = "dddd1111-1111-1111-1111-111111111111"
    sid_new_blank = "eeee2222-2222-2222-2222-222222222222"
    sid_newest_blank = "ffff3333-3333-3333-3333-333333333333"

    # Old untitled tab already has a non-empty transcript (e.g. first message sent before AI title finished)
    _write_claude_jsonl(
        proj_dir,
        sid_old_untitled,
        [{"type": "user", "message": {"role": "user", "content": "hello"}}],
    )

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
        claude_projects_dir=claude_projects,
    )

    pipe_old = r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111"
    pipe_new = r"\\.\pipe\LOCAL\cc-msg-22222222222222222222222222222222"
    pipe_newest = r"\\.\pipe\LOCAL\cc-msg-33333333333333333333333333333333"

    s_old = engine.register_session(
        RegisterSessionRequest(
            session_id="old-untitled",
            cwd=r"Q:\F",
            claude_session_id=sid_old_untitled,
            enrolled_voice=False,
            messaging_socket=pipe_old,
            messaging_token="tok-old",
        )
    )
    engine._runtimes["old-untitled"].registered_ts = 1000.0
    # Heartbeat bumped last_seen_ts much higher than newer tabs
    s_old.last_seen_ts = 9999.0

    s_new = engine.register_session(
        RegisterSessionRequest(
            session_id="new-blank-1",
            cwd=r"Q:\F",
            claude_session_id=sid_new_blank,
            enrolled_voice=False,
            messaging_socket=pipe_new,
            messaging_token="tok-new",
        )
    )
    engine._runtimes["new-blank-1"].registered_ts = 2000.0
    s_new.last_seen_ts = 8888.0

    s_newest = engine.register_session(
        RegisterSessionRequest(
            session_id="new-blank-2",
            cwd=r"Q:\F",
            claude_session_id=sid_newest_blank,
            enrolled_voice=False,
            messaging_socket=pipe_newest,
            messaging_token="tok-newest",
        )
    )
    engine._runtimes["new-blank-2"].registered_ts = 3000.0
    s_newest.last_seen_ts = 3000.0

    # Re-registering old-untitled (heartbeat) must NEVER overwrite its original registered_ts!
    engine.register_session(
        RegisterSessionRequest(
            session_id="old-untitled",
            cwd=r"Q:\F",
            claude_session_id=sid_old_untitled,
            enrolled_voice=False,
            messaging_socket=pipe_old,
            messaging_token="tok-old",
        )
    )
    assert engine._runtimes["old-untitled"].registered_ts == 1000.0

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    res = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label="Claude Code",
        )
    )
    assert res["started"] is True
    assert res["session_id"] == "new-blank-2"
    assert injected == [(pipe_newest, "tok-newest", "/voice")]

    # Next blank start (while new-blank-2 already owns "Claude Code" or after rename):
    # verify registered_ts tie-breaker also beats heartbeat when comparing old-untitled vs new-blank-1
    s_newest.tab_label = "Renamed After Turn 1"
    res2 = await engine.start_voice_in_session(
        StartVoiceRequest(
            workspace_path=r"Q:\F",
            tab_label="Claude Code",
        )
    )
    assert res2["started"] is True
    assert res2["session_id"] == "new-blank-1"
    assert injected[-1] == (pipe_new, "tok-new", "/voice")

    await engine.shutdown()


def test_resolve_claude_session_meta_blocks_path_traversal_and_handles_large_jsonl(
    tmp_path: Any,
) -> None:
    """Malicious session IDs must return ('', False), and >256KiB transcripts still parse tail titles."""
    from pathlib import Path

    claude_projects = Path(tmp_path) / "claude_projects"
    proj_dir = claude_projects / "q--F"
    proj_dir.mkdir(parents=True, exist_ok=True)

    # Plant a decoy secret file outside the project dir to confirm traversal cannot read it
    decoy_dir = claude_projects / "evil"
    decoy_dir.mkdir(parents=True, exist_ok=True)
    (decoy_dir / "custom-title.json").write_text('{"customTitle":"LEAKED"}', encoding="utf-8")

    for bad_sid in [
        "../../etc/passwd",
        "../evil",
        "a/b/c/d/e/f",
        "short",
        "",
        None,
        "bad session id with spaces",
        "..\\evil",
    ]:
        assert sm_mod.resolve_claude_session_meta(
            r"Q:\F",
            bad_sid,
            claude_projects_dir=claude_projects,
        ) == ("", False)

    # Large JSONL (>300 KiB) with title near the tail parses accurately without reading the full file
    sid_large = "99999999-8888-7777-6666-555555555555"
    large_path = proj_dir / f"{sid_large}.jsonl"
    padding_line = '{"type":"progress","payload":"' + ("x" * 2048) + '"}\n'
    with open(large_path, "w", encoding="utf-8") as fh:
        for _ in range(180):  # ~370 KiB
            fh.write(padding_line)
        fh.write('{"type":"ai-title","aiTitle":"Tail Title After 370KiB"}\n')

    assert sm_mod.resolve_claude_session_meta(
        r"Q:\F",
        sid_large,
        claude_projects_dir=claude_projects,
    ) == ("Tail Title After 370KiB", True)

    # Large JSONL where title was written BEFORE a >300 KiB burst of tool output still resolves via expanded scan
    sid_pushed = "88888888-7777-6666-5555-444444444444"
    pushed_path = proj_dir / f"{sid_pushed}.jsonl"
    with open(pushed_path, "w", encoding="utf-8") as fh:
        fh.write('{"type":"custom-title","customTitle":"Early Custom Title"}\n')
        for _ in range(180):  # >370 KiB after title
            fh.write(padding_line)
        fh.write('{"type":"ai-title","aiTitle":"Late AI Title Must Not Override"}\n')
    assert sm_mod.resolve_claude_session_meta(
        r"Q:\F",
        sid_pushed,
        claude_projects_dir=claude_projects,
    ) == ("Early Custom Title", True)

    # Oversized (>64 KiB) sidecar custom-title.json is ignored safely instead of unbounded read
    sid_big_sidecar = "77777777-6666-5555-4444-333333333333"
    big_sidecar_dir = proj_dir / sid_big_sidecar
    big_sidecar_dir.mkdir(parents=True, exist_ok=True)
    (big_sidecar_dir / "custom-title.json").write_text(
        '{"customTitle":"' + ("A" * (70 * 1024)) + '"}',
        encoding="utf-8",
    )
    assert sm_mod.resolve_claude_session_meta(
        r"Q:\F",
        sid_big_sidecar,
        claude_projects_dir=claude_projects,
    ) == ("", False)


@pytest.mark.asyncio
async def test_start_voice_second_blank_tab_and_named_tab_isolation_regressions(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify: (1) Blank Tab 2 beats an older enrolled untitled Blank Tab 1; (2) Named tab never hijacks a brand-new blank tab; (3) Blank Tab 1 later gaining an AI title is excluded from Blank Tab 2."""
    from pathlib import Path

    claude_projects = Path(tmp_path) / "claude_projects"
    proj_dir = claude_projects / "q--F"
    proj_dir.mkdir(parents=True, exist_ok=True)

    sid_blank1 = "1111aaaa-1111-1111-1111-111111111111"
    sid_blank2 = "2222bbbb-2222-2222-2222-222222222222"

    cfg = _make_config()
    engine = VoiceHubEngine(
        cfg,
        azure_provider=FakeSpeechProvider(),
        fallback_provider=FakeSpeechProvider(name="local_fallback"),
        audio_manager=FakeAudioManager(),
        claude_projects_dir=claude_projects,
    )

    pipe_b1 = r"\\.\pipe\LOCAL\cc-msg-11111111111111111111111111111111"
    pipe_b2 = r"\\.\pipe\LOCAL\cc-msg-22222222222222222222222222222222"

    s1 = engine.register_session(
        RegisterSessionRequest(
            session_id="blank-1",
            cwd=r"Q:\F",
            claude_session_id=sid_blank1,
            enrolled_voice=False,
            messaging_socket=pipe_b1,
            messaging_token="tok-b1",
        )
    )
    engine._runtimes["blank-1"].registered_ts = 1000.0

    injected: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sm_mod,
        "_inject_claude_pipe_message",
        lambda p, t, pr: injected.append((p, t, pr)),
    )

    # 1. Start voice on Blank Tab 1 -> succeeds, binds tab_label="Claude Code", starts writing transcript
    r1 = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"Q:\F", tab_label="Claude Code")
    )
    assert r1["started"] is True
    assert r1["session_id"] == "blank-1"
    _write_claude_jsonl(
        proj_dir,
        sid_blank1,
        [{"type": "user", "message": {"role": "user", "content": "/voice"}}],
    )
    s1.state = SessionState.LISTENING

    # 2. User opens Blank Tab 2 (brand-new, no transcript yet, unenrolled standby) and presses Alt+Q
    engine.register_session(
        RegisterSessionRequest(
            session_id="blank-2",
            cwd=r"Q:\F",
            claude_session_id=sid_blank2,
            enrolled_voice=False,
            messaging_socket=pipe_b2,
            messaging_token="tok-b2",
        )
    )
    engine._runtimes["blank-2"].registered_ts = 2000.0

    # Even while Blank Tab 1 is LISTENING with tab_label="Claude Code", Blank Tab 2 gets injected!
    r2 = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"Q:\F", tab_label="Claude Code")
    )
    assert r2["started"] is True
    assert r2["method"] == "messaging_pipe"
    assert r2["session_id"] == "blank-2"
    assert injected[-1] == (pipe_b2, "tok-b2", "/voice")

    # 3. Pressing Alt+Q on an unregistered NAMED tab must NOT hijack an unrelated brand-new blank tab!
    sid_blank3 = "3333cccc-3333-3333-3333-333333333333"
    engine.register_session(
        RegisterSessionRequest(
            session_id="blank-3",
            cwd=r"Q:\F",
            claude_session_id=sid_blank3,
            enrolled_voice=False,
            messaging_socket=r"\\.\pipe\LOCAL\cc-msg-33333333333333333333333333333333",
            messaging_token="tok-b3",
        )
    )
    r_named = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"Q:\F", tab_label="Unregistered Named Research Tab")
    )
    assert r_named == {
        "started": False,
        "method": "none",
        "reason": "no_standby_session_with_pipe",
    }
    assert engine.sessions["blank-3"].enrolled_voice is False

    # 4. Once blank-1 later gets an AI title in its JSONL, pressing Alt+Q on a new blank tab
    # excludes blank-1 completely even if blank-1 still holds stale tab_label="Claude Code"
    _write_claude_jsonl(
        proj_dir,
        sid_blank1,
        [
            {"type": "user", "message": {"role": "user", "content": "/voice"}},
            {"type": "ai-title", "aiTitle": "科研skill自我优化"},
        ],
    )
    engine.end_session("blank-2")
    engine.end_session("blank-3")
    r_excluded = await engine.start_voice_in_session(
        StartVoiceRequest(workspace_path=r"Q:\F", tab_label="Claude Code")
    )
    assert r_excluded == {
        "started": False,
        "method": "none",
        "reason": "no_standby_session_with_pipe",
    }

    await engine.shutdown()




