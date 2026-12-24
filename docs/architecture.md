# CodeWhisper V2 Architecture & Mechanism / 架构与工作原理

本文档用 Mermaid 图展示 CodeWhisper V2 的整体架构、一键启动流程、多窗口三态暂停机制，以及耳机/外放自适应双工打断的工作原理。

---

## 1. 整体组件拓扑（System Architecture）

```mermaid
flowchart TB
    subgraph VSC["VS Code (单个或多个窗口 / 多 Claude Tab)"]
        EXT["VS Code 伴侣扩展<br/>jianqiaojia.codewhisper-voice (v0.2.5)<br/>- 右上角 1 个动态 🎙 按钮 + 唯一快捷键 Alt+Q<br/>- 活跃态右下角 Status Bar (语音状态 + QuickPick 音色选择器)<br/>- 监听 windowFocused / tabGroups 可见性"]
        TAB1["Claude Code Tab A<br/>(claude.exe)"]
        TAB2["Claude Code Tab B<br/>(claude.exe)"]
        MCP1["codewhisper-mcp.exe A<br/>(stdio MCP Bridge)<br/>启动即后台静默注册 Standby<br/>持有本地命名管道凭据"]
        MCP2["codewhisper-mcp.exe B<br/>(stdio MCP Bridge)"]
        HOOK["codewhisper-hook.exe<br/>(Stop / Notification Hook)<br/>正斜杠兼容 Git Bash, <10ms 非阻塞"]

        TAB1 <-->|MCP stdio JSON-RPC| MCP1
        TAB2 <-->|MCP stdio JSON-RPC| MCP2
        TAB1 -.->|Stop / Notify Hook| HOOK
    end

    subgraph HUB["CodeWhisper Voice Hub (本机单实例 127.0.0.1:8765)"]
        AUTH["安全中间件<br/>- 仅监听 127.0.0.1, 无 CORS<br/>- 校验 Host + 拒绝 Origin<br/>- 每用户 32B Bearer Token"]
        SM["多窗口状态机 & 焦点仲裁器<br/>- Follow-Focus (伴侣上报 + Win32 兜底)<br/>- 180s 统一暂停挂起 / 自动续播<br/>- 多 Tab 精确绑定 (tab_label)<br/>- 命名管道直启 (/control/start-voice)<br/>- 播报中即时打断 (/control/interrupt -> LISTENING)<br/>- 音色预设热切换 (/control/voice)"]
        SUM["口语摘要器 (SpokenSummarizer)<br/>- 调本地 Agent Maestro 快速模型<br/>- 过滤代码/路径/Markdown 仅读 2-4 句"]
        AUDIO["PCM 自控音频引擎 (24kHz TTS / 16kHz VAD)<br/>- 30ms 分块播放 (<50ms 瞬时中断)<br/>- 常驻热回调麦克风 (persistent_mic, 45s 空闲自动释放)<br/>- auto 实时回声自适应 (耳机/外放免切配置)<br/>- RDP Remote Audio 断线自动重建 PortAudio"]
    end

    subgraph SPEECH["语音引擎层"]
        AZ["Azure AI Speech F0 (零费用层)<br/>- 持久 Keep-Alive 24kHz REST TTS (DragonHD V3: Ava / 晓辰 / Meera, 状态栏 QuickPick 热切换)<br/>- Fast Transcription REST STT 中英自动识别 (SDK 自动兜底)<br/>- Coach 模式英语发音评测 (SDK Pronunciation Assessment)<br/>- STS 10分钟令牌内存缓存 + 单并发信号量"]
        FB["LocalFallbackProvider<br/>- Windows SAPI5 / pyttsx3 本地播报<br/>- 仅在 Azure 不可用或异常时自动降级"]
    end

    EXT -->|POST /control/vscode-focus<br/>POST /control/start-voice<br/>POST /control/interrupt<br/>POST /control/voice<br/>POST /control/mute / GET /status| AUTH
    MCP1 & MCP2 -->|localhost HTTP + Bearer| AUTH
    HOOK -->|localhost HTTP + Bearer| AUTH
    AUTH --> SM
    SM -.->|Windows 命名管道直注 /voice<br/>\\\\.\\pipe\\LOCAL\\cc-msg-...| TAB1
    SM --> SUM
    SM --> AZ
    SM -.->|运行时异常自动降级| FB
    AZ & FB --> AUDIO
```

