"""Unit tests for VS Code title parsing and FocusWatcher polling."""

from __future__ import annotations

import pytest

from codewhisper.hub.focus_watcher import FocusWatcher, parse_vscode_title
from codewhisper.models import FocusEvent


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("server.py - CodeWhisper - Visual Studio Code", (True, "CodeWhisper")),
        ("edge-story-reader.md - F - Visual Studio Code", (True, "F")),
        ("CUA - F - Visual Studio Code", (True, "F")),
        ("● server.py - CodeWhisper - Visual Studio Code", (True, "CodeWhisper")),
        ("* notes.md - F - Visual Studio Code", (True, "F")),
        ("CodeWhisper - Visual Studio Code", (True, "CodeWhisper")),
        ("CodeWhisper (Workspace) - Visual Studio Code", (True, "CodeWhisper")),
        ("main.py - CodeWhisper (Workspace) - Visual Studio Code", (True, "CodeWhisper")),
        ("app.py - MyRepo [SSH: devbox-01] - Visual Studio Code", (True, "MyRepo")),
        ("app.py - MyRepo [WSL: Ubuntu] - Visual Studio Code", (True, "MyRepo")),
        ("app.py - MyRepo [Dev Container: Python 3.12] - Visual Studio Code", (True, "MyRepo")),
        ("app.py - MyRepo [Codespaces: shiny-space] - Visual Studio Code", (True, "MyRepo")),
        ("server.py - CodeWhisper - Visual Studio Code - Insiders", (True, "CodeWhisper")),
        ("server.py - CodeWhisper - Visual Studio Code [Administrator]", (True, "CodeWhisper")),
        ("server.py - CodeWhisper - Visual Studio Code (Administrator)", (True, "CodeWhisper")),
        (
            "● file.py - MyRepo (Workspace) [SSH: host] - Visual Studio Code - Insiders [Administrator]",
            (True, "MyRepo"),
        ),
        ("Welcome - Visual Studio Code", (True, "")),
        ("Settings - Visual Studio Code", (True, "")),
        ("Untitled-1 - Visual Studio Code", (True, "")),
        ("● Untitled-2 - Visual Studio Code", (True, "")),
        ("Visual Studio Code", (False, "")),
        ("Microsoft Edge", (False, "")),
        ("Windows PowerShell", (False, "")),
        ("", (False, "")),
    ],
)
def test_parse_vscode_title(title: str, expected: tuple[bool, str]) -> None:
    assert parse_vscode_title(title) == expected


@pytest.mark.asyncio
async def test_focus_watcher_emits_only_on_meaningful_change() -> None:
    events = [
        FocusEvent(hwnd=1, pid=100, title="a.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper"),
        FocusEvent(hwnd=1, pid=100, title="a.py - CodeWhisper - Visual Studio Code", is_vscode=True, workspace_name="CodeWhisper"),
        FocusEvent(hwnd=2, pid=200, title="Microsoft Edge", is_vscode=False, workspace_name=""),
        FocusEvent(hwnd=3, pid=999, title="CodeWhisper Voice Hub", is_vscode=False, workspace_name="", is_overlay=True),
    ]
    idx = 0

    def fake_query(overlay_hwnds: set[int] | None, own_pid: int | None) -> FocusEvent:
        nonlocal idx
        ev = events[min(idx, len(events) - 1)]
        idx += 1
        if overlay_hwnds and ev.hwnd in overlay_hwnds:
            return ev.model_copy(update={"is_overlay": True})
        return ev

    seen: list[FocusEvent] = []

    async def on_change(ev: FocusEvent) -> None:
        seen.append(ev)

    watcher = FocusWatcher(on_change, poll_ms=50, own_pid=999, query_fn=fake_query)
    watcher.register_overlay_hwnd(3)

    assert await watcher.poll_once() is not None
    assert await watcher.poll_once() is None  # duplicate skipped
    assert await watcher.poll_once() is not None
    assert await watcher.poll_once() is not None

    assert len(seen) == 3
    assert seen[0].workspace_name == "CodeWhisper"
    assert seen[1].is_vscode is False
    assert seen[2].is_overlay is True
