"""Localhost FastAPI Voice Hub server with strict Host/Origin/Bearer security and Windows mutex."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import hmac
import logging
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from codewhisper import __version__
from codewhisper.config import (
    CodeWhisperConfig,
    get_config_path,
    get_hub_info_path,
    load_config,
    write_hub_info,
    write_hub_token,
)
from codewhisper.hub.focus_watcher import FocusWatcher
from codewhisper.hub.overlay import VoiceHubOverlay
from codewhisper.hub.state_machine import VoiceHubEngine
from codewhisper.models import (
    ConverseRequest,
    ConverseResponse,
    HubStatusResponse,
    InterruptControlRequest,
    NotificationHookRequest,
    RegisterSessionRequest,
    SessionInfo,
    SpeakRequest,
    StartVoiceRequest,
    StopHookRequest,
    VoiceSwitchControlRequest,
    VSCodeFocusRequest,
)

logger = logging.getLogger(__name__)

HUB_MUTEX_NAME = r"Local\CodeWhisperVoiceHubMutex"
_ERROR_ALREADY_EXISTS = 183


def _resolve_hub_mutex_name() -> str:
    """Resolve the singleton Windows named mutex for the Voice Hub.

    - Default user installation (CODEWHISPER_HUB_MUTEX_NAME and CODEWHISPER_DATA_DIR unset)
      uses the exact global `HUB_MUTEX_NAME` to preserve singleton behavior.
    - Explicit `CODEWHISPER_HUB_MUTEX_NAME` overrides the mutex name directly.
    - Isolated/sandbox runs setting `CODEWHISPER_DATA_DIR` automatically scope the mutex
      with a short SHA-256 suffix so tests never collide with a live user Hub.
    """
    explicit = os.environ.get("CODEWHISPER_HUB_MUTEX_NAME", "").strip()
    if explicit:
        return explicit
    data_dir = os.environ.get("CODEWHISPER_DATA_DIR", "").strip()
    if data_dir:
        norm = os.path.normcase(os.path.abspath(os.path.expandvars(os.path.expanduser(data_dir))))
        suffix = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
        return f"{HUB_MUTEX_NAME}_{suffix}"
    return HUB_MUTEX_NAME


class MuteControlRequest(BaseModel):
    muted: bool | None = None


class FocusControlRequest(BaseModel):
    target: str


class FollowFocusControlRequest(BaseModel):
    enabled: bool


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _get_kernel32() -> ctypes.WinDLL:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel32.ReleaseMutex.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    return kernel32


class _WindowsNamedMutex:
    """Process-scoped Windows named mutex to enforce single-instance Voice Hub."""

    def __init__(self, name: str = HUB_MUTEX_NAME) -> None:
        self._name = name
        self._handle: int = 0
        self._owned: bool = False

    def acquire(self) -> bool:
        """Return True if this process owns the mutex; False if another Hub already holds it."""
        if os.name != "nt":
            self._owned = True
            return True
        kernel32 = _get_kernel32()
        handle = int(kernel32.CreateMutexW(None, True, self._name) or 0)
        err = ctypes.get_last_error()
        if not handle:
            logger.error("CreateMutexW failed with winerror=%s", err)
            return False
        if err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        self._owned = True
        return True

    def release(self) -> None:
        if os.name != "nt":
            self._owned = False
            return
        if not self._handle:
            self._owned = False
            return
        try:
            kernel32 = _get_kernel32()
            if self._owned:
                kernel32.ReleaseMutex(self._handle)
            kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        finally:
            self._handle = 0
            self._owned = False


def _build_allowed_hosts(port: int, *, allow_test_host: bool) -> frozenset[str]:
    hosts = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
    }
    if port == 80:
        hosts.update({"127.0.0.1", "localhost"})
    if allow_test_host:
        hosts.update({"testserver", f"testserver:{port}"})
    return frozenset(hosts)


def create_app(
    engine: VoiceHubEngine,
    bearer_token: str,
    port: int,
    *,
    allow_test_host: bool = False,
    focus_watcher: FocusWatcher | None = None,
    overlay: VoiceHubOverlay | None = None,
    enable_lifespan_tasks: bool = True,
    on_shutdown_request: Callable[[], None] | None = None,
) -> FastAPI:
    """Create the localhost-only FastAPI application for the Voice Hub."""
    allowed_hosts = _build_allowed_hosts(port, allow_test_host=allow_test_host)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        warmup_task: asyncio.Task[None] | None = None
        if enable_lifespan_tasks:
            if overlay is not None and overlay._loop is None:
                overlay._loop = asyncio.get_running_loop()
            engine.start_background_worker()
            warmup_task = asyncio.create_task(engine.warm_up(), name="codewhisper-azure-warmup")
            if focus_watcher is not None:
                focus_watcher.start()
            if overlay is not None:
                overlay.start()
        try:
            yield
        finally:
            if warmup_task is not None and not warmup_task.done():
                warmup_task.cancel()
                try:
                    await warmup_task
                except asyncio.CancelledError:
                    pass
            if overlay is not None:
                overlay.stop()
            if focus_watcher is not None:
                await focus_watcher.stop()
            await engine.shutdown()

    app = FastAPI(
        title="CodeWhisper Voice Hub",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.engine = engine

    @app.middleware("http")
    async def security_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # 1. Strict Host header validation (DNS rebinding guard)
        raw_host = (request.headers.get("host") or "").strip().lower()
        if raw_host not in allowed_hosts:
            return JSONResponse(
                status_code=403,
                content={"detail": "Forbidden host header"},
            )

        # 2. Reject any browser Origin header (CSRF / cross-origin guard)
        if "origin" in request.headers:
            return JSONResponse(
                status_code=403,
                content={"detail": "Origin header is not permitted"},
            )

        # 3. Require Bearer token on every endpoint except GET /health
        is_public_health = request.method == "GET" and request.url.path == "/health"
        if not is_public_health:
            auth_header = request.headers.get("authorization") or ""
            scheme, _, provided = auth_header.partition(" ")
            if (
                scheme.lower() != "bearer"
                or not provided
                or not hmac.compare_digest(provided.strip(), bearer_token)
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing bearer token"},
                )

        return await call_next(request)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/status", response_model=HubStatusResponse)
    async def status() -> HubStatusResponse:
        return engine.get_status()

    @app.post("/sessions/register", response_model=SessionInfo)
    async def register_session(req: RegisterSessionRequest) -> SessionInfo:
        return engine.register_session(req)

    @app.post("/sessions/{session_id}/end")
    async def end_session(session_id: str) -> dict[str, Any]:
        removed = engine.end_session(session_id)
        return {"status": "ended" if removed else "not_found", "session_id": session_id}

    @app.post("/converse", response_model=ConverseResponse)
    async def converse(req: ConverseRequest) -> ConverseResponse:
        return await engine.converse(req)

    @app.post("/speak", response_model=ConverseResponse)
    async def speak(req: SpeakRequest) -> ConverseResponse:
        return await engine.speak(req)

    @app.post("/hooks/stop")
    async def hook_stop(req: StopHookRequest) -> dict[str, Any]:
        return await engine.handle_stop_hook(req)

    @app.post("/hooks/notification")
    async def hook_notification(req: NotificationHookRequest) -> dict[str, Any]:
        return await engine.handle_notification_hook(req)

    @app.post("/control/mute")
    async def control_mute(req: MuteControlRequest | None = None) -> dict[str, Any]:
        target_muted = req.muted if req is not None else None
        new_state = engine.toggle_mute(target_muted)
        return {"muted": new_state}

    @app.post("/control/interrupt")
    async def control_interrupt(req: InterruptControlRequest | None = None) -> dict[str, Any]:
        target = None
        if req is not None:
            target = req.target if (req.target and req.target.strip()) else req.workspace_name
        return engine.interrupt_speaking(target)

    @app.post("/control/voice")
    async def control_voice(req: VoiceSwitchControlRequest | None = None) -> dict[str, Any]:
        effective = req if req is not None else VoiceSwitchControlRequest(cycle=True)
        try:
            return engine.set_or_cycle_voice(effective)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/control/focus")
    async def control_focus(req: FocusControlRequest) -> dict[str, Any]:
        target = engine.pin_session(req.target)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Session not found: {req.target}")
        return {
            "status": "focused",
            "focused": True,
            "active_session_id": target.session_id,
            "active_label": target.label,
            "pinned_session_id": engine.pinned_session_id,
            "session": target.model_dump(mode="json"),
        }

    @app.post("/control/vscode-focus")
    async def control_vscode_focus(req: VSCodeFocusRequest) -> dict[str, Any]:
        return engine.on_vscode_focus(req)

    @app.post("/control/follow-focus")
    async def control_follow_focus(req: FollowFocusControlRequest) -> dict[str, Any]:
        enabled = engine.set_follow_focus(req.enabled)
        return {"follow_focus": enabled}

    @app.post("/control/start-voice")
    async def control_start_voice(req: StartVoiceRequest) -> dict[str, Any]:
        return await engine.start_voice_in_session(req)

    @app.post("/control/shutdown")
    async def control_shutdown() -> dict[str, Any]:
        if on_shutdown_request is not None:
            on_shutdown_request()
        return {"status": "shutting_down"}

    return app


def _configure_stderr_logging() -> None:
    """Configure stderr-only logging (never print to stdout)."""
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("CODEWHISPER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )


def _cleanup_hub_info_if_owned(pid: int) -> None:
    info_path = get_hub_info_path()
    try:
        if info_path.exists():
            import json  # noqa: PLC0415

            data = json.loads(info_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("pid") == pid:
                info_path.unlink(missing_ok=True)
    except Exception:
        pass


def _validate_loopback_host(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if cleaned not in _LOOPBACK_HOSTS:
        raise argparse.ArgumentTypeError(
            f"Only loopback hosts ({', '.join(sorted(_LOOPBACK_HOSTS))}) are allowed, got: {value!r}"
        )
    return cleaned


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codewhisper-hub",
        description="Run the single-instance localhost CodeWhisper Voice Hub server.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override localhost port from configuration (1-65535).",
    )
    parser.add_argument(
        "--no-overlay",
        action="store_true",
        help="Disable the always-on-top tkinter overlay window.",
    )
    parser.add_argument(
        "--host",
        type=_validate_loopback_host,
        default=None,
        help="Loopback bind host (only '127.0.0.1' or 'localhost' permitted).",
    )
    return parser


def main(
    argv: list[str] | None = None,
    cfg: CodeWhisperConfig | None = None,
) -> int:
    """Entry point for the single-instance CodeWhisper Voice Hub process."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    _configure_stderr_logging()
    config = (cfg or load_config()).model_copy(deep=True)

    if args.port is not None:
        if not (1 <= args.port <= 65535):
            parser.error(f"--port must be between 1 and 65535, got {args.port}")
        config.hub.port = args.port
    if args.no_overlay:
        config.hub.enable_overlay = False
    if args.host is not None:
        config.hub.host = args.host

    raw_host = (config.hub.host or "127.0.0.1").strip().lower()
    if raw_host not in _LOOPBACK_HOSTS:
        parser.error(f"Only loopback hosts ({', '.join(sorted(_LOOPBACK_HOSTS))}) are allowed, got: {raw_host!r}")
    host = raw_host
    port = int(config.hub.port)

    mutex = _WindowsNamedMutex(_resolve_hub_mutex_name())
    if not mutex.acquire():
        logger.info("CodeWhisper Voice Hub is already running; exiting duplicate instance.")
        return 0

    my_pid = os.getpid()
    try:
        bearer_token = write_hub_token()
        engine = VoiceHubEngine(config, port=port, config_path=get_config_path())
        watcher = FocusWatcher(
            engine.on_focus_event,
            poll_ms=config.hub.focus_poll_ms,
            own_pid=my_pid,
        )

        uv_server: uvicorn.Server | None = None

        def _request_shutdown() -> None:
            if uv_server is not None:
                uv_server.should_exit = True

        # Attach overlay using a deferred loop lookup once uvicorn starts the loop
        overlay = VoiceHubOverlay(
            engine,
            focus_watcher=watcher,
            enabled=config.hub.enable_overlay,
        )

        app = create_app(
            engine,
            bearer_token=bearer_token,
            port=port,
            focus_watcher=watcher,
            overlay=overlay,
            enable_lifespan_tasks=True,
            on_shutdown_request=_request_shutdown,
        )

        write_hub_info(
            {
                "version": __version__,
                "pid": my_pid,
                "host": host,
                "port": port,
                "started_at": time.time(),
            }
        )

        uv_config = uvicorn.Config(
            app=app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        )
        uv_server = uvicorn.Server(uv_config)

        # Clean signal shutdown
        def _handle_signal(_signum: int, _frame: Any) -> None:
            _request_shutdown()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

        logger.info("Starting CodeWhisper Voice Hub on http://%s:%d (pid=%d)", host, port, my_pid)
        uv_server.run()
        return 0
    finally:
        _cleanup_hub_info_if_owned(my_pid)
        mutex.release()


if __name__ == "__main__":
    raise SystemExit(main())
