# CodeWhisper Voice (VS Code Companion)

Ultra-minimal, zero-dependency VS Code companion extension for CodeWhisper V2.

## What It Does

- **Single dynamic toggle button** (`$(mic)` / `$(unmute)` / `$(debug-pause)`) on Claude Code editor panel and sidebar title bars, plus `Ctrl+Alt+V` (`Cmd+Alt+V` on macOS).
- **Active-only Status Bar indicator**: visible on the right Status Bar only while a voice session in the current workspace is speaking, listening, busy, or paused; hidden whenever idle or when the Hub is offline.
- **Split-screen & multi-tab Follow-Focus**: reports exact VS Code window focus, visible Claude Code editor panels, and active Claude tab label to the local CodeWhisper Hub (`POST /control/vscode-focus`) so side-by-side code + Claude keeps listening while covered Claude tabs pause cleanly.
- **Overlay suppression**: tells the local Hub that the native VS Code companion is active so the legacy floating tkinter overlay stays hidden.

## Commands & Shortcuts

| Action | Shortcut | Behavior |
| --- | --- | --- |
| Toggle Voice (`codewhisper.toggleVoice`) | `Ctrl+Alt+V` / `Cmd+Alt+V` | Pauses active voice (up to 180s), resumes paused voice, pulls focus to a parked session in this workspace, or starts `/voice`. |

## Offline Packaging

Package into a `.vsix` archive using Python's standard library (no npm / `vsce` required):

```bash
python scripts/package_vsix.py
```

The built archive is written to `dist/codewhisper-voice-<version>.vsix` and can be installed locally with:

```bash
code --install-extension dist/codewhisper-voice-0.2.0.vsix --force
```

## Tests

Run pure logic and localhost HTTP client tests using Node's built-in test runner:

```bash
node --test test/tab_state.test.js
```
