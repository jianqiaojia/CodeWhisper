# CodeWhisper V2

Single-Hub multi-window voice companion for VS Code Claude Code — combining Follow-Focus automatic window switching, 3-state lossless interruption, Azure AI Speech F0 (24kHz DragonHD V3 / MAI-Voice 2.1 Neural TTS + bilingual STT + Pronunciation Assessment), active-only Status Bar voice preset picker, English grammar coaching, spoken-summary dual-track output, and non-blocking Stop/Notification hooks.

专为多窗口 VS Code Claude Code 打造的单 Hub 语音协作伴侣：支持窗口焦点自动切换（Follow-Focus）、三态无损打断、Azure AI Speech F0（24kHz DragonHD V3 / MAI-Voice 2.1 高清神经语音合成 / 中英双语识别 / 英语发音评测）、仅活跃态可见的状态栏音色选择器、英语口语语法教练、精简口语播报双轨输出与零阻塞 Hook 兜底。

### Documentation / 完整指南

- **[Voice & Role Catalog (`docs/voices.md`)](docs/voices.md)** — Verified `eastus2` F0 24kHz voice directory (`en-US`, `zh-CN`, `en-IN` Indian English), DragonHD V3 / Omni / Flash / MAI-Voice 2.1, styles & `RolePlayList`, F0 vs S0 comparison, and all 4 switching methods (Status Bar voice picker, `set-voice`, `audition`, `config.json`).
- **[Cross-Machine Setup & Migration Guide (`docs/setup-guide.md`)](docs/setup-guide.md)** — End-to-end installation on fresh Windows, Dev Box (RDP), or macOS, reusing an existing Azure Speech F0 resource, automatic MCP + Hooks + `/voice` Skill wiring, offline `.vsix` install, and troubleshooting.
- **[Architecture & State Machine (`docs/architecture.md`)](docs/architecture.md)** — Full Mermaid diagrams covering system topology, one-click named-pipe startup sequence, 180s unified pause state machine, and `auto` echo-adaptive barge-in flow.

---

## Architecture / 架构概览

See [docs/architecture.md](docs/architecture.md) for the full set of Mermaid diagrams (system topology, one-click named-pipe sequence, 180s multi-window state machine, and `auto` echo-adaptive barge-in flow).

```mermaid
flowchart TB
    subgraph VSC["VS Code (Multi-Window / Multi-Tab)"]
        EXT["Companion Extension<br/>jianqiaojia.codewhisper-voice (v0.2.4)<br/>Single 🎙 button + Alt+Q + Active-Only Status Bar Voice Picker"]
        CLAUDE["Claude Code Tabs (claude.exe)<br/>+ codewhisper-mcp.exe (Standby Pipe)<br/>+ codewhisper-hook.exe (Stop/Notify)"]
    end

    subgraph HUB["CodeWhisper Voice Hub (127.0.0.1:8765, Single PID)"]
        SM["State Machine & Follow-Focus Arbiter<br/>180s Unified Pause · Multi-Tab · Pipe Start · Voice Hot-Switch"]
        SUM["Spoken Summarizer<br/>(Local Agent Maestro)"]
        AUDIO["PCM-Owned Audio I/O (24kHz TTS / 16kHz VAD)<br/>30ms Interrupt · Auto Echo Barge-In · RDP Recovery"]
    end

    AZ["Azure AI Speech F0<br/>24kHz DragonHD V3 TTS · Bilingual STT · Coach PA"]
    FB["LocalFallbackProvider<br/>Windows SAPI5 (Runtime Fallback Only)"]

    EXT -->|POST /control/vscode-focus, /start-voice & /voice| SM
    CLAUDE -->|MCP HTTP + Bearer| SM
    SM -.->|Named Pipe /voice Inject| CLAUDE
    SM --> SUM
    SM --> AZ
    SM -.->|On Azure Error| FB
    AZ & FB --> AUDIO
```

---

## Quickstart / 快速开始

