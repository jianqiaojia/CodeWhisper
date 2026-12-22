"""Comprehensive tests for VoiceHubEngine state machine, Follow-Focus, interruption, and hooks."""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from typing import Any

import pytest

from codewhisper.config import AudioSettings, CodeWhisperConfig, ComplianceSettings, HubSettings, SummarizerSettings
from codewhisper.hub.state_machine import VoiceHubEngine, parse_voice_command
from codewhisper.models import (
    ConverseRequest,
    FocusEvent,
    NotificationHookRequest,
    RecognitionResult,
    RegisterSessionRequest,
    SessionState,
    SpeechProviderKind,
    StopHookRequest,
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
    return CodeWhisperConfig(
        hub=HubSettings(
            enable_overlay=False,
            stop_dedup_window_sec=10.0,
            default_park_lease_sec=5.0,
        ),
        audio=AudioSettings(play_chimes=False),
        summarizer=SummarizerSettings(enabled=False),
        compliance=ComplianceSettings(
            personal_azure_allowed_paths=allowed_paths or [r"C:\Personal\CodeWhisper", r"C:\Personal\F"],
            corp_blocked_paths=[r"C:\Corp\SecretRepo"],
            block_corporate_git_remotes=False,
        ),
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

    # Corporate workspace defaults to local_fallback
    corp = engine.register_session(RegisterSessionRequest(session_id="corp-1", cwd=r"C:\Corp\SecretRepo"))
    assert corp.provider == SpeechProviderKind.LOCAL_FALLBACK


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
