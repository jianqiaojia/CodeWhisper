# CodeWhisper V2 Architecture & Mechanism / 架构与工作原理

本文档用 Mermaid 图展示 CodeWhisper V2 的整体架构、一键启动流程、多窗口三态暂停机制，以及耳机/外放自适应双工打断的工作原理。

---

## 1. 整体组件拓扑（System Architecture）

```mermaid
flowchart LR
    subgraph VSC["VS Code (单/多窗口 · 多 Claude Tab)"]
        EXT["VS Code 伴侣扩展 v0.2.5<br/>1 个动态 🎙 + Alt+Q<br/>活跃态 Status Bar (状态 + QuickPick 换声)"]
        TAB1["Claude Code Tab A<br/>(claude.exe)"]
        TAB2["Claude Code Tab B<br/>(claude.exe)"]
        MCP1["codewhisper-mcp.exe A<br/>启动即注册 Standby + 命名管道凭据"]
        MCP2["codewhisper-mcp.exe B<br/>(stdio MCP Bridge)"]
        HOOK["codewhisper-hook.exe<br/>Stop / Notify Hook (<10ms)"]

        TAB1 <-->|stdio JSON-RPC| MCP1
        TAB2 <-->|stdio JSON-RPC| MCP2
        TAB1 -.->|Stop / Notify| HOOK
    end

    subgraph HUB["CodeWhisper Voice Hub (本机单实例 127.0.0.1:8765)"]
        AUTH["安全中间件<br/>127.0.0.1 · 无 CORS · 拒 Origin<br/>32B Per-User Bearer Token"]
        SM["多窗口状态机 & 焦点仲裁<br/>Follow-Focus · 180s 统一暂停/续播<br/>多 Tab 元数据隔离 · 命名管道直启<br/>即时打断 · 音色热切换"]
        SUM["口语摘要器 (SpokenSummarizer)<br/>本地 Agent Maestro 提取 2~4 句"]
        AUDIO["PCM 自控音频引擎<br/>24kHz 30ms 分块播报 (<50ms 停)<br/>16kHz 常驻热麦 · auto 回声自适应"]

        AUTH --> SM
        SM --> SUM
        SM --> AUDIO
    end

    subgraph SPEECH["语音引擎层"]
        AZ["Azure AI Speech F0 (零费用层)<br/>Keep-Alive 24kHz REST TTS (DragonHD V3)<br/>Fast REST STT 中英识别 · Coach 发音评测<br/>STS 10min 缓存 + 单并发信号量"]
        FB["LocalFallbackProvider<br/>Windows SAPI5 本地播报<br/>仅 Azure 不可用时降级"]
    end

    EXT -->|focus / start-voice / interrupt<br/>voice / mute / status| AUTH
    MCP1 & MCP2 -->|localhost HTTP + Bearer| AUTH
    HOOK -->|localhost HTTP + Bearer| AUTH
    SM -.->|命名管道直注 /voice<br/>cc-msg-*| TAB1
    SM <-->|TTS WAV / STT 文本| AZ
    SM -.->|异常降级| FB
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

这一节分两张图展示完整闭环：**一次 `voice_converse(...)` 工具调用 = 播报上一轮口语摘要 + 听你下一句话**，代码与细节全量留在聊天窗口，耳朵只听 2~4 秒口语总结。

### 3.1 主闭环：你说 -> Claude 干活 -> 屏幕全量输出 + 语音摘要播报

```mermaid
sequenceDiagram
    actor User as 用户
    participant AUDIO as Hub 音频引擎<br/>(24kHz播 / 16kHz热麦)
    participant HUB as Voice Hub 状态机<br/>(127.0.0.1:8765)
    participant AZ as Azure Speech F0<br/>(REST TTS / STT)
    participant CLAUDE as VS Code Claude Code<br/>(LLM + 聊天窗 + MCP)

    Note over User,CLAUDE: 【第 0 轮：/voice 启动后首次开麦，先听你说第 1 句话】
    CLAUDE->>HUB: 经 MCP 调 voice_converse(say="嗨，我在听，请说。", expect_reply=True)
    HUB->>AZ: Keep-Alive REST TTS (DragonHD V3)
    AZ-->>HUB: 24kHz PCM WAV
    HUB->>AUDIO: 30ms 分块播报开场语 -> 复用热麦进 VAD (LISTENING)
    User->>AUDIO: 说出需求 ("查下 server.py 报错")<br/>停顿 0.85s 自动收尾
    AUDIO-->>HUB: 16kHz WAV 人声
    HUB->>AZ: Fast REST STT<br/>(中英识别 / Coach 发音评测)
    AZ-->>HUB: transcript (+ pronunciation)
    HUB-->>CLAUDE: 经 MCP 返回 {status: "ok", transcript, language} (Hub 切 BUSY)

    Note over User,CLAUDE: 【第 1 轮：Claude 干活 -> 同条回复「屏幕全量显示 + 语音摘要播报 + 听下一句」】
    CLAUDE->>CLAUDE: 思考 + 调用 Read / Grep / Edit / Bash
    CLAUDE->>User: ① 聊天窗口直接渲染完整回复 (🎙 回显转写 + 完整代码 / Diff / 表格 / 💡 语法建议)
    CLAUDE->>HUB: ② 同条回复经 MCP 调 voice_converse(say="288行超时漏传，已修好并过单测", expect_reply=True)
    Note over HUB,CLAUDE: 双轨分离：代码/日志只上屏幕，say 仅留 180 字内口语摘要 (2~4 秒读完)
    HUB->>AZ: REST TTS 24kHz WAV<br/>(Ava / 晓辰 / Meera)
    AZ-->>HUB: 24kHz PCM WAV
    HUB->>AUDIO: 30ms 分块播报 (SPEAKING) -> 播完自动切 LISTENING 听下一轮
    AUDIO-->>User: 听到 2~4 秒口语总结<br/>(屏幕同步看完整代码)
