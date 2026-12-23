# CodeWhisper Voice (VS Code Companion)

Ultra-minimal, zero-dependency VS Code companion extension for CodeWhisper V2.

## What It Does

- **Single dynamic toggle button** (`$(mic)` / `$(unmute)` / `$(debug-pause)`) on Claude Code editor panel and sidebar title bars, with `Alt+Q` as the sole keyboard shortcut (zero extra title-bar buttons).
- **One-click voice start**: calls `POST /control/start-voice` on the local CodeWhisper Hub to inject `/voice` directly into the active Claude tab via its local messaging pipe (polling briefly while a brand-new tab finishes booting `claude.exe` / `codewhisper-mcp` so it starts in place without ever opening a duplicate tab); only opens a new prefilled Claude panel when no Claude tab is open yet.
- **Active-only Status Bar indicators & QuickPick voice selector**: shows the voice status indicator (`Speaking` / `Listening` / `Voice Paused` / `Voice Busy`) alongside a compact voice selector (`$(account) Ava`) on the right Status Bar **only** while an enrolled voice session is active or paused in the current workspace; both items stay completely hidden for standby (`enrolled_voice: false`) or idle sessions and when the Hub is offline. Clicking the voice selector (or running `CodeWhisper: Select Voice`) opens a native VS Code QuickPick list of your configured `voice_presets` (`POST /control/voice`) and persists the selection to `~/.codewhisper/config.json` with no Hub restart required.
- **Split-screen & multi-tab Follow-Focus**: reports exact VS Code window focus, visible Claude Code editor panels, and active Claude tab label to the local CodeWhisper Hub (`POST /control/vscode-focus`) so side-by-side code + Claude keeps listening while covered Claude tabs pause cleanly.
- **Overlay suppression**: tells the local Hub that the native VS Code companion is active so the legacy floating tkinter overlay stays hidden.

## Commands & Shortcuts

| Action | Shortcut / Trigger | Behavior |
| --- | --- | --- |
| Toggle Voice (`codewhisper.toggleVoice`) | `Alt+Q` | Interrupts active playback and switches straight to listening (`POST /control/interrupt`) while Claude is speaking, pauses active voice (up to 180s) while listening/busy, resumes paused voice, pulls focus to a parked session in this workspace, or starts `/voice` in one click via Hub (falling back to a prefilled Claude panel). |
| Select Voice (`codewhisper.selectVoice`) | Active-only Status Bar (`$(account) <Voice>`) or Command Palette | Opens a native VS Code QuickPick listing `azure.voice_presets` (marking the active voice with `$(check)`), hot-switches via `POST /control/voice` (`{"cycle": false, "preset_id": "...", "persist": true}`), persists to `~/.codewhisper/config.json`, and displays a brief Status Bar confirmation. |

## Offline Packaging

Package into a `.vsix` archive using Python's standard library (no npm / `vsce` required):

```bash
python scripts/package_vsix.py
```

The built archive is written to `dist/codewhisper-voice-<version>.vsix` and can be installed locally with:

```bash
code --install-extension dist/codewhisper-voice-0.2.5.vsix --force
```

## Tests

Run pure logic and localhost HTTP client tests using Node's built-in test runner:

```bash
node --test test/tab_state.test.js
```
