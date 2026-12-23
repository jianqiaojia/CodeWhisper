# CodeWhisper V2 Architecture & Mechanism / 架构与工作原理

本文档用 Mermaid 图展示 CodeWhisper V2 的整体架构、一键启动流程、多窗口三态暂停机制，以及耳机/外放自适应双工打断的工作原理。

---

## 1. 整体组件拓扑（System Architecture）

```mermaid
flowchart TB
    subgraph VSC["VS Code (单个或多个窗口 / 多 Claude Tab)"]
        EXT["VS Code 伴侣扩展<br/>jianqiaojia.codewhisper-voice (v0.2.4)<br/>- 右上角 1 个动态 🎙 按钮 + 唯一快捷键 Alt+Q<br/>- 活跃态右下角 Status Bar (语音状态 + QuickPick 音色选择器)<br/>- 监听 windowFocused / tabGroups 可见性"]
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

## 2. 一键 `🎙` / `Alt+Q` 启动与对话时序（End-to-End Sequence）

```mermaid
sequenceDiagram
    actor User as 用户
    participant EXT as VS Code 伴侣扩展
    participant HUB as Voice Hub (127.0.0.1:8765)
    participant PIPE as Claude 命名管道 (cc-msg-*)
    participant CLAUDE as Claude Code Tab + MCP Bridge
    participant AZ as Azure AI Speech F0

    Note over CLAUDE,HUB: Tab 打开后，MCP Bridge 后台静默注册为 Standby (enrolled_voice=false)<br/>把命名管道地址与一次性 Token 仅存入 Hub 内存

    User->>EXT: 点右上角 🎙 或按 Alt+Q
    EXT->>HUB: POST /control/start-voice (当前工作区 + tab_label)

    alt 当前标签已有活跃 Standby 管道 (最常见)
        HUB->>PIPE: WaitNamedPipeW + 写入 auth & user("/voice")
        PIPE->>CLAUDE: 唤醒当前空闲 Tab，直接执行 /voice
        HUB-->>EXT: {started: true, method: "messaging_pipe"}
    else 全新空标签 / 无管道 / Hub 离线
        HUB-->>EXT: {started: false}
        EXT->>CLAUDE: 执行 claude-vscode.editor.open("/voice") 预填弹出
    end

    CLAUDE->>HUB: MCP 工具调用 voice_converse(say, expect_reply=True)
    HUB->>AZ: REST Neural TTS (默认 en-US-Ava:DragonHDV3Neural, 支持状态栏 QuickPick / /control/voice 热切) 合成 24kHz PCM WAV
    AZ-->>HUB: WAV 音频
    HUB->>User: 30ms 分块播报 + 常驻热麦克风实时回声自适应检测 (auto)

    alt 耳机/硬件降噪且用户中途开口打断
        User->>HUB: 连续人声 >= 90ms (跳过 250ms 启动缓冲)
        HUB->>HUB: <30ms 中止播报，保留 300ms pre-roll 续录完整语音
    else 播报中按 Alt+Q / 点 🎙 手动打断 (外放尤佳)
        User->>EXT: 播报中按 Alt+Q / 点 🎙
        EXT->>HUB: POST /control/interrupt
        HUB->>HUB: <30ms 切停播报 (不静音/不挂起)，直切 LISTENING 收音
        User->>HUB: 说话 -> 停顿 0.85s 结束录音
    else 播报自然结束 (或外放检测到回声自动防误打断)
        HUB->>User: 复用常驻热麦克风静默进入 16kHz VAD 收音
        User->>HUB: 说话 -> 停顿 0.85s 结束录音
    end

    HUB->>AZ: Fast Transcription REST STT 双语识别 (Coach 模式走 SDK 发音评测)
    AZ-->>HUB: transcript (+ pronunciation scores)
    HUB-->>CLAUDE: 返回识别文本 (文字/代码全显屏幕，下轮仅口播 2-4 句摘要)
```

---

## 3. 多窗口与三场景统一暂停状态机（State Machine）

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

## 4. `barge_in_mode: "auto"` 耳机与外放自适应判别逻辑

```mermaid
flowchart LR
    START["开始 TTS 播报<br/>同时开启回调式 InputStream<br/>维护最近 12 帧输出音量 recent_out_rms"] --> AUDIBLE{"当前输出是否有声?<br/>ref_out_rms >= 0.015"}
    AUDIBLE -->|否: 开头静音/句间停顿| ARMED["保持校准待命<br/>不提前关闭回声检测"]
    AUDIBLE -->|是| CALIB["采集尾部校准窗口<br/>计算 median(mic_rms) 与<br/>median(mic_rms / ref_out_rms)"]
    CALIB --> CHECK{"存在明显声学回声?<br/>mic >= 0.7 * threshold<br/>且 ratio >= 0.22"}
    CHECK -->|是: 纯外放无硬件AEC| SUPPRESS["自动抑制本句开口打断<br/>释放采集队列 (保留常驻热麦省冷启开销)<br/>仍支持 Alt+Q / 🎙 (/control/interrupt) 即时切听"]
    CHECK -->|否: 耳机 或 硬件AEC外放| ENABLE["开启全双工开口打断<br/>动态阈值 = max(0.025, 2.5 * 底噪)<br/>开口 >= 90ms 即刻停播并保留 pre-roll"]
```