---

## 2. 一键启动 + 多 Tab 路由时序（Startup & Multi-Tab Routing）

这一步只解决一件事：**按 `Alt+Q` / 点 `🎙` 后，如何把 `/voice` 精准送进当前这个 Claude Tab（不新建重复 Tab、不串台到旧 Tab）**。

```mermaid
sequenceDiagram
    actor User as 用户
    participant EXT as VS Code 伴侣扩展 (v0.2.5)
    participant HUB as Voice Hub (127.0.0.1:8765)
    participant PIPE as 当前 Tab 命名管道 (cc-msg-*)
    participant CLAUDE as Claude Code Tab (claude.exe + MCP)

    Note over CLAUDE,HUB: Tab 启动后，codewhisper-mcp (位于 mcpServers 第一位) 后台静默注册 Standby (enrolled_voice=false)<br/>将命名管道地址、一次性 Token 与 claude_session_id 仅存入 Hub 内存

    User->>EXT: 在目标 Claude Tab 按 Alt+Q 或点 🎙
    EXT->>HUB: POST /control/start-voice (workspace_path + active_claude_tab_label)
    HUB->>HUB: 读取 ~/.claude/projects/slug 会话标题元数据<br/>- 空白 Tab ("Claude Code"): 排除所有已有标题的老对话 Tab<br/>- 具名 Tab: 精确匹配 custom-title / ai-title (含 25 字 "…" 截断)

    alt 当前 Tab 的 Standby 管道已就绪
        HUB->>PIPE: WaitNamedPipeW + 写入 auth & user("/voice")
        PIPE->>CLAUDE: 原地唤醒当前 Tab，立即触发 /voice 技能
        HUB-->>EXT: {started: true, method: "messaging_pipe"}
    else 新开空白 Tab 仍在冷启动 (MCP 尚未连上)
        HUB-->>EXT: {started: false, reason: "no_standby_session_with_pipe"}
        loop 每 500ms 轮询 (最长 15s)，状态栏提示 Waiting...
            EXT->>HUB: 重试 POST /control/start-voice
            Note over CLAUDE,HUB: 3~8s 后 codewhisper-mcp 注册完毕 -> 下一轮命中管道原地启动
        end
        opt 15s 超时或 Hub 离线 (且窗口已有 Claude Tab)
            EXT->>CLAUDE: 复制 /voice + 执行 claude-vscode.focus (绝不重复新建第二个 Tab)
        end
    else 窗口内尚无任何 Claude Tab
        EXT->>CLAUDE: 执行 claude-vscode.editor.open("/voice") 预填打开新 Tab
    end
```

---

## 3. 核心闭环：语音输入 -> Claude 执行 -> 屏幕全量输出 + 语音摘要播报（Voice I/O Loop）

这一张图完整展示**“你说一句话，Claude 怎么听到、怎么干活、结果怎么既显示在屏幕上又总结读出来，以及如何连续多轮对话”**。核心技巧是：**一次 `voice_converse(...)` 工具调用 = 播报上一轮结果 + 听你下一句话**，全程在单次工具循环里无缝接力。

