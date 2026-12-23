"""FastMCP stdio bridge for CodeWhisper V2.

Each VS Code Claude Code window spawns one bridge process over MCP stdio.
The bridge guarantees a single-instance local Voice Hub, registers this window,
and forwards voice tool calls over localhost HTTP with Bearer auth.

CRITICAL: Never write anything to stdout — stdout is reserved strictly for
MCP JSON-RPC framing. All bridge logging goes to stderr / ~/.codewhisper/logs/bridge.log.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
from mcp.server.fastmcp import Context, FastMCP

from codewhisper.config import (
    CodeWhisperConfig,
    get_data_dir,
    load_config,
    read_hub_info,
    read_hub_token,
)
from codewhisper.models import (
    ConverseRequest,
    RegisterSessionRequest,
    SpeakRequest,
)

HUB_LAUNCH_MUTEX_NAME = r"Local\CodeWhisperVoiceHubLaunchMutex"
HUB_LAUNCH_TIMEOUT_SEC = 8.0
HUB_HEALTH_POLL_INTERVAL_SEC = 0.25
PROGRESS_INTERVAL_SEC = 5.0
STANDBY_UNREGISTERED_POLL_SEC = 2.0
STANDBY_REGISTERED_POLL_SEC = 5.0


def _configure_logging() -> logging.Logger:
    """Configure logging strictly to file and stderr; NEVER stdout."""
    logger = logging.getLogger("codewhisper.mcp_bridge")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stderr_handler)

    try:
        log_dir = get_data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_dir / "bridge.log", encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        pass

    return logger


logger = _configure_logging()


@contextmanager
def _hub_launch_lock(timeout_ms: int = 12000) -> Iterator[None]:
    """Cross-process lock preventing N simultaneous VS Code windows from spawning N Hubs.

    Uses a Windows named mutex (`Local\\CodeWhisperVoiceHubLaunchMutex`) via ctypes on Windows,
    falling back to an exclusive lockfile on POSIX platforms.
    """
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel32.ReleaseMutex.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool

        handle = kernel32.CreateMutexW(None, False, HUB_LAUNCH_MUTEX_NAME)
        if not handle:
            logger.warning("CreateMutexW failed (err=%s); proceeding without mutex", ctypes.get_last_error())
            yield
            return

        acquired = False
        try:
            wait_result = kernel32.WaitForSingleObject(handle, timeout_ms)
            # WAIT_OBJECT_0 (0x0) or WAIT_ABANDONED (0x80) both grant ownership
            acquired = wait_result in (0x00000000, 0x00000080)
            yield
        finally:
            if acquired:
                kernel32.ReleaseMutex(handle)
            kernel32.CloseHandle(handle)
        return

    # POSIX file-lock fallback
    lock_path = get_data_dir() / "hub-launch.lock"
    lock_file = None
    try:
        import fcntl

        lock_file = open(lock_path, "a+", encoding="utf-8")
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield
    finally:
        if lock_file is not None:
            try:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass


def _resolve_hub_endpoint(cfg: CodeWhisperConfig) -> tuple[str, int]:
    """Resolve current Hub host and port from hub.json (preferred) or config."""
    info = read_hub_info()
    port = cfg.hub.port
    if info and isinstance(info.get("port"), int):
        port = int(info["port"])
    host = "127.0.0.1"
    return f"http://{host}:{port}", port


def _check_hub_healthy_sync(base_url: str, timeout_sec: float = 0.6) -> bool:
    """Synchronous GET /health probe against local Hub."""
    try:
        with httpx.Client(timeout=timeout_sec) as client:
            resp = client.get(f"{base_url}/health")
            if resp.status_code == 200:
                data = resp.json()
                return isinstance(data, dict) and data.get("status") == "ok"
    except Exception:
        return False
    return False


def _spawn_hub_detached(cfg: CodeWhisperConfig) -> subprocess.Popen[Any]:
    """Spawn `python -m codewhisper.hub.server` completely detached with stdio closed."""
    cmd = [sys.executable, "-m", "codewhisper.hub.server", "--port", str(cfg.hub.port)]
    if not cfg.hub.enable_overlay:
        cmd.append("--no-overlay")

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True

    logger.info("Launching detached CodeWhisper Voice Hub: %s", cmd)
    return subprocess.Popen(cmd, **kwargs)


def ensure_hub_running(
    cfg: CodeWhisperConfig | None = None,
    *,
    launch_timeout_sec: float = HUB_LAUNCH_TIMEOUT_SEC,
) -> tuple[str, str]:
    """Ensure the single-instance Voice Hub is running and return `(base_url, bearer_token)`.

    Fast-paths without locking when `/health` responds OK and a non-empty `hub.token` exists.
    Otherwise acquires the named cross-process mutex, re-checks health, launches detached
    if still down, and polls `/health` until ready or timeout.
    """
    config = cfg or load_config()
    base_url, _ = _resolve_hub_endpoint(config)
    token = read_hub_token()
    if token and _check_hub_healthy_sync(base_url):
        return base_url, token

    early_exit_code: int | None = None
    with _hub_launch_lock():
        # Re-check inside lock — another VS Code window may have just launched the Hub
        base_url, _ = _resolve_hub_endpoint(config)
        token = read_hub_token()
        if token and _check_hub_healthy_sync(base_url):
            return base_url, token

        # Also check configured port in case hub.json had a stale port
        configured_url = f"http://127.0.0.1:{config.hub.port}"
        if configured_url != base_url and token and _check_hub_healthy_sync(configured_url):
            return configured_url, token

        proc = _spawn_hub_detached(config)

        deadline = time.monotonic() + launch_timeout_sec
        while time.monotonic() < deadline:
            time.sleep(HUB_HEALTH_POLL_INTERVAL_SEC)
            base_url, _ = _resolve_hub_endpoint(config)
            token = read_hub_token()
            if token and _check_hub_healthy_sync(base_url, timeout_sec=0.5):
                logger.info("Voice Hub ready at %s", base_url)
                return base_url, token
            if configured_url != base_url and token and _check_hub_healthy_sync(configured_url, timeout_sec=0.5):
                logger.info("Voice Hub ready at %s", configured_url)
                return configured_url, token
            if proc is not None and proc.poll() is not None:
                early_exit_code = proc.returncode
                logger.error("Spawned Voice Hub exited early with returncode=%s", early_exit_code)
                break

    if early_exit_code is not None:
        raise RuntimeError(
            f"CodeWhisper Voice Hub exited early on startup (returncode={early_exit_code}). "
            f"Run `codewhisper doctor` to diagnose."
        )
    raise RuntimeError(
        f"CodeWhisper Voice Hub failed to become healthy within {launch_timeout_sec:.1f}s "
        f"(checked {base_url}). Run `codewhisper doctor` to diagnose."
    )


class BridgeClient:
    """Per-VS-Code-window MCP bridge state and async HTTP client for the Voice Hub."""

    def __init__(
        self,
        *,
        session_id: str | None = None,
        cwd: str | None = None,
        pid: int | None = None,
        cfg: CodeWhisperConfig | None = None,
    ) -> None:
        self.session_id: str = session_id or uuid.uuid4().hex[:12]
        self.cwd: str = cwd or os.getcwd()
        self.pid: int = pid if pid is not None else os.getpid()
        self._cfg: CodeWhisperConfig | None = cfg
        self._reg_lock = threading.Lock()
        self._registered_token: str | None = None
        self._registered_base_url: str | None = None
        self._registered_enrolled: bool = False
        self._claude_session_id: str | None = (
            os.environ.get("CLAUDE_CODE_SESSION_ID")
            or os.environ.get("CLAUDE_SESSION_ID")
            or None
        )
        # Kept strictly in memory — NEVER written to disk or logged.
        self._messaging_socket: str | None = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET") or None
        self._messaging_token: str | None = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN") or None

    def _get_config(self) -> CodeWhisperConfig:
        return self._cfg if self._cfg is not None else load_config()

    async def _ensure_hub_async(self) -> tuple[str, str]:
        return await asyncio.to_thread(ensure_hub_running, self._get_config())

    @staticmethod
    def _auth_headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _build_register_request(self, *, enrolled_voice: bool) -> RegisterSessionRequest:
        return RegisterSessionRequest(
            session_id=self.session_id,
            cwd=self.cwd,
            claude_session_id=self._claude_session_id,
            label_hint=Path(self.cwd).name or self.cwd,
            pid=self.pid,
            enrolled_voice=enrolled_voice,
            messaging_socket=self._messaging_socket,
            messaging_token=self._messaging_token,
        )

    async def ensure_registered(
        self,
        *,
        force: bool = False,
        enrolled_voice: bool = True,
    ) -> tuple[str, str]:
        """Ensure Hub is running and this bridge session is registered (re-registers on Hub restart)."""
        base_url, token = await self._ensure_hub_async()
        with self._reg_lock:
            already_ok = (
                not force
                and self._registered_token == token
                and self._registered_base_url == base_url
                and (not enrolled_voice or self._registered_enrolled)
            )
        if already_ok:
            return base_url, token

        req = self._build_register_request(enrolled_voice=enrolled_voice)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{base_url}/sessions/register",
                json=req.model_dump(mode="json"),
                headers=self._auth_headers(token),
            )
            resp.raise_for_status()
        with self._reg_lock:
            self._registered_token = token
            self._registered_base_url = base_url
            if enrolled_voice:
                self._registered_enrolled = True
        logger.info(
            "Registered bridge session %s (cwd=%s, enrolled_voice=%s) at %s",
            self.session_id,
            self.cwd,
            enrolled_voice,
            base_url,
        )
        return base_url, token

    def try_register_standby_sync(self) -> bool:
        """Register as a standby session (`enrolled_voice=False`) ONLY if a Hub is already healthy.

        Never spawns a new Hub, never writes to stdout, and never downgrades an already-enrolled session.
        """
        try:
            cfg = self._get_config()
            token = read_hub_token()
            if not token:
                return False

            base_url, _ = _resolve_hub_endpoint(cfg)
            with self._reg_lock:
                if self._registered_token == token and self._registered_base_url == base_url:
                    return True

            if not _check_hub_healthy_sync(base_url, timeout_sec=0.5):
                configured_url = f"http://127.0.0.1:{cfg.hub.port}"
                if configured_url == base_url or not _check_hub_healthy_sync(configured_url, timeout_sec=0.5):
                    return False
                base_url = configured_url

            req = self._build_register_request(enrolled_voice=False)
            with httpx.Client(timeout=2.0) as client:
                resp = client.post(
                    f"{base_url}/sessions/register",
                    json=req.model_dump(mode="json"),
                    headers=self._auth_headers(token),
                )
                if resp.status_code != 200:
                    return False

            with self._reg_lock:
                if self._registered_token != token or self._registered_base_url != base_url:
                    self._registered_enrolled = False
                self._registered_token = token
                self._registered_base_url = base_url
            logger.info(
                "Registered standby bridge session %s (cwd=%s, has_pipe=%s) at %s",
                self.session_id,
                self.cwd,
                bool(self._messaging_socket and self._messaging_token),
                base_url,
            )
            return True
        except Exception as exc:
            logger.debug("Standby registration attempt skipped: %s", exc)
            return False

    def unregister_best_effort_sync(self, *, timeout_sec: float = 0.5) -> None:
        """Best-effort synchronous unregister invoked at process exit so closed tabs don't linger."""
        with self._reg_lock:
            base_url = self._registered_base_url
            token = self._registered_token
            self._registered_token = None
            self._registered_base_url = None
            self._registered_enrolled = False
        if not base_url or not token:
            return
        try:
            with httpx.Client(timeout=timeout_sec) as client:
                client.post(
                    f"{base_url}/sessions/{self.session_id}/end",
                    json={},
                    headers=self._auth_headers(token),
                )
        except Exception:
            pass

    async def _post_with_reregister(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
        register_first: bool = True,
    ) -> dict[str, Any]:
        """POST to the Hub, automatically re-launching/re-registering once if the Hub restarted."""
        if register_first:
            base_url, token = await self.ensure_registered()
        else:
            base_url, token = await self._ensure_hub_async()

        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(
                        f"{base_url}{path}",
                        json=payload,
                        headers=self._auth_headers(token),
                    )
                    if resp.status_code == 401 and attempt == 0:
                        with self._reg_lock:
                            self._registered_token = None
                            self._registered_enrolled = False
                        base_url, token = await self.ensure_registered(force=True)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    return data if isinstance(data, dict) else {"result": data}
            except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                if attempt == 0:
                    logger.warning("Hub connection failed on %s (%s); attempting recovery", path, exc)
                    with self._reg_lock:
                        self._registered_token = None
                        self._registered_enrolled = False
                    if register_first:
                        base_url, token = await self.ensure_registered(force=True)
                    else:
                        base_url, token = await self._ensure_hub_async()
                    continue
                raise
        raise RuntimeError(f"POST {path} failed after retry")

    async def _get_with_retry(self, path: str, *, timeout: float = 10.0) -> dict[str, Any]:
        base_url, token = await self._ensure_hub_async()
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.get(
                        f"{base_url}{path}",
                        headers=self._auth_headers(token),
                    )
                    if resp.status_code == 401 and attempt == 0:
                        base_url, token = await self._ensure_hub_async()
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    return data if isinstance(data, dict) else {"result": data}
            except (httpx.ConnectError, httpx.RemoteProtocolError):
                if attempt == 0:
                    with self._reg_lock:
                        self._registered_token = None
                        self._registered_enrolled = False
                    base_url, token = await self._ensure_hub_async()
                    continue
                raise
        raise RuntimeError(f"GET {path} failed after retry")

    async def voice_converse(
        self,
        say: str = "",
        grammar_tip: str = "",
        expect_reply: bool = True,
        language: str = "auto",
        coach_mode: bool = False,
        max_wait_sec: float | None = None,
        ctx: Context | None = None,
        test_audio_wav_b64: str | None = None,
    ) -> dict[str, Any]:
        configured_wait = (
            float(max_wait_sec)
            if max_wait_sec is not None
            else float(self._get_config().hub.default_park_lease_sec)
        )
        clamped_wait = max(5.0, min(210.0, configured_wait))
        http_timeout = min(clamped_wait + 90.0, 290.0)
        req = ConverseRequest(
            session_id=self.session_id,
            cwd=self.cwd,
            say=say,
            grammar_tip=grammar_tip,
            expect_reply=expect_reply,
            language=language,
            coach_mode=coach_mode,
            max_wait_sec=clamped_wait,
            claude_session_id=self._claude_session_id,
            test_audio_wav_b64=test_audio_wav_b64,
        )

        progress_task: asyncio.Task[None] | None = None
        if ctx is not None:

            async def _progress_loop() -> None:
                step = 0
                total = max(1, int(clamped_wait // PROGRESS_INTERVAL_SEC))
                while True:
                    await asyncio.sleep(PROGRESS_INTERVAL_SEC)
                    step += 1
                    try:
                        await ctx.report_progress(
                            progress=min(step, total),
                            total=total,
                            message="Voice Hub speaking/listening...",
                        )
                    except Exception:
                        # Host may not support progress notifications; never disrupt converse
                        return

            progress_task = asyncio.create_task(_progress_loop())

        try:
            raw = await self._post_with_reregister(
                "/converse",
                req.model_dump(mode="json"),
                timeout=http_timeout,
                register_first=True,
            )
        except Exception as exc:
            logger.error("voice_converse failed: %s", exc)
            return {
                "status": "error",
                "transcript": "",
                "detected_language": "",
                "pronunciation": None,
                "active_label": Path(self.cwd).name or self.cwd,
                "provider_used": "",
                "compliance_note": "",
                "hint": f"Voice Hub error: {exc}",
                "should_retry": False,
            }
        finally:
            if progress_task is not None:
                progress_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await progress_task

        return {
            "status": raw.get("status", "error"),
            "transcript": raw.get("transcript", ""),
            "detected_language": raw.get("detected_language", ""),
            "pronunciation": raw.get("pronunciation"),
            "active_label": raw.get("active_label", ""),
            "provider_used": raw.get("provider_used", ""),
            "compliance_note": raw.get("compliance_note", ""),
            "hint": raw.get("hint", ""),
            "should_retry": bool(raw.get("should_retry", False)),
        }

    async def voice_speak(
        self,
        text: str,
        grammar_tip: str = "",
        priority: str = "normal",
    ) -> dict[str, Any]:
        req = SpeakRequest(
            session_id=self.session_id,
            cwd=self.cwd,
            text=text,
            grammar_tip=grammar_tip,
            priority=priority,
            claude_session_id=self._claude_session_id,
        )
        try:
            raw = await self._post_with_reregister(
                "/speak",
                req.model_dump(mode="json"),
                timeout=30.0,
                register_first=True,
            )
            return raw
        except Exception as exc:
            logger.error("voice_speak failed: %s", exc)
            return {"status": "error", "provider": "", "compliance_note": str(exc)}

    async def voice_status(self) -> dict[str, Any]:
        try:
            return await self._get_with_retry("/status", timeout=10.0)
        except Exception as exc:
            logger.error("voice_status failed: %s", exc)
            return {"status": "error", "error": str(exc)}

    async def voice_switch(self, target: str) -> dict[str, Any]:
        try:
            return await self._post_with_reregister(
                "/control/focus",
                {"target": target},
                timeout=10.0,
                register_first=True,
            )
        except Exception as exc:
            logger.error("voice_switch failed: %s", exc)
            return {"active_session_id": None, "active_label": "", "error": str(exc)}

    async def voice_end(self) -> dict[str, Any]:
        try:
            res = await self._post_with_reregister(
                f"/sessions/{self.session_id}/end",
                payload={},
                timeout=10.0,
                register_first=False,
            )
            with self._reg_lock:
                self._registered_token = None
                self._registered_base_url = None
                self._registered_enrolled = False
            return res
        except Exception as exc:
            logger.error("voice_end failed: %s", exc)
            return {"ok": False, "error": str(exc)}


mcp = FastMCP("codewhisper")
_bridge = BridgeClient()


def get_bridge() -> BridgeClient:
    """Return the active process-level BridgeClient instance."""
    return _bridge


def set_bridge(client: BridgeClient) -> None:
    """Replace the active process-level BridgeClient (primarily for tests)."""
    global _bridge
    _bridge = client


@mcp.tool()
async def voice_converse(
    say: str = "",
    grammar_tip: str = "",
    expect_reply: bool = True,
    language: str = "auto",
    coach_mode: bool = False,
    max_wait_sec: float | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Speak a concise response aloud and optionally listen for the user's next spoken turn.

    This is the primary single-tool voice conversation loop for CodeWhisper V2.
    - `say`: Spoken summary text (keep concise & conversational; full details stay in chat).
    - `grammar_tip`: Optional brief English phrasing/grammar tip spoken before `say` in coach mode.
    - `expect_reply`: When True, listens after speaking and returns the user's speech transcript.
    - `language`: Recognition language (`auto` for zh-CN/en-US bilingual, `en-US`, or `zh-CN`).
    - `coach_mode`: Enable en-US Pronunciation Assessment scores in the response.
    - `max_wait_sec`: Max seconds (defaults to `hub.default_park_lease_sec`, 180s; max 210s) to stay paused while unfocused/hidden/muted before closing cleanly.
    """
    return await _bridge.voice_converse(
        say=say,
        grammar_tip=grammar_tip,
        expect_reply=expect_reply,
        language=language,
        coach_mode=coach_mode,
        max_wait_sec=max_wait_sec,
        ctx=ctx,
    )


@mcp.tool()
async def voice_speak(
    text: str,
    grammar_tip: str = "",
    priority: str = "normal",
) -> dict[str, Any]:
    """Play a one-way spoken announcement without waiting for a user reply."""
    return await _bridge.voice_speak(text=text, grammar_tip=grammar_tip, priority=priority)


@mcp.tool()
async def voice_status() -> dict[str, Any]:
    """Return current Voice Hub status: active window, all registered VS Code sessions, mute/focus state, and Azure readiness."""
    return await _bridge.voice_status()


@mcp.tool()
async def voice_switch(target: str) -> dict[str, Any]:
    """Switch active voice focus to another VS Code window by workspace label or session ID."""
    return await _bridge.voice_switch(target=target)


@mcp.tool()
async def voice_end() -> dict[str, Any]:
    """Cleanly unregister this VS Code window from active voice mode."""
    return await _bridge.voice_end()


def _start_standby_registration_thread(
    bridge: BridgeClient,
    *,
    stop_event: threading.Event | None = None,
    unregistered_poll_sec: float = STANDBY_UNREGISTERED_POLL_SEC,
    registered_poll_sec: float = STANDBY_REGISTERED_POLL_SEC,
) -> tuple[threading.Thread, threading.Event]:
    """Start a background daemon thread that registers this MCP bridge as a standby session.

    Never writes to stdout, never blocks MCP stdio `initialize`, and never spawns a new Hub.
    """
    stop_ev = stop_event or threading.Event()

    def _loop() -> None:
        while not stop_ev.is_set():
            registered = bridge.try_register_standby_sync()
            interval = registered_poll_sec if registered else unregistered_poll_sec
            if stop_ev.wait(timeout=interval):
                break

    thread = threading.Thread(
        target=_loop,
        name="codewhisper-standby-register",
        daemon=True,
    )
    thread.start()
    return thread, stop_ev


def main() -> None:
    """Entrypoint for `codewhisper-mcp` stdio MCP server."""
    logger.info(
        "Starting CodeWhisper MCP bridge (session_id=%s, pid=%d, cwd=%s)",
        _bridge.session_id,
        _bridge.pid,
        _bridge.cwd,
    )
    stop_ev = threading.Event()
    _start_standby_registration_thread(_bridge, stop_event=stop_ev)

    def _on_exit() -> None:
        stop_ev.set()
        _bridge.unregister_best_effort_sync(timeout_sec=0.5)

    atexit.register(_on_exit)
    try:
        mcp.run(transport="stdio")
    finally:
        stop_ev.set()
        _bridge.unregister_best_effort_sync(timeout_sec=0.5)


if __name__ == "__main__":
    main()
