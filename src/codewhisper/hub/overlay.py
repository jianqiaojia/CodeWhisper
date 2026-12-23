"""Minimal always-on-top tkinter floating status overlay for the Voice Hub."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import threading
from typing import TYPE_CHECKING, Any

from codewhisper.models import HubStatusResponse, SessionState

if TYPE_CHECKING:
    from codewhisper.hub.focus_watcher import FocusWatcher
    from codewhisper.hub.state_machine import VoiceHubEngine

logger = logging.getLogger(__name__)


def _resolve_root_hwnd(widget: Any) -> int:
    """Resolve the top-level Win32 HWND for a tkinter root window."""
    try:
        hwnd = int(widget.winfo_id())
        if os.name == "nt" and hwnd:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetParent.argtypes = [ctypes.c_void_p]
            user32.GetParent.restype = ctypes.c_void_p
            parent = int(user32.GetParent(hwnd) or 0)
            return parent or hwnd
        return hwnd
    except Exception:
        return 0


class VoiceHubOverlay:
    """Lightweight floating status bar running cleanly in a background daemon thread.

    Thread-safety model:
      - The asyncio loop thread snapshots `engine.get_status()` into an immutable
        `HubStatusResponse` under `self._snapshot_lock` whenever state changes (and
        via a lightweight periodic refresh task if active).
      - The tkinter thread reads ONLY `self._latest_status` under `self._snapshot_lock`
        and dispatches all mutations back to the asyncio loop via `_dispatch_to_loop`.
      - `stop()` sets `self._stop_event` and joins briefly; it NEVER invokes `root.after`
        from a non-Tk thread.

    Gracefully becomes a no-op when `enable_overlay=False`, `CODEWHISPER_NO_OVERLAY=1`,
    or `tkinter` cannot initialize a display.
    """

    def __init__(
        self,
        engine: VoiceHubEngine,
        *,
        focus_watcher: FocusWatcher | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        enabled: bool = True,
    ) -> None:
        self._engine = engine
        self._focus_watcher = focus_watcher
        self._loop = loop
        self._enabled = enabled and os.environ.get("CODEWHISPER_NO_OVERLAY", "") != "1"
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._root: Any = None
        self._hwnd: int = 0
        self._hidden_by_companion: bool = False
        self._pills_signature: tuple[tuple[str, str, bool, bool, str], ...] = ()
        self._snapshot_lock = threading.Lock()
        self._latest_status: HubStatusResponse | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def _on_status_change(self, snapshot: HubStatusResponse) -> None:
        """Store an immutable status snapshot produced on the asyncio loop thread."""
        with self._snapshot_lock:
            self._latest_status = snapshot

    def refresh_snapshot(self) -> None:
        """Capture a fresh status snapshot on the asyncio loop thread."""
        self._on_status_change(self._engine.get_status())

    def _get_latest_status(self) -> HubStatusResponse | None:
        with self._snapshot_lock:
            return self._latest_status

    async def _periodic_snapshot_loop(self) -> None:
        while not self._stop_event.is_set():
            self.refresh_snapshot()
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                return

    def start(self) -> None:
        if not self._enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

        # Seed initial snapshot and subscribe on the asyncio loop thread
        self.refresh_snapshot()
        self._engine.add_status_listener(self._on_status_change)
        if self._loop is not None and self._loop.is_running():
            try:
                self._refresh_task = self._loop.create_task(
                    self._periodic_snapshot_loop(),
                    name="codewhisper-overlay-snapshot",
                )
            except Exception as exc:
                logger.debug("Overlay periodic snapshot task not started: %s", exc)

        self._thread = threading.Thread(
            target=self._run_tk_thread,
            name="codewhisper-overlay",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._engine.remove_status_listener(self._on_status_change)

        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = None

        if self._focus_watcher is not None and self._hwnd:
            self._dispatch_to_loop(self._focus_watcher.unregister_overlay_hwnd, self._hwnd)

        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._thread = None

    def _dispatch_to_loop(self, fn: Any, *args: Any) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(fn, *args)
                return
            except Exception as exc:
                logger.debug("Overlay dispatch to loop failed: %s", exc)
        try:
            fn(*args)
        except Exception as exc:
            logger.debug("Overlay direct dispatch failed: %s", exc)

    def _toggle_follow_focus(self) -> None:
        status = self._get_latest_status()
        current = status.follow_focus if status is not None else True
        self._dispatch_to_loop(self._engine.set_follow_focus, not current)

    @staticmethod
    def _enrolled_sessions(status: HubStatusResponse) -> list[Any]:
        """Return only voice-enrolled sessions so standby tabs do not clutter the overlay."""
        return [s for s in status.sessions if s.enrolled_voice]

    @classmethod
    def _build_pills_signature(
        cls,
        status: HubStatusResponse,
    ) -> tuple[tuple[str, str, bool, bool, str], ...]:
        return tuple(
            (
                s.session_id,
                s.label,
                s.session_id == status.active_session_id,
                s.session_id == status.pinned_session_id,
                s.state.value,
            )
            for s in cls._enrolled_sessions(status)
        )

    @staticmethod
    def _format_status_text(status: HubStatusResponse) -> str:
        active_sess = next(
            (s for s in status.sessions if s.enrolled_voice and s.session_id == status.active_session_id),
            None,
        )
        if status.muted:
            return "[Muted]"
        if status.paused_non_vscode:
            return "[Paused: non-VS Code]"
        if status.paused_hidden_claude:
            return "[Paused: Claude hidden]"
        if active_sess is not None:
            return f"[Active: {active_sess.label} ({active_sess.state.value})]"
        return "[Active: none (idle)]"

    @classmethod
    def _should_hide_overlay(cls, status: HubStatusResponse | None) -> bool:
        """Hide legacy tkinter overlay whenever companion is active OR no enrolled voice session is active."""
        if status is None:
            return True
        if status.overlay_suppressed:
            return True
        return not any(
            s.enrolled_voice and s.state != SessionState.IDLE
            for s in status.sessions
        )

    def _sync_companion_visibility(self, root: Any, should_hide: bool) -> None:
        """Toggle tkinter root visibility strictly on the Tk thread."""
        if should_hide and not self._hidden_by_companion:
            root.withdraw()
            self._hidden_by_companion = True
        elif not should_hide and self._hidden_by_companion:
            root.deiconify()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            self._hidden_by_companion = False

    def _run_tk_thread(self) -> None:
        try:
            import tkinter as tk  # noqa: PLC0415
        except Exception as exc:
            logger.info("tkinter unavailable (%s); VoiceHubOverlay disabled", exc)
            return

        try:
            root = tk.Tk()
        except Exception as exc:
            logger.info("tkinter display unavailable (%s); VoiceHubOverlay disabled", exc)
            return

        self._root = root
        root.title("CodeWhisper Voice Hub")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.92)
        except Exception:
            pass

        initial = self._get_latest_status()
        if self._should_hide_overlay(initial):
            root.withdraw()
            self._hidden_by_companion = True

        bg = "#1e1e2e"
        fg = "#cdd6f4"
        accent = "#89b4fa"
        muted_bg = "#f38ba8"
        pill_bg = "#313244"
        active_pill_bg = "#45475a"

        root.configure(bg=bg)

        container = tk.Frame(root, bg=bg, padx=8, pady=4, highlightthickness=1, highlightbackground="#45475a")
        container.pack(fill="both", expand=True)

        # Allow dragging the frameless status bar smoothly
        drag_pos = {"x": 0, "y": 0}

        def _start_drag(event: Any) -> None:
            drag_pos["x"] = event.x
            drag_pos["y"] = event.y

        def _on_drag(event: Any) -> None:
            nx = root.winfo_x() + (event.x - drag_pos["x"])
            ny = root.winfo_y() + (event.y - drag_pos["y"])
            root.geometry(f"+{nx}+{ny}")

        status_var = tk.StringVar(value="[Active: none (idle)]")
        status_label = tk.Label(
            container,
            textvariable=status_var,
            bg=bg,
            fg=fg,
            font=("Segoe UI", 9, "bold"),
            cursor="fleur",
        )
        status_label.pack(side="left", padx=(0, 8))
        status_label.bind("<ButtonPress-1>", _start_drag)
        status_label.bind("<B1-Motion>", _on_drag)

        waiting_var = tk.StringVar(value="")
        waiting_label = tk.Label(
            container,
            textvariable=waiting_var,
            bg=bg,
            fg="#f9e2af",
            font=("Segoe UI", 9),
        )
        waiting_label.pack(side="left", padx=(0, 8))

        mute_btn = tk.Button(
            container,
            text="Mute",
            bg=pill_bg,
            fg=fg,
            activebackground=active_pill_bg,
            activeforeground=fg,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
            command=lambda: self._dispatch_to_loop(self._engine.toggle_mute),
        )
        mute_btn.pack(side="left", padx=2)

        follow_btn = tk.Button(
            container,
            text="Follow",
            bg=accent,
            fg="#11111b",
            activebackground=accent,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
            command=self._toggle_follow_focus,
        )
        follow_btn.pack(side="left", padx=2)

        pills_frame = tk.Frame(container, bg=bg)
        pills_frame.pack(side="left", padx=(6, 0))

        # Position near top-right of screen
        root.update_idletasks()
        try:
            screen_w = root.winfo_screenwidth()
            root.geometry(f"+{max(20, screen_w - 540)}+14")
        except Exception:
            pass

        self._hwnd = _resolve_root_hwnd(root)
        if self._focus_watcher is not None and self._hwnd:
            self._dispatch_to_loop(self._focus_watcher.register_overlay_hwnd, self._hwnd)

        def _refresh() -> None:
            if self._stop_event.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return

            try:
                status = self._get_latest_status()
                if status is not None:
                    self._sync_companion_visibility(root, self._should_hide_overlay(status))
                    status_var.set(self._format_status_text(status))

                    enrolled = self._enrolled_sessions(status)
                    parked_labels = [
                        s.label
                        for s in enrolled
                        if s.state == SessionState.PARKED and s.session_id != status.active_session_id
                    ]
                    waiting_var.set(f"| Waiting: {', '.join(parked_labels)}" if parked_labels else "")

                    if status.muted:
                        mute_btn.configure(text="Unmute", bg=muted_bg, fg="#11111b")
                    else:
                        mute_btn.configure(text="Mute", bg=pill_bg, fg=fg)

                    if status.follow_focus:
                        follow_btn.configure(text="Follow: ON", bg=accent, fg="#11111b")
                    else:
                        follow_btn.configure(text="Follow: OFF", bg=pill_bg, fg=fg)

                    sig = self._build_pills_signature(status)
                    if sig != self._pills_signature:
                        self._pills_signature = sig
                        for child in pills_frame.winfo_children():
                            child.destroy()
                        for sess in enrolled:
                            is_active = sess.session_id == status.active_session_id
                            is_pinned = sess.session_id == status.pinned_session_id
                            pill_text = f"*{sess.label}" if is_pinned else sess.label
                            btn = tk.Button(
                                pills_frame,
                                text=pill_text,
                                bg=accent if is_active else pill_bg,
                                fg="#11111b" if is_active else fg,
                                relief="flat",
                                font=("Segoe UI", 8, "bold" if is_active else "normal"),
                                padx=6,
                                pady=1,
                                command=lambda sid=sess.session_id: self._dispatch_to_loop(
                                    self._engine.pin_session, sid
                                ),
                            )
                            btn.pack(side="left", padx=2)
            except Exception as exc:
                logger.debug("Overlay refresh error: %s", exc)

            root.after(100, _refresh)

        root.after(0, _refresh)
        try:
            root.mainloop()
        except Exception as exc:
            logger.debug("Overlay mainloop exited: %s", exc)
        finally:
            if self._focus_watcher is not None and self._hwnd:
                self._dispatch_to_loop(self._focus_watcher.unregister_overlay_hwnd, self._hwnd)
            self._hidden_by_companion = False
            self._root = None
            self._hwnd = 0