```mermaid
sequenceDiagram
    actor User as 用户 (耳麦 / 扬声器)
    participant AUDIO as Voice Hub 音频引擎<br/>(24kHz 播放 + 16kHz 热麦)
    participant AZ as Azure AI Speech F0<br/>(REST TTS / Fast STT)
    participant HUB as Voice Hub 状态机<br/>(127.0.0.1:8765)
    participant MCP as codewhisper-mcp<br/>(stdio Bridge)
    participant CLAUDE as VS Code Claude Code<br/>(LLM + 本地工具 + 聊天窗口)

    rect rgb(35, 42, 60)
        Note over User,CLAUDE: 【第 0 轮：/voice 启动后首次开麦，先听你说第 1 句话】
        CLAUDE->>MCP: 调用 voice_converse(say="嗨，我在听，请说。", expect_reply=True)
        MCP->>HUB: POST /converse (长连接等待，MCP_TOOL_TIMEOUT=300s)
        HUB->>AZ: REST TTS 合成 24kHz PCM WAV (DragonHD V3)
        AZ-->>HUB: WAV 音频
        HUB->>AUDIO: 30ms 分块播报 "嗨，我在听，请说。"
        AUDIO-->>User: 扬声器 / 耳机播放提示音
        AUDIO->>AUDIO: 复用常驻热麦进入 16kHz VAD 录音 (状态: LISTENING)
        User->>AUDIO: 说出需求 (如 "帮我查一下 server.py 的报错原因") -> 停顿 0.85s 自动收尾
        AUDIO-->>HUB: 捕获的 16kHz WAV 音频
        HUB->>AZ: Fast Transcription REST STT (中英双语; Coach 模式走 SDK 发音评测)
        AZ-->>HUB: transcript="帮我查一下 server.py 的报错原因" (+ pronunciation)
        HUB-->>MCP: 返回 JSON {status: "ok", transcript, detected_language, pronunciation}
        MCP-->>CLAUDE: 作为 voice_converse 的 tool_result 返回给模型 (Hub 状态切为 BUSY)
    end

    rect rgb(34, 52, 48)
        Note over User,CLAUDE: 【第 1 轮：Claude 干活 -> 同一条回复里完成「屏幕全量显示 + 口语摘要播报 + 继续听你下一句」】
        CLAUDE->>CLAUDE: 正常思考 + 调用 Read / Grep / Edit / Bash 完成编码任务
        CLAUDE->>User: ① 聊天窗口直接渲染完整可见回复:<br/>• "> 🎙 You: 帮我查一下 server.py 的报错原因"<br/>• 完整代码 / Diff / 表格 / 排查结论 (+ 可选 "> 💡 语法建议")
        CLAUDE->>MCP: ② 同一条回复里立即调用 voice_converse(<br/>say="server.py 的问题查到了，是 288 行超时参数没传，我已经帮你修好并跑过单测。",<br/>grammar_tip="...", expect_reply=True)
        Note over CLAUDE,HUB: 双轨分离原则：代码/路径/日志只上屏幕；say 仅保留 180 字以内自然口语摘要 (约 2~4 秒读完)
        MCP->>HUB: POST /converse
        HUB->>AZ: REST TTS 合成 24kHz PCM WAV (当前音色: Ava / 晓辰 / Meera)
        AZ-->>HUB: 24kHz WAV
        HUB->>AUDIO: 30ms 分块播报本轮摘要 (状态: SPEAKING)
        AUDIO-->>User: 听到 Claude 口语总结 (屏幕同时可见完整代码与细节)

        alt 播报途中你想打断直接说下一句
            alt 耳机 / 硬件 AEC：直接开口 >= 90ms
                User->>AUDIO: 开口说话
                AUDIO->>AUDIO: <30ms 切停播报，保留 300ms pre-roll 直接续录
            else 外放或任意设备：按 Alt+Q / 点 🎙
                User->>HUB: POST /control/interrupt
                HUB->>AUDIO: <30ms 切停播报 (不静音/不挂起)，直切 LISTENING
                User->>AUDIO: 说话 -> 停顿 0.85s 结束录音
            end
        else 播报自然播完
            AUDIO->>AUDIO: 静默转入 16kHz VAD 录音 (状态: LISTENING)
            User->>AUDIO: 说出下一轮指令 (或说 "退出语音") -> 停顿 0.85s 结束
        end

        HUB->>AZ: Fast Transcription REST STT 识别下一轮语音
        AZ-->>HUB: 下一轮 transcript
        HUB-->>MCP: 返回 {status: "ok", transcript: "..."} (若为退出词则返回 status="exit")
        MCP-->>CLAUDE: 进入下一轮 (直到 status="exit" 时调用一次 voice_end() 干净结束)
    end

    rect rgb(54, 42, 34)
        Note over HUB,CLAUDE: 【兜底轨：如果 Claude 某轮忘了调 voice_converse 直接结束了文本回复】
        CLAUDE-->>HUB: Stop Hook 触发 codewhisper-hook.exe stop (<10ms 非阻塞)
        HUB->>HUB: 仅对已加入语音的会话生效 (15s 内刚播过则自动去重跳过)
        HUB->>HUB: SpokenSummarizer 调本地 Agent Maestro 提取 2~4 句口语摘要
        HUB->>AZ: REST TTS 合成摘要 WAV
        AZ-->>HUB: WAV
        HUB->>AUDIO: 后台队列播报 (不抢占其他已聚焦窗口的当前通话)
        AUDIO-->>User: 依然能听到本轮结论的口语播报
    end
```