### 1. Install into a Python 3.11–3.13 virtual environment

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
```

### 2. Configure `~/.codewhisper/config.json`

Copy `config.example.json` to `~/.codewhisper/config.json` and fill in your Azure Speech F0 settings.

- Secrets and subscription IDs stay strictly in `~/.codewhisper/config.json` (never committed to git).
- At Hub startup, Azure keys are fetched asynchronously via your isolated `AZURE_CONFIG_DIR` (or `AZURE_SPEECH_KEY` env var), kept strictly in memory, and exchanged for short-lived 10-minute STS tokens refreshed every 8 minutes.
- All workspaces use Azure Speech directly with no directory restrictions, automatically falling back to offline local SAPI5 (`pyttsx3`) TTS if Azure is unreachable or unconfigured.

### 3. Wire into Claude Code (MCP + Hooks + Permissions + `/voice` Skill)

Preview changes first, then apply (creates timestamped `.bak` backups automatically):

```bash
codewhisper install-claude --dry-run
codewhisper install-claude
```

This safely merges:
- `~/.claude.json` -> `mcpServers.codewhisper` (`codewhisper-mcp` stdio bridge)
- `~/.claude/settings.json` -> `MCP_TOOL_TIMEOUT=300000` (300s ceiling for the unified 180s pause lease), `mcp__codewhisper__*` permissions, and `Stop` / `Notification` hooks (`codewhisper-hook stop` / `codewhisper-hook notify`)
- `~/.claude/skills/voice/SKILL.md` -> bundled `/voice` skill auto-installed for new machines

### 4. Install the VS Code Companion Extension (offline `.vsix` v0.2.4)

Build and install the zero-dependency companion extension (`vscode-extension/` — no npm or `vsce` needed):

```bash
python vscode-extension/scripts/package_vsix.py
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.4.vsix --force
```

For full fresh-machine installation (Windows, Dev Box RDP, macOS) and Azure Speech F0 reuse steps, see [docs/setup-guide.md](docs/setup-guide.md).

### 5. Verify your environment

```bash
codewhisper doctor
codewhisper test-speech
codewhisper test-speech --coach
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
- **Unified 3-minute pause-on-interrupt (`hub.default_park_lease_sec: 180.0`):** Switching tabs/windows, losing VS Code focus, covering the Claude panel, or toggling manual pause (`🎙` / `Alt+Q`) all park cleanly for up to 180 seconds (backed by `MCP_TOOL_TIMEOUT=300000`) and resume automatically when you return. Once the lease expires, `voice_converse` returns a non-error `{"status": "parked_timeout"}` (or `{"status": "muted"}` when manually paused) cleanly before Claude Code's MCP timeout fires.

### Adaptive Echo-Aware Voice Barge-In / 自适应回声感知语音打断

- Enabled by default in adaptive mode (`audio.barge_in_mode: "auto"`, with `audio.barge_in_enabled: true`) in `~/.codewhisper/config.json`, alongside `barge_in_energy_threshold: 0.025`, `barge_in_consecutive_chunks: 3`, `barge_in_grace_ms: 250`, `barge_in_echo_ratio_threshold: 0.22`, and `barge_in_echo_calib_chunks: 3`.
- On every TTS utterance with `expect_reply=True`, `"auto"` compares live playback output RMS against microphone input RMS during startup calibration:
  - **Headphones or hardware AEC:** Keeps full-duplex voice barge-in active — speaking cuts playback immediately and preserves the leading speech pre-roll into STT capture.
  - **Open speakers (acoustic echo detected):** Automatically suppresses voice barge-in for that utterance and closes the input stream early so speaker playback never self-interrupts — zero config edits needed when switching between headphones and speakers.
- **Explicit overrides:** Set `"barge_in_mode": "always"` to force fixed-threshold barge-in unconditionally, or `"barge_in_mode": "off"` (or `"barge_in_enabled": false`) to disable voice barge-in completely.

### 24kHz HD V3 Voices & Active-Only Status Bar Voice Picker / 24kHz 高清音色与活跃态状态栏音色选择器

CodeWhisper synthesizes Neural TTS at **24kHz (`riff-24khz-16bit-mono-pcm`)** and ships with 3 verified Azure `eastus2` F0 DragonHD V3 presets out of the box — while voice mode is active, click the right Status Bar voice indicator (e.g. `$(account) Ava`) or run `CodeWhisper: Select Voice` from the Command Palette to open a native VS Code QuickPick list, hot-switch immediately, and persist to `config.json` (zero Hub restart, zero extra title-bar buttons, zero extra keyboard shortcuts):

| Preset ID | Display Label | Azure Voice ID | Best For / 适用场景 |
| --- | --- | --- | --- |
| `ava` (default) | `Ava (美式 HD V3)` | `en-US-Ava:DragonHDV3Neural` | American English HD V3, 91-language bilingual code-switching |
| `xiaochen` | `晓辰 (中文 HD V3)` | `zh-CN-Xiaochen:DragonHDV3Neural` | Native Mandarin HD V3, natural conversational bilingual tone |
| `meera` | `Meera (印度英语 HD V3)` | `en-IN-Meera:DragonHDV3Neural` | Indian English HD V3 for real-world global team listening practice |

See [docs/voices.md](docs/voices.md) for the complete verified voice & role catalog (`en-US`, `zh-CN`, `en-IN`, DragonHD V3 / Omni / Flash / MAI-Voice 2.1, styles, `RolePlayList`), F0 vs S0 comparison, and custom `voice_presets` configuration.

### Ultra-Minimal VS Code Companion Extension (`vscode-extension/`, v0.2.4) / 极简 VS Code 伴侣插件

