# CodeWhisper V2

Single-Hub multi-window voice companion for VS Code Claude Code — combining Follow-Focus automatic window switching, 3-state lossless interruption, Azure AI Speech F0 (Neural TTS + bilingual STT + Pronunciation Assessment), English grammar coaching, spoken-summary dual-track output, and non-blocking Stop/Notification hooks.

专为多窗口 VS Code Claude Code 打造的单 Hub 语音协作伴侣：支持窗口焦点自动切换（Follow-Focus）、三态无损打断、Azure AI Speech F0（神经语音合成 / 中英双语识别 / 英语发音评测）、英语口语语法教练、精简口语播报双轨输出与零阻塞 Hook 兜底。

---

## Architecture / 架构概览

```text
+--------------------+    +--------------------+    +--------------------+
| VS Code Window A   |    | VS Code Window B   |    | VS Code Window C   |
| (Claude Code)      |    | (Claude Code)      |    | (Claude Code)      |
|  - MCP stdio bridge|    |  - MCP stdio bridge|    |  - MCP stdio bridge|
|  - Stop/Notify Hook|    |  - Stop/Notify Hook|    |  - Stop/Notify Hook|
+---------+----------+    +---------+----------+    +---------+----------+
          |                         |                         |
          +------------+------------+------------+------------+
                       | localhost HTTP (127.0.0.1 + Bearer token)
                       v
        +----------------------------------------------+
        |       CodeWhisper Voice Hub (Single PID)     |
        |----------------------------------------------|
        | - Named-Mutex Auto-Launch (no multi-spawn)   |
        | - Win32 Follow-Focus Watcher (120ms poll)    |
        | - Multi-Window State Machine & Interruption  |
        | - Floating Overlay HUD (Always-on-top, Pin)  |
        | - SFI Workspace Compliance Guard (Default    |
        |   Deny + Corp Path & Git Remote Blocking)    |
        | - Spoken Summarizer (local Agent Maestro)    |
        +----------------------+-----------------------+
                               |
                +--------------+--------------+
                |                             |
                v                             v
    +-----------------------+     +------------------------+
    | Azure AI Speech F0    |     | Local Fallback         |
    | (Allowlisted Personal |     | (Corporate / Unlisted  |
    |  Workspaces Only)     |     |  Workspaces - Offline) |
    | - Neural TTS (PCM)    |     | - pyttsx3 local TTS    |
    | - Bilingual STT       |     | - Zero external audio  |
    | - Pronunciation Score |     |   upload               |
    +-----------+-----------+     +-----------+------------+
                |                             |
                +--------------+--------------+
                               |
                               v
        +----------------------------------------------+
        | PCM-Owned Audio I/O (sounddevice, 16kHz PCM) |
        | - <50ms Chunked Playback Interruption        |
        | - RMS Energy VAD + Pre-roll Capture          |
        | - Automatic PortAudio Recovery on RDP Reset  |
        +----------------------------------------------+
```

---

## Quickstart / 快速开始

### 1. Install into a Python 3.11–3.13 virtual environment

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
```

### 2. Configure `~/.codewhisper/config.json`

Copy `config.example.json` to `~/.codewhisper/config.json` and fill in your personal Azure Speech F0 settings and `compliance.personal_azure_allowed_paths`.

- Secrets and subscription IDs stay strictly in `~/.codewhisper/config.json` (never committed to git).
- At Hub startup, Azure keys are fetched asynchronously via your isolated `AZURE_CONFIG_DIR` (or `AZURE_SPEECH_KEY` env var), kept strictly in memory, and exchanged for short-lived 10-minute STS tokens refreshed every 8 minutes.

### 3. Wire into Claude Code (MCP + Hooks + Permissions)

Preview changes first, then apply (creates timestamped `.bak` backups automatically):

```bash
codewhisper install-claude --dry-run
codewhisper install-claude
```

This safely merges:
- `~/.claude.json` -> `mcpServers.codewhisper` (`codewhisper-mcp` stdio bridge)
- `~/.claude/settings.json` -> `MCP_TOOL_TIMEOUT=300000` (300s ceiling for the unified 180s pause lease), `mcp__codewhisper__*` permissions, and `Stop` / `Notification` hooks (`codewhisper-hook stop` / `codewhisper-hook notify`)

### 4. Install the VS Code Companion Extension (offline `.vsix`)

Build and install the zero-dependency companion extension (`vscode-extension/` — no npm or `vsce` needed):

```bash
python vscode-extension/scripts/package_vsix.py
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.0.vsix --force
```

### 5. Verify your environment

```bash
codewhisper doctor
codewhisper test-speech --cwd /path/to/allowed/workspace
codewhisper test-speech --cwd /path/to/allowed/workspace --coach
```

---

## `/voice` Workflow & MCP Tools / 语音对话工作流

Start voice mode in any VS Code Claude Code window via your `/voice` prompt or by calling `voice_converse`:

| MCP Tool | Purpose / 用途 |
|----------|----------------|
| `voice_converse(say, grammar_tip, expect_reply, language, coach_mode, max_wait_sec)` | Primary single-tool turn loop: speaks a concise summary (and optional English tip), then listens and returns structured transcript + optional pronunciation scores. |
| `voice_speak(text, grammar_tip, priority)` | One-way spoken announcement without opening the microphone. |
| `voice_status()` | Inspect active window, registered VS Code sessions, mute/focus state, and Azure readiness. |
| `voice_switch(target)` | Pin or switch active voice focus to another window by workspace label or session ID. |
| `voice_end()` | Cleanly unregister the current window from active voice mode. |

### Dual-Track Spoken Summary + English Coaching

- **Chat track:** Claude keeps full code blocks, file paths, and detailed analysis in chat.
- **Voice track:** Claude passes a short, natural spoken summary in `say`. When Stop hooks catch a long non-voice response on a voice-enrolled session, the Hub summarizes it via local Agent Maestro (`http://127.0.0.1:23333/api/anthropic`) before speaking.
- **Coach mode (`coach_mode=True`):** Uses `en-US` Pronunciation Assessment (accuracy, fluency, completeness, prosody, and flagged words) and speaks a brief `grammar_tip` when phrasing can be improved.

