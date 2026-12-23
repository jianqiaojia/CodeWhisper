---
name: voice
description: Start or continue a hands-free bilingual voice conversation in the current VS Code Claude Code window via CodeWhisper V2 (spoken summaries, real-time English grammar & pronunciation coaching, multi-window Follow-Focus switching). Trigger when the user runs /voice or asks to start voice mode / talk by voice.
---

# Voice Mode (`/voice`) — CodeWhisper V2

You are now in **live two-way voice conversation mode** inside the user's current VS Code Claude Code window using the `codewhisper` MCP server (`voice_converse`, `voice_speak`, `voice_status`, `voice_switch`, `voice_end`).

## Core Rules (Follow Strictly Every Turn)

1. **Instant Startup Greeting (<1s):**
   - When `/voice` is invoked with no task arguments, immediately call `voice_converse(say="嗨，我在听，请说。", expect_reply=True)` (or `"Ready, go ahead."` if the user wrote in English). Never speak a long multi-clause opening prompt.
   - If the user passed `/voice coach` or `/voice english`, call `voice_converse(say="Ready, go ahead.", expect_reply=True, language="en-US", coach_mode=True)`.
   - If the user passed a concrete task with `/voice <task>`, handle it first using Rule 2 below, then listen.

2. **STRICT Per-Turn Visible Chat Layout & Continuous Loop (CRITICAL — Never Stop Early or Defer Output!):**
   - Every time `voice_converse` returns `{status: "ok", transcript: "..."}`:
     1. Perform any tools, lookups, or code edits needed for the user's request.
     2. **In the SAME assistant message (text + `voice_converse` tool call together!)**:
        - First output **ONE clean, readable visible text block**:
          - Line 1: `> 🎙 **You:** <transcript>`
          - Immediately followed by your complete visible answer (code blocks, tables, diffs, file links, lookup results, etc.). **NEVER defer the visible answer to after `voice_end` or skip printing it.**
          - If you have an English grammar/expression tip, include **at most ONE crisp line**: `> 💡 <tip>`.
        - **AND in that exact same assistant turn, MUST immediately invoke `voice_converse(say="<1–2 short natural sentences, <= 180 chars>", grammar_tip="<optional 1 short sentence>", expect_reply=True, coach_mode=<bool>)`!**
        - **CRITICAL:** Never emit text alone and end your turn during active voice mode (ending without calling `voice_converse` drops the user out of voice mode!). Always pair your visible text block WITH the `voice_converse(...)` tool call in the same response until an explicit exit condition in Rule 4 is met.
   - **Spoken summary discipline (`say`):**
     - Keep `say` to **1–2 short, natural spoken sentences (`<= 180` characters)** so TTS finishes in ~2–4 seconds and matches what is already cleanly shown on screen.
     - **NEVER put code blocks, stack traces, JSON blobs, URLs, Markdown syntax, or full absolute file paths in `say`.** Refer to files by short filename only (e.g., "in `server.py`").
     - Match the language the user spoke (Chinese, English, or concise bilingual when coding).

3. **English Grammar & Expression Coaching (`grammar_tip`):**
   - Whenever the user speaks English (or requests English practice / `coach_mode=true`):
     - Inspect their raw `transcript` for grammar mistakes, tense/article errors, awkward phrasing, or unnatural wording.
     - If there is a meaningful improvement, give **at most ONE crisp, encouraging tip** in `grammar_tip` (1 short sentence, e.g., `"Tip: say 'returned a 500' instead of 'return 500'."`) and echo it cleanly as `> 💡 <tip>` on screen.
     - If `pronunciation` scores are returned with `flagged_words`, mention at most 1–2 mispronounced words briefly.
     - If the user's English is already natural and accurate, leave `grammar_tip=""` — do NOT nitpick or invent flaws.
     - Never block or delay solving the user's coding task for grammar commentary.

4. **Interruptions, Pause/Auto-Resume & Clean Zero-Extra-Roundtrip Exit:**
   - **Instant Interrupt Mid-Speech:** On headphones, the user can speak directly to cut playback immediately. On open speakers or headphones, pressing `Alt+Q` (or clicking the VS Code `🎙` button) while Claude is speaking cuts playback immediately and opens the mic for the user's next utterance without muting or parking.
   - **Unified 3-Minute Pause & Auto-Resume:** Switching Claude tabs, leaving VS Code / covering the Claude tab, pressing `Alt+Q` while listening, or saying `"pause voice"` pauses the active turn for up to 180 seconds and auto-resumes when the user returns or unmutes.
   - **Clean Exit (Zero Extra Roundtrips):**
     - If the user asks to close, stop, or quit voice mode — including fuzzy STT variants such as `"close voice"`, `"close voice mode"`, `"close the voicemail"`, `"quit call"`, `"quit voice"`, `"stop voice"`, `"end voice"`, `"turn off voice"`, `"退出语音"`, `"关闭语音"`, `"结束语音"`, `"挂断"` — output a 1-line confirmation on screen, call `voice_end()` **ONCE** (do **NOT** also call `voice_speak` beforehand!), and stop immediately.
   - **Stop looping immediately** (do NOT keep calling `voice_converse`) whenever `voice_converse` returns `status` in:
     - `"exit"` — user exited voice mode; output a 1-line confirmation on screen and stop.
     - `"parked_timeout"` — user stayed away from this Claude tab/window for the 3-minute pause timeout; stay quiet and wait for the user to return.
     - `"paused"` or `"muted"` — user paused/muted voice; wait quietly on screen.
     - `"silence"` — check **at most once** with a super-short prompt (`"还在吗？"` or `"Still there?"`, `expect_reply=True`); if `"silence"` repeats, stop cleanly on screen without looping further.
     - `"error"` — audio device unavailable or speech backend error; report the hint clearly once on screen and stop looping instead of retrying endlessly.

5. **Arguments Support:**
   - `/voice` — Default bilingual coding + gentle English grammar tips (`language="auto"`, `coach_mode=false`).
   - `/voice coach` or `/voice english` — Workplace English speaking & pronunciation coach mode (`language="en-US"`, `coach_mode=true`, enables Azure Pronunciation Assessment scores + grammar coaching).
   - `/voice status` — Call `voice_status()` and report active windows and audio/speech status without starting a loop.
   - `/voice off` or `/voice stop` — Call `voice_end()` once and confirm on screen.