```

### 3.2 播报中打断（自动 / 手动）与 Stop Hook 兜底播报

```mermaid
sequenceDiagram
    actor User as 用户
    participant AUDIO as Hub 音频引擎<br/>(24kHz播 / 16kHz热麦)
    participant HUB as Voice Hub 状态机<br/>(127.0.0.1:8765)
    participant AZ as Azure Speech F0<br/>(REST TTS / STT)
    participant CLAUDE as VS Code Claude Code<br/>(+ MCP / Stop Hook)

    Note over User,CLAUDE: 【播报中随时打断 -> 30ms 内停播并直接收音下一句】
    alt 播报中直接开口打断 (耳机 / 硬件 AEC，开口 ≥ 90ms)
        User->>AUDIO: 直接开口说下一句
        AUDIO-->>HUB: 30ms 内停播，保留 300ms pre-roll 续录 -> 16kHz WAV
    else 播报中手动打断 (外放或任意设备：按 Alt+Q / 点 🎙)
        User->>HUB: 伴侣扩展 POST /control/interrupt
        HUB->>AUDIO: 30ms 内停播并直切 LISTENING (不挂起)
        User->>AUDIO: 说出新指令 (停顿 0.85s 收尾) -> 回传 16kHz WAV
    end
    HUB->>AZ: Fast REST STT 识别打断后的新指令
    AZ-->>HUB: transcript
    HUB-->>CLAUDE: 经 MCP 返回 {status: "ok" | "exit", transcript} (exit 时调 voice_end)

    rect rgba(210, 153, 34, 0.08)
        Note over HUB,CLAUDE: 【兜底轨：若 Claude 某轮忘了调 voice_converse 直接结束文本回复】
        CLAUDE-->>HUB: Stop Hook 触发 codewhisper-hook.exe stop (10ms 内非阻塞)
        HUB->>HUB: 仅已加入语音会话生效 (15s 内去重) -> Agent Maestro 提取 2~4 句摘要
        HUB->>AZ: REST TTS 合成摘要 -> 返回 24kHz PCM WAV
        HUB->>AUDIO: 后台队列播报 (不抢占其他聚焦窗口) -> 用户依然听到结论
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

---

## 6. 关键架构取舍（Why This Design）

### 6.1 数据面 vs 控制面：为什么 3.1 语音闭环里没有伴侣扩展？

CodeWhisper V2 刻意把**语音数据面**与**窗口控制面**彻底解耦：