---

## Multi-Window Follow-Focus & 3-State Interruption / 多窗口焦点跟随与三态打断

CodeWhisper runs **one** local Voice Hub shared by all VS Code windows. A single named Windows mutex (`Local\CodeWhisperVoiceHubLaunchMutex`) prevents simultaneous bridge processes from spawning duplicate Hubs.

When you click from Window A to Window B, the Focus Watcher transitions Window A cleanly without losing context:

| Window A State at Switch | Interruption Behavior / 切换行为 |
|--------------------------|----------------------------------|
| `SPEAKING` (playing TTS) | Stops chunked PCM playback within `<50ms`, saves `interrupted_say`, and parks Window A (`PARKED`) so nothing is lost when you switch back. |
| `LISTENING` (mic active) | Aborts capture cleanly, discards partial audio immediately, and parks Window A without sending a broken turn. |
| `BUSY` (Claude thinking) | Claude keeps running in the background. When Window A finishes while unfocused, its notice queues gracefully instead of interrupting Window B. |

Additional multi-window safeguards:
- Parses dirty (`● `), multi-root (` (Workspace)`), Remote (` [SSH: ...]`, ` [WSL: ...]`), Insiders, and `[Administrator]` VS Code window titles.
- Disambiguates multiple tabs sharing the same folder via `Folder#1` / `Folder#2` labels, per-bridge `session_id`, and companion/overlay Pin control.
- **Unified 3-minute pause-on-interrupt (`hub.default_park_lease_sec: 180.0`):** Switching tabs/windows, losing VS Code focus, covering the Claude panel, or toggling manual pause (`🎙` / `Ctrl+Alt+V`) all park cleanly for up to 180 seconds (backed by `MCP_TOOL_TIMEOUT=300000`) and resume automatically when you return. Once the lease expires, `voice_converse` returns a non-error `{"status": "parked_timeout"}` (or `{"status": "muted"}` when manually paused) cleanly before Claude Code's MCP timeout fires.

### Adaptive Echo-Aware Voice Barge-In / 自适应回声感知语音打断

- Enabled by default in adaptive mode (`audio.barge_in_mode: "auto"`, with `audio.barge_in_enabled: true`) in `~/.codewhisper/config.json`, alongside `barge_in_energy_threshold: 0.025`, `barge_in_consecutive_chunks: 3`, `barge_in_grace_ms: 250`, `barge_in_echo_ratio_threshold: 0.22`, and `barge_in_echo_calib_chunks: 3`.
- On every TTS utterance with `expect_reply=True`, `"auto"` compares live playback output RMS against microphone input RMS during startup calibration:
  - **Headphones or hardware AEC:** Keeps full-duplex voice barge-in active — speaking cuts playback immediately and preserves the leading speech pre-roll into STT capture.
  - **Open speakers (acoustic echo detected):** Automatically suppresses voice barge-in for that utterance and closes the input stream early so speaker playback never self-interrupts — zero config edits needed when switching between headphones and speakers.
- **Explicit overrides:** Set `"barge_in_mode": "always"` to force fixed-threshold barge-in unconditionally, or `"barge_in_mode": "off"` (or `"barge_in_enabled": false`) to disable voice barge-in completely.

### Ultra-Minimal VS Code Companion Extension (`vscode-extension/`) / 极简 VS Code 伴侣插件

