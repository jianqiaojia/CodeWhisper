# CodeWhisper Voice (VS Code Companion)

Ultra-minimal, zero-dependency VS Code companion extension for CodeWhisper V2.

## What It Does

- **Single dynamic toggle button** (`$(mic)` / `$(unmute)` / `$(debug-pause)`) on Claude Code editor panel and sidebar title bars, plus left-hand 2-key shortcuts `Alt+Q` (toggle/interrupt) and `Alt+W` (quick voice preset switch, zero extra title-bar buttons).
- **One-click voice start**: calls `POST /control/start-voice` on the local CodeWhisper Hub to inject `/voice` directly into the active Claude tab via its local messaging pipe; if the Hub is offline or no live pipe is registered yet, opens a Claude editor panel prefilled with `/voice` (with automatic clipboard fallback).
- **Instant `Alt+W` voice preset cycling**: calls `POST /control/voice` (`{"cycle": true, "persist": true}`) to hot-swap between your configured HD voice presets (default: Ava `en-US` HD V3 -> Xiaochen `zh-CN` HD V3 -> Meera `en-IN` HD V3) with a brief Status Bar confirmation and no Hub restart required.
- **Active-only Status Bar indicator**: visible on the right Status Bar only while an enrolled voice session in the current workspace is speaking, listening, busy, or paused; stays hidden for standby (`enrolled_voice: false`) or idle sessions and when the Hub is offline.
- **Split-screen & multi-tab Follow-Focus**: reports exact VS Code window focus, visible Claude Code editor panels, and active Claude tab label to the local CodeWhisper Hub (`POST /control/vscode-focus`) so side-by-side code + Claude keeps listening while covered Claude tabs pause cleanly.
- **Overlay suppression**: tells the local Hub that the native VS Code companion is active so the legacy floating tkinter overlay stays hidden.

## Commands & Shortcuts

| Action | Shortcut | Behavior |
| --- | --- | --- |
| Toggle Voice (`codewhisper.toggleVoice`) | `Alt+Q` | Interrupts active playback and switches straight to listening (`POST /control/interrupt`) while Claude is speaking, pauses active voice (up to 180s) while listening/busy, resumes paused voice, pulls focus to a parked session in this workspace, or starts `/voice` in one click via Hub (falling back to a prefilled Claude panel). |
| Switch Voice Preset (`codewhisper.cycleVoice`) | `Alt+W` | Hot-cycles through `azure.voice_presets` via `POST /control/voice` (`{"cycle": true, "persist": true}`), persists the selection to `~/.codewhisper/config.json`, and displays a 3.5s Status Bar toast (`$(account) Voice: <label>`). |

## Offline Packaging

Package into a `.vsix` archive using Python's standard library (no npm / `vsce` required):

```bash
python scripts/package_vsix.py
```

The built archive is written to `dist/codewhisper-voice-<version>.vsix` and can be installed locally with:

```bash
code --install-extension dist/codewhisper-voice-0.2.3.vsix --force
```

## Tests

Run pure logic and localhost HTTP client tests using Node's built-in test runner:

```bash
node --test test/tab_state.test.js
```