---

## 4. 多窗口与三场景统一暂停状态机（State Machine）

```mermaid
stateDiagram-v2
    [*] --> STANDBY : MCP 后台注册 (enrolled_voice=false)
    STANDBY --> SPEAKING : 点 🎙 / Alt+Q 或 /voice 启动
    IDLE --> SPEAKING : voice_converse(say)

    SPEAKING --> LISTENING : 播报完成 或 播报中 Alt+Q (/control/interrupt) 即时切听
    SPEAKING --> BUSY : 耳机开口打断 -> 直接 STT 识别出文本
    LISTENING --> BUSY : 录完人声 (0.85s 静音收尾) -> STT 返回文本给 Claude
    BUSY --> SPEAKING : Claude 思考完毕 -> 再次调用 voice_converse

    SPEAKING --> PARKED : 切走 Tab / VS Code 失焦 / Claude 被盖住 / 手动暂停<br/>(<50ms 停播, 保存 interrupted_say)
    LISTENING --> PARKED : 切走 Tab / VS Code 失焦 / Claude 被盖住 / 手动 Alt+Q 暂停<br/>(立刻丢弃半截录音)

    state PARKED {
        [*] --> WaitingUpTo180s : 保持挂起最多 180s<br/>(MCP_TOOL_TIMEOUT=300s)
    }

    PARKED --> SPEAKING : <15s 切回 (非手动暂停) -> 无损重播未说完内容
    PARKED --> LISTENING : 手动恢复 或 >=15s 切回 -> 直接听你说 (可口说"再说一遍")
    PARKED --> IDLE : 超过 180s 未返回 -> 安静返回 parked_timeout / muted 收口释放输入框

    LISTENING --> IDLE : 用户说 "退出语音" / 长时间静音
```

---

## 5. `barge_in_mode: "auto"` 耳机与外放自适应判别逻辑

```mermaid
flowchart LR
    START["开始 TTS 播报<br/>同时开启回调式 InputStream<br/>维护最近 12 帧输出音量 recent_out_rms"] --> AUDIBLE{"当前输出是否有声?<br/>ref_out_rms >= 0.015"}
    AUDIBLE -->|否: 开头静音/句间停顿| ARMED["保持校准待命<br/>不提前关闭回声检测"]
    AUDIBLE -->|是| CALIB["采集尾部校准窗口<br/>计算 median(mic_rms) 与<br/>median(mic_rms / ref_out_rms)"]
    CALIB --> CHECK{"存在明显声学回声?<br/>mic >= 0.7 * threshold<br/>且 ratio >= 0.22"}
    CHECK -->|是: 纯外放无硬件AEC| SUPPRESS["自动抑制本句开口打断<br/>释放采集队列 (保留常驻热麦省冷启开销)<br/>仍支持 Alt+Q / 🎙 (/control/interrupt) 即时切听"]
    CHECK -->|否: 耳机 或 硬件AEC外放| ENABLE["开启全双工开口打断<br/>动态阈值 = max(0.025, 2.5 * 底噪)<br/>开口 >= 90ms 即刻停播并保留 pre-roll"]
```