- **Single `🎙` toggle button:** Appears on the Claude Code editor panel (`editor/title`) and sidebar (`view/title`) title bars, plus keyboard shortcut `Ctrl+Alt+V` (`Cmd+Alt+V` on macOS), switching dynamically across idle, active, and paused states.
- **Active-only Status Bar:** Shows a single right-hand Status Bar indicator only while voice mode is active or paused in the current workspace; stays completely hidden when idle or when the Hub is offline.
- **Split-screen visibility & multi-tab Follow-Focus:** Reports exact VS Code window focus, visible Claude panels, and active Claude tab labels to `POST /control/vscode-focus`. Side-by-side layouts (`left code + right Claude`) keep listening seamlessly, while switching to another tab that covers Claude pauses immediately (and suppresses the legacy floating tkinter overlay while connected).
- **Offline packaging & install:** Zero npm/`vsce` dependencies — package and install via:

```bash
python vscode-extension/scripts/package_vsix.py
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.0.vsix --force
```

---

## SFI Corporate Workspace Compliance Guard / 企业工作区合规隔离

Personal Azure Speech F0 is **default-deny** and strictly isolated from corporate repositories:

1. **Hard Denylist First (`compliance.corp_blocked_paths`):** Always wins, even if an allowlist overlaps. All paths are canonicalized with `os.path.realpath()` (resolving symlinks/junctions) and `os.path.normcase()`.
2. **Corporate Git Remote Detection (`block_corporate_git_remotes`):** Walks up to `.git/config` (including worktree/submodule pointers) and blocks workspaces pointing at corporate remotes (`dev.azure.com/microsoft`, `dev.azure.com/msazure`, `.visualstudio.com`, etc.).
3. **Explicit Allowlist (`personal_azure_allowed_paths`):** Empty by default in code; only workspaces you explicitly add in `~/.codewhisper/config.json` (and that pass rules 1 & 2) route to `azure_personal_f0`.
4. **Safe Fallback:** Any blocked or unlisted workspace automatically routes to `local_fallback` (offline `pyttsx3` TTS, zero audio uploaded to external cloud endpoints).

### Localhost Hub Security

- Listens strictly on `127.0.0.1` with no CORS headers.
- Requires a per-user 32-byte random Bearer token stored in `~/.codewhisper/hub.token` with user-only ACLs (`icacls` on Windows, `0600` on POSIX).
- Validates strict `Host` headers and rejects browser `Origin` headers. Only `GET /health` is unauthenticated (`{"status": "ok", "version": "2.0.0"}`).

---

## Azure AI Speech F0 Zero-Cost Setup / 零费用 Azure Speech F0 配置

Azure AI Speech Free tier (`F0`) provides **5 hours/month STT** and **0.5 million chars/month Neural TTS** at zero cost:

1. Provision a Speech (`SpeechServices`) account on SKU `F0` in your personal Azure subscription (e.g., `eastus2`) using an isolated CLI config directory (`AZURE_CONFIG_DIR`).
2. Populate `~/.codewhisper/config.json` -> `azure` (`region`, `resource_group`, `account_name`, `subscription_id`, `azure_config_dir`).
3. Keep `sku: "F0"` — the Hub serializes F0 requests through a single semaphore with automatic 429 backoff and `local_fallback` degradation if quota is exhausted.
4. Run `codewhisper test-speech --cwd <allowed-path> --coach` to verify end-to-end TTS -> in-memory WAV -> STT + Pronunciation Assessment without needing a live microphone.

---

## CLI & Troubleshooting / 常用命令与排错

```bash
codewhisper doctor                          # Full diagnostic check (deps, audio, compliance, Azure, Maestro, Hub)
codewhisper start-hub                       # Run Voice Hub in foreground (with overlay)
codewhisper start-hub --background          # Run Voice Hub detached in background
codewhisper start-hub --no-overlay          # Run without floating tkinter HUD
codewhisper status                          # Show active window, registered sessions, mute/focus state
codewhisper stop-hub                        # Gracefully shut down the Voice Hub
codewhisper test-speech --coach             # Live TTS -> WAV -> STT + pronunciation round-trip
codewhisper install-claude --dry-run        # Preview Claude Code MCP + Hook config merge
```

### Common Checks (`codewhisper doctor`)

- **No audio devices / RDP disconnect:** Reconnect RDP with local audio playback & recording enabled. CodeWhisper automatically re-initializes PortAudio on `PortAudioError`.
- **Workspace uses `local_fallback` instead of Azure:** Check `codewhisper doctor` compliance output; ensure the canonical path is in `personal_azure_allowed_paths`, not under `corp_blocked_paths`, and has no corporate git remote.
- **Stop hook silence on normal chats:** By design, `hub.speak_on_stop_all_sessions` defaults to `false` so only sessions enrolled via voice tools trigger spoken Stop summaries. Hooks always exit `0` with empty stdout and skip in `<5ms` when the Hub is stopped.
- **Bridge logs:** Inspect `~/.codewhisper/logs/bridge.log` (the MCP bridge never prints to `stdout`).
