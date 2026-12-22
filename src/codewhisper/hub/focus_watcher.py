"""Windows foreground window tracking and VS Code workspace title parsing."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import re
from collections.abc import Awaitable, Callable

from codewhisper.models import FocusEvent

logger = logging.getLogger(__name__)

# Matches trailing " [Administrator]" or " (Administrator)" (case-insensitive)
_ADMIN_SUFFIX_RE = re.compile(r"\s*(?:\[Administrator\]|\(Administrator\))\s*$", re.IGNORECASE)

# Matches trailing VS Code product branding (" - Visual Studio Code" or " - Visual Studio Code - Insiders")
_VSCODE_BRAND_RE = re.compile(
    r"\s+-\s+Visual Studio Code(?:\s+-\s+Insiders)?\s*$",
    re.IGNORECASE,
)

# Matches remote context tags like " [SSH: my-host]", " [WSL: Ubuntu]", " [Dev Container: py]", " [Codespaces: ...]"
_REMOTE_SUFFIX_RE = re.compile(
    r"\s+\[(?:SSH|WSL|Dev Container|Codespaces|Tunnel|Remote)[^\]]*\]\s*$",
    re.IGNORECASE,
)

# Matches multi-root workspace suffix " (Workspace)"
_WORKSPACE_SUFFIX_RE = re.compile(r"\s+\(Workspace\)\s*$", re.IGNORECASE)

# Leading unsaved/dirty editor indicator ("● " or "* ")
_DIRTY_PREFIX_RE = re.compile(r"^[●*]\s+")

# Single-segment VS Code titles that do not correspond to an actual workspace folder
_NON_WORKSPACE_TITLES = frozenset(
    {
        "welcome",
        "settings",
        "extensions",
        "keyboard shortcuts",
        "release notes",
        "get started",
        "walkthrough",
    }
)
_UNTITLED_RE = re.compile(r"^untitled(?:-\d+)?$", re.IGNORECASE)


def parse_vscode_title(title: str) -> tuple[bool, str]:
    """Parse a Windows title bar string into `(is_vscode, workspace_name)`.

    Examples:
      - `"server.py - CodeWhisper - Visual Studio Code"` -> `(True, "CodeWhisper")`
      - `"● edge-story-reader.md - F - Visual Studio Code [Administrator]"` -> `(True, "F")`
      - `"app.py - MyRepo [SSH: devbox] - Visual Studio Code - Insiders"` -> `(True, "MyRepo")`
      - `"MyProject (Workspace) - Visual Studio Code"` -> `(True, "MyProject")`
      - `"Welcome - Visual Studio Code"` -> `(True, "")`
      - `"Untitled-1 - Visual Studio Code"` -> `(True, "")`
      - `"Microsoft Edge"` -> `(False, "")`
    """
    if not title or not title.strip():
        return False, ""

    cleaned = title.strip()

    # 1. Strip optional trailing Administrator marker before checking VS Code brand
    cleaned = _ADMIN_SUFFIX_RE.sub("", cleaned).strip()

    # 2. Check for VS Code suffix
    if not _VSCODE_BRAND_RE.search(cleaned):
        return False, ""
    cleaned = _VSCODE_BRAND_RE.sub("", cleaned).strip()

    # 3. Strip leading dirty editor markers ("● ", "* ")
    cleaned = _DIRTY_PREFIX_RE.sub("", cleaned).strip()

    # 4. Strip remote suffix if it was outside or trailing on the workspace name
    cleaned = _REMOTE_SUFFIX_RE.sub("", cleaned).strip()

    # 5. Strip multi-root "(Workspace)" suffix if trailing on whole title
    cleaned = _WORKSPACE_SUFFIX_RE.sub("", cleaned).strip()

    if not cleaned:
        return True, ""

    # 6. Split remaining segments on " - "
    segments = [seg.strip() for seg in cleaned.split(" - ") if seg.strip()]
    if not segments:
        return True, ""

    if len(segments) == 1:
        candidate = _REMOTE_SUFFIX_RE.sub("", segments[0]).strip()
        candidate = _WORKSPACE_SUFFIX_RE.sub("", candidate).strip()
        lower = candidate.lower()
        if not candidate or lower in _NON_WORKSPACE_TITLES or _UNTITLED_RE.match(candidate):
            return True, ""
        return True, candidate

    # >= 2 segments: workspace folder name is the last segment
    workspace = segments[-1]
    workspace = _REMOTE_SUFFIX_RE.sub("", workspace).strip()
    workspace = _WORKSPACE_SUFFIX_RE.sub("", workspace).strip()
    lower = workspace.lower()
    if not workspace or lower in _NON_WORKSPACE_TITLES or _UNTITLED_RE.match(workspace):
        return True, ""
    return True, workspace


def get_foreground_window_info(
    overlay_hwnds: set[int] | None = None,
    own_pid: int | None = None,
) -> FocusEvent:
    """Query the current Windows foreground window using ctypes user32.

    Marks `is_overlay=True` when the foreground window belongs to our own overlay
    HWND or PID so clicking Hub controls never triggers non-VS-Code auto-pause.
    Returns an empty `FocusEvent()` on non-Windows platforms or API failures.
    """
    if os.name != "nt":
        return FocusEvent()

    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd == 0:
            return FocusEvent()

        pid_val = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)

        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value or ""

        is_overlay = bool(
            (overlay_hwnds and hwnd in overlay_hwnds)
            or (own_pid is not None and pid == own_pid)
        )
        is_vscode, workspace_name = parse_vscode_title(title)
        return FocusEvent(
            hwnd=hwnd,
            pid=pid,
            title=title,
            is_vscode=is_vscode,
            workspace_name=workspace_name,
            is_overlay=is_overlay,
        )
    except Exception as exc:
        logger.debug("Foreground window query failed: %s", exc)
        return FocusEvent()


FocusCallback = Callable[[FocusEvent], Awaitable[None] | None]


class FocusWatcher:
    """Async background poller that emits `FocusEvent` whenever foreground focus changes."""

    def __init__(
        self,
        callback: FocusCallback,
        *,
        poll_ms: int = 120,
        overlay_hwnds: set[int] | None = None,
        own_pid: int | None = None,
        query_fn: Callable[[set[int] | None, int | None], FocusEvent] | None = None,
    ) -> None:
        self._callback = callback
        self._poll_sec = max(0.03, float(poll_ms) / 1000.0)
        self._overlay_hwnds: set[int] = set(overlay_hwnds) if overlay_hwnds else set()
        self._own_pid: int = own_pid if own_pid is not None else os.getpid()
        self._query_fn = query_fn or get_foreground_window_info
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_key: tuple[int, str, bool, str, bool] | None = None

    def register_overlay_hwnd(self, hwnd: int) -> None:
        """Register an overlay window handle so focusing it never triggers non-VS-Code pause."""
        if hwnd:
            self._overlay_hwnds.add(int(hwnd))

    def unregister_overlay_hwnd(self, hwnd: int) -> None:
        self._overlay_hwnds.discard(int(hwnd))

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="codewhisper-focus-watcher")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def poll_once(self) -> FocusEvent | None:
        """Execute a single poll tick; invoke callback if focus changed meaningfully."""
        event = self._query_fn(self._overlay_hwnds, self._own_pid)
        key = (
            event.hwnd,
            event.title,
            event.is_vscode,
            event.workspace_name,
            event.is_overlay,
        )
        if key == self._last_key:
            return None
        self._last_key = key

        result = self._callback(event)
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            await result
        return event

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("FocusWatcher poll error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_sec)
            except asyncio.TimeoutError:
                continue