- **Single `🎙` toggle button + sole shortcut (`Alt+Q`):** Appears on the Claude Code editor panel (`editor/title`) and sidebar (`view/title`) title bars with **zero extra buttons**. `Alt+Q` interrupts playback and jumps straight to `Listening` (`POST /control/interrupt`) while speaking, pauses/resumes while listening or busy, or starts `/voice` in one click via the native messaging pipe.
- **Active-only Status Bar + QuickPick voice picker:** Shows the right-hand voice status indicator and a compact voice selector (`$(account) Ava`) **only** while voice mode is active or paused in the current workspace; both stay completely hidden when idle or when the Hub is offline. Clicking the voice selector (or running `CodeWhisper: Select Voice`) opens a native VS Code QuickPick of your configured `voice_presets` and hot-switches via `POST /control/voice`.
- **Split-screen visibility & multi-tab Follow-Focus:** Reports exact VS Code window focus, visible Claude panels, and active Claude tab labels to `POST /control/vscode-focus`. Side-by-side layouts (`left code + right Claude`) keep listening seamlessly, while switching to another tab that covers Claude pauses immediately (and suppresses the legacy floating tkinter overlay while connected).
- **Offline packaging & install:** Zero npm/`vsce` dependencies — package and install via:

```bash
python vscode-extension/scripts/package_vsix.py
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.4.vsix --force
```

---

## Speech Routing & Localhost Hub Security / 语音路由与本地安全

All workspaces use the configured Azure AI Speech provider directly (no directory whitelist or blacklist restrictions). If Azure Speech is unreachable, unconfigured, or encounters a runtime/quota error, the Hub automatically falls back to `local_fallback` (offline `pyttsx3` / SAPI5 TTS).

### Localhost Hub Security

- Listens strictly on `127.0.0.1` with no CORS headers.
- Requires a per-user 32-byte random Bearer token stored in `~/.codewhisper/hub.token` with user-only ACLs (`icacls` on Windows, `0600` on POSIX).
- Validates strict `Host` headers and rejects browser `Origin` headers. Only `GET /health` is unauthenticated (`{"status": "ok", "version": "2.0.0"}`).
- Native one-click `/voice` start (`POST /control/start-voice`) keeps Claude Code messaging pipe credentials strictly in Hub memory (never returned in `GET /status` or logged) and validates named-pipe paths with a strict regex before writing.

---

## Azure AI Speech F0 Zero-Cost Setup / 零费用 Azure Speech F0 配置

Azure AI Speech Free tier (`F0`) provides **5 hours/month STT** and **0.5 million chars/month Neural TTS** at zero cost:

1. Provision a Speech (`SpeechServices`) account on SKU `F0` in your personal Azure subscription (e.g., `eastus2`) using an isolated CLI config directory (`AZURE_CONFIG_DIR`).
2. Populate `~/.codewhisper/config.json` -> `azure` (`region`, `resource_group`, `account_name`, `subscription_id`, `azure_config_dir`).
3. Keep `sku: "F0"` — the Hub serializes F0 requests through a single semaphore with automatic 429 backoff and `local_fallback` degradation if quota is exhausted.
4. Run `codewhisper test-speech --coach` to verify end-to-end TTS -> in-memory WAV -> STT + Pronunciation Assessment without needing a live microphone.

---

## CLI & Troubleshooting / 常用命令与排错

```bash
codewhisper doctor                          # Full diagnostic check (deps, audio, Azure, Maestro, Hub)
codewhisper start-hub                       # Run Voice Hub in foreground (overlay disabled by default)
codewhisper start-hub --background          # Run Voice Hub detached in background
codewhisper start-hub --no-overlay          # Force-disable legacy floating tkinter HUD even if enabled in config
codewhisper status                          # Show active window, registered sessions, mute/focus state
codewhisper stop-hub                        # Gracefully shut down the Voice Hub
codewhisper set-voice --list                # Show current voice and configured voice presets
codewhisper set-voice xiaochen              # Hot-switch active voice (preset ID or Azure Voice ID)
codewhisper audition                        # Audition and compare 24kHz HD voices live
codewhisper test-speech --coach             # Live TTS -> WAV -> STT + pronunciation round-trip
codewhisper install-claude --dry-run        # Preview Claude Code MCP + Hook + /voice Skill merge
```

### Common Checks (`codewhisper doctor`)

- **No audio devices / RDP disconnect:** Reconnect RDP with local audio playback & recording enabled. CodeWhisper automatically re-initializes PortAudio on `PortAudioError`.
- **Azure falls back to `local_fallback`:** Run `codewhisper doctor` to verify Azure Speech credentials (`AZURE_SPEECH_KEY` or `azure` settings in `~/.codewhisper/config.json`) and network reachability.
- **Stop hook silence on normal chats:** By design, `hub.speak_on_stop_all_sessions` defaults to `false` so only sessions enrolled via voice tools trigger spoken Stop summaries. Hooks always exit `0` with empty stdout and skip in `<5ms` when the Hub is stopped.
- **Bridge logs:** Inspect `~/.codewhisper/logs/bridge.log` (the MCP bridge never prints to `stdout`).