- **数据面（图 3.1）**：语音采集、STT/TTS、双轨摘要与多轮工具循环全程走 `Claude Code <-> codewhisper-mcp <-> Voice Hub <-> Azure Speech / 本地音频引擎`，不经过 VS Code 扩展进程，避免编辑器插件宿主抖动影响音频实时性。
- **控制面（伴侣扩展 `jianqiaojia.codewhisper-voice`）**：扩展本质上是**遥控器 + 焦点传感器**，只向全局 Voice Hub 发送轻量控制信号，并在后台轮询 `GET /status` 刷新按钮与状态栏展示：
  1. **拨通道开关（`POST /control/vscode-focus`）**：监听切 Tab、切窗口、Claude 是否被同组代码文件遮挡，通知 Hub 决定当前麦克风归属以及何时触发 180s 统一暂停/续播。
  2. **一键启动（`POST /control/start-voice`，图 2）**：按 `Alt+Q` 或点 `🎙` 时触发 Hub 通过命名管道原地注入 `/voice`。
  3. **手动打断 / 暂停（`POST /control/interrupt` / `/control/mute`，图 3.2）**：播报中按 `Alt+Q` 立即停播直切 `LISTENING`；收音/思考中按 `Alt+Q` 暂停或恢复。
  4. **热切音色（`POST /control/voice`）**：通过仅活跃态可见的状态栏 QuickPick 切换预设声音。

### 6.2 为什么拆成「每 Tab 独立 stdio MCP Bridge + 全局单实例 Voice Hub」，不合并成一个 HTTP MCP 服务？

先明确进程拓扑：**Voice Hub ≠ MCP Server，两者是 1 对多关系**。
- **`codewhisper-mcp`（每 Tab 1 个）**：极薄的 stdio 传话筒，只转发当前 Tab 的工具调用，本身不碰麦克风，也不感知其他 Tab。
- **Voice Hub（全局唯一 1 个，`127.0.0.1:8765`）**：真正的总控交换机，全局独占麦克风、扬声器、Azure Speech 连接，以及跨 Tab 的焦点仲裁与状态机。

MCP 协议本身支持 Streamable HTTP / SSE，技术上完全可以把 MCP 直接挂到 Hub 的 HTTP 端口里合并为单进程；**我们刻意不合并，不是受限于 MCP 协议，而是合并会直接丧失 Claude Code 多 Tab 场景下 4 个关键能力**：

| 维度 | 当前方案：`stdio Bridge`（每 Tab 1 个）+ `Voice Hub`（全局 1 个） | 合并方案：Hub 直接暴露 HTTP `/mcp`（单进程） |
| --- | --- | --- |
| **1. `Alt+Q` 原地直启 `/voice` 与多 Tab 隔离** | **核心刚需**：只有作为 Claude Code 的 stdio 子进程，`codewhisper-mcp` 才能继承当前 Tab 专属的 `CLAUDE_CODE_MESSAGING_SOCKET`、`CLAUDE_CODE_MESSAGING_TOKEN`、`CLAUDE_CODE_SESSION_ID` 与工作区 `cwd`（见 `src/codewhisper/mcp_bridge/server.py`），上报 Hub 内存后才能用命名管道原地注入 `/voice` 并隔离同目录多 Tab。 | HTTP 请求不会携带命名管道凭据、工作区 `cwd` 或 `claude_session_id`；`Alt+Q` 将退化为剪贴板粘贴或重复新建 Tab，多 Tab 精准路由失效。 |
| **2. Tab 身份绑定与自动清理** | 每个 Bridge 天然绑定唯一 PID 与 Tab 生命周期；关掉 Tab 时子进程自动退出并注销，Hub 立即回收会话。 | 共享 HTTP 端难以区分请求属于哪个 VS Code 窗口/目录/Tab，也无法在 Tab 关闭时即时清理。 |
| **3. 零运维按需自启** | 任意 Claude Tab 启动时由 Bridge 自动拉起 Hub，并通过 Windows 命名互斥锁（`Local\CodeWhisperVoiceHubLaunchMutex`）保证全局只启 1 个实例，无需配置开机自启后台服务。 | 必须额外维护开机常驻守护进程；若 Hub 未提前启动，所有 Claude Tab 连接 MCP 时都会直接报错。 |
| **4. Hub 重启不断 MCP** | 改配置或重启 Hub 时，各 Tab 的 Bridge 进程仍在运行并自动重新注册（`ensure_registered`），无需重启正在对话的 Claude Tab。 | 重启 Hub 等于打断全部已打开 Tab 的 MCP 会话，需要逐个重连。 |

**取舍结论**：拆成两层的代价仅是每个 Tab 多 1 个轻量 stdio 子进程与约 1~2ms 的本地回环转发（相对数百毫秒的 TTS/STT 可忽略），以及新开 Tab 时子进程的冷启动耗时（当前已通过将 `codewhisper` 置于 `mcpServers` 第一位 + 15s 轮询兜底缓解，后续如需进一步提速，直接精简 `codewhisper-mcp` 入口的 Python 导入即可，无需牺牲 stdio 上下文能力）。

