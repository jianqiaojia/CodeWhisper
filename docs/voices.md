# Azure AI Speech 音色、角色与切换指南（24kHz HD V3）

> 本文档收录的所有 Azure AI Speech 音色、情绪风格（Style）与角色扮演（RolePlayList），均已在 **Azure `eastus2` 区域 `F0` 免费层** 上以 `riff-24khz-16bit-mono-pcm`（24kHz 16-bit 高清 PCM）逐一实测通过（HTTP 200）。

---

## 1. 默认三预设与活跃态状态栏音色选择器（开箱即用）

开启语音模式后，VS Code 右下角状态栏会自动显示当前音色按钮（例如 `$(account) Ava`；空闲或 Hub 离线时完全隐藏，零界面常驻占用）。点击该状态栏按钮（或在命令面板运行 `CodeWhisper: Select Voice`）即可打开原生 VS Code QuickPick 列表，在以下 3 个默认 24kHz HD V3 预设之间一键热切换（实时生效并自动持久化到 `~/.codewhisper/config.json`，无需重启 Voice Hub，也不在标题栏增加任何多余按钮或额外快捷键）：

| 预设 ID | 状态栏显示标签 | Azure Voice ID | 默认语速 | 适用场景 |
| --- | --- | --- | --- | --- |
| `ava`（默认） | `Ava (美式 HD V3)` | `en-US-Ava:DragonHDV3Neural` | `+5%` | 美式英语 HD V3，原生 91 语种中英混说，日常主力与英语口语对话首选 |
| `xiaochen` | `晓辰 (中文 HD V3)` | `zh-CN-Xiaochen:DragonHDV3Neural` | `+5%` | 中文母语 HD V3，原生 91 语种中英混说，自然口语质感，中文讨论与代码串讲首选 |
| `meera` | `Meera (印度英语 HD V3)` | `en-IN-Meera:DragonHDV3Neural` | `+5%` | 印度英语女声 HD V3，发音清晰自然，适合跨国团队印度口音听力适应训练 |

---

## 2. 已实测推荐音色目录（`eastus2` F0 · 24kHz）

### 2.1 美式英语 HD V3 / HD Latest / Omni（`en-US`，原生多语种中英混说）

| Azure Voice ID | 性别 | 模型系列 | 特点与推荐场景 |
| --- | --- | --- | --- |
| `en-US-Ava:DragonHDV3Neural` | Female | DragonHD V3 | 知性柔和，91 语种中英混说非常自然（默认首选） |
| `en-US-Jenny:DragonHDV3Neural` | Female | DragonHD V3 | 清亮甜美，91 语种中英混说，交互反馈轻快 |
| `en-US-Emma:DragonHDLatestNeural` | Female | DragonHD Latest | 沉稳播客感，91 语种，适合长段落技术总结 |
| `en-US-Aria:DragonHDLatestNeural` | Female | DragonHD Latest | 明快干练，专业汇报与技术评审质感 |
| `en-US-Bree:DragonHDLatestNeural` | Female | DragonHD Latest | 现代口语化，节奏轻松自然 |
| `en-US-Serena:DragonHDLatestNeural` | Female | DragonHD Latest | 温和平稳，长时间聆听不易疲劳 |
| `en-US-Phoebe:DragonHDLatestNeural` | Female | DragonHD Latest | 年轻活泼，口语表达有亲和力 |
| `en-US-Andrew:DragonHDV3Neural` | Male | DragonHD V3 | 温暖自然美式男声，91 语种中英混说 |
| `en-US-Brian:DragonHDOmniV2Neural` | Male | DragonHD Omni V2 | 沉稳清晰美式男声，适合深度技术讲解 |

### 2.2 中文 HD V3 / Omni / Flash / MAI-Voice 与角色扮演（`zh-CN`）

| Azure Voice ID | 性别 | 模型系列 | 特点、情绪风格（`--style`）与角色（`--role`） |
| --- | --- | --- | --- |
| `zh-CN-Xiaochen:DragonHDV3Neural` | Female | DragonHD V3 | 91 语种中英混说，自然口语质感，中文主力默认推荐 |
| `zh-CN-Xiaoyue:DragonHDOmniLatestNeural` | Female | DragonHD Omni | 90 语种中英混说，节奏干脆利落 |
| `zh-CN-Xiaoxiao:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 支持 15 种情绪风格：`chat`、`cheerful`、`voice-assistant`、`comforting`、`gentle`、`whispering` 等 |
| `zh-CN-Xiaoxiao2:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 支持 20 种细腻情绪：`cheerful`、`affectionate`、`curious`、`encouraging`、`story-telling` 等 |
| `zh-CN-Xiaohan:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 温柔细腻，支持 9 种风格含 `gentle`、`affectionate`、`cheerful` |
| `zh-CN-Xiaorou:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 柔和自然，日常陪伴感强 |
| `zh-CN-Xiaoyi:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 灵动轻快，支持 9 种风格含 `gentle`、`cute`、`cheerful` |
| `zh-CN-Xiaoke:DragonHDFlashLatestNeural` | Female | DragonHD Flash | 清甜声线，支持 8 种风格含 `cute`、`whispering` |
| `zh-CN-Mei:MAI-Voice-2.1-Flash` | Female | MAI-Voice 2.1 Flash | 超低延迟（实测约 `0.68s`），支持 18 种风格含 `happy`、`softvoice`、`whispering` |
| `zh-CN-Mei:MAI-Voice-2.1` | Female | MAI-Voice 2.1 | 高表现力版本，支持同套 18 种风格 |
| `zh-CN-XiaomoNeural` | Female | Standard Neural | 支持 **`RolePlayList` 8 种角色扮演**：`YoungAdultFemale`、`YoungAdultMale`、`OlderAdultFemale`、`OlderAdultMale`、`SeniorFemale`、`SeniorMale`、`Girl`、`Boy` + 12 种情绪风格（如 `cheerful`、`gentle`、`calm`） |
| `zh-CN-Yunfan:DragonHDLatestNeural` | Male | DragonHD Latest | 91 语种中英混说男声，清朗自然 |
| `zh-CN-Yunqi:DragonHDOmniLatestNeural` | Male | DragonHD Omni | 90 语种中英混说男声，语速与停顿克制稳重 |
| `zh-CN-Yunxi:DragonHDFlashLatestNeural` | Male | DragonHD Flash | 阳光青年男声，支持 11 种情绪风格 |

### 2.3 印度英语 HD V3 / HD Latest / MAI-Voice（`en-IN`，`eastus2` 实测 27 个可用）

适合跨国工程团队日常会议、架构评审与印度口音英语听力训练：

| Azure Voice ID | 性别 | 模型系列 | 特点与实测延迟 |
| --- | --- | --- | --- |
| `en-IN-Meera:DragonHDV3Neural` | Female | DragonHD V3 | 清晰自然，接近真实职场印度英语，实测约 `0.90s`（默认 `meera` 预设） |
| `en-IN-Diya:DragonHDV3Neural` | Female | DragonHD V3 | 语调柔和流畅的印度英语女声 |
| `en-IN-Arjun:DragonHDV3Neural` | Male | DragonHD V3 | 沉稳干练的印度英语男声，实测约 `0.81s`（适合作为职场男声对照） |
| `en-IN-Priya:MAI-Voice-2.1-Flash` | Female | MAI-Voice 2.1 Flash | 极速响应，实测约 `0.56s`，快节奏问答体验极佳 |
| `en-IN-Dhruv:MAI-Voice-2.1-Flash` | Male | MAI-Voice 2.1 Flash | 极速响应男声，实测约 `0.64s` |
| `en-IN-Neerja:DragonHDLatestNeural` | Female | DragonHD Latest | 91 语种多语种能力，兼顾中英/印英切换 |
| `en-IN-Aarti:DragonHDLatestNeural` | Female | DragonHD Latest | 91 语种多语种，吐字清晰 |
| `en-IN-Lavanya:DragonHDLatestNeural` | Female | DragonHD Latest | 91 语种多语种，风格自然亲和 |
| `en-IN-NeerjaNeural` | Female | Standard Neural | 支持情绪风格：`newscast`、`cheerful`、`empathetic` |

---

## 3. Azure Speech `F0` 免费层 vs `S0` 付费层对比

| 维度 | `F0`（Free 免费层） | `S0`（Standard 付费层） |
| --- | --- | --- |
| **可用音色与角色列表** | **完全一致**（DragonHD V3 / Omni / Flash / MAI-Voice 2.1 / 情绪风格 / `RolePlayList` 全部可用） | **完全一致** |
| **音质格式** | 支持 `riff-24khz-16bit-mono-pcm`（24kHz 高清） | 支持 `riff-24khz-16bit-mono-pcm`（24kHz 高清） |
| **每月免费配额** | 50 万字符 Neural TTS + 5 小时 STT（个人日常开发极难用满） | 按实际用量计费，无月度硬封顶 |
| **并发限制** | 1 路并发（CodeWhisper Hub 内置 F0 单并发信号量与 429 自动退避） | 解除 1 路并发限制（高并发团队/压测适用） |
| **超额计费参考** | 不产生费用；额度耗尽自动降级为本地离线 SAPI5 | HD Neural 约 `$22 / 1M` 字符；Standard Neural 约 `$15 / 1M` 字符；Fast STT 约 `$0.36 / 小时` |

> **建议：** 个人单人使用直接保持 `sku: "F0"` 即可零费用畅享全部 24kHz DragonHD V3 / MAI-Voice 2.1 音色；只有需要多路并行合成或超出月度 50 万字符 / 5 小时额度时再升级 `S0`。

---

## 4. 四种切换音色与角色的方法

### 方法 1（最直观）：点击活跃态状态栏音色按钮（QuickPick 下拉选择）

- 语音模式处于活跃或暂停状态时，点击 VS Code 右下角状态栏的音色按钮（如 `$(account) Ava`、`$(account) 晓辰`、`$(account) Meera`），或打开命令面板运行 **`CodeWhisper: Select Voice`**（`codewhisper.selectVoice`），即弹出原生 VS Code QuickPick 列表并勾选当前生效音色。
- 选中任意预设后底层调用 `POST /control/voice`（`{"cycle": false, "preset_id": "<id>", "persist": true}`）：
  - **立刻热生效**：下一句 TTS 播报马上使用新音色，无需重启 Hub 或 VS Code。
  - **自动持久化**：新选中的音色会同步写回 `~/.codewhisper/config.json`，下次重启继续沿用。
  - **零多余打扰**：状态栏音色按钮随状态栏指示器一起仅在语音活跃/暂停态可见，语音空闲或 Hub 离线时完全隐藏；切换后短暂显示 `$(check) Voice: <预设标签>`（3 秒后自动消失）。

### 方法 2（最灵活）：命令行 `codewhisper set-voice` 指定任意音色、风格或角色

查看当前音色与所有预设：

```bash
codewhisper set-voice --list
```

切换到内置或自定义预设 ID：

```bash
codewhisper set-voice xiaochen
```

```bash
codewhisper set-voice meera
```

直接指定任意 Azure Voice ID（例如换为印度英语男声 Arjun）：

```bash
codewhisper set-voice en-IN-Arjun:DragonHDV3Neural
```

指定带情绪风格（`--style`）与角色扮演（`--role`）的音色（例如 `zh-CN-XiaomoNeural`）：

```bash
codewhisper set-voice zh-CN-XiaomoNeural --style cheerful --role Girl
```

指定 Flash 音色并叠加风格与语速：

```bash
codewhisper set-voice zh-CN-Xiaoxiao:DragonHDFlashLatestNeural --style gentle --rate "+3%"
```

> 提示：并非所有音色都支持 `mstts:express-as` 风格或 `role` 属性。DragonHD V3 系列本身已具备自然上下文韵律，通常留空 `style` 与 `role` 效果最自然；Flash / MAI-Voice / `XiaomoNeural` 等可按上表组合 `--style` 与 `--role`。

### 方法 3（先试听再决定）：命令行 `codewhisper audition` 现场盲测

使用内置默认对比列表试听：

```bash
codewhisper audition
```

指定想对比的若干音色并排试听：

```bash
codewhisper audition --voices en-US-Ava:DragonHDV3Neural,en-IN-Meera:DragonHDV3Neural
```

对比中文女声与印度英语男声：

```bash
codewhisper audition --voices zh-CN-Xiaochen:DragonHDV3Neural,zh-CN-Mei:MAI-Voice-2.1-Flash,en-IN-Arjun:DragonHDV3Neural
```

### 方法 4（自定义状态栏 QuickPick 预设列表）：编辑 `~/.codewhisper/config.json`

打开 `~/.codewhisper/config.json`，修改 `azure.voice_presets` 数组即可完全自定义状态栏 QuickPick 音色选择器与 `POST /control/voice` 展示的音色、标签、风格、角色与语速。下方是一个包含美式英语、中文、印度英语男声和角色扮演的 4 预设示例：

```json
{
  "azure": {
    "region": "eastus2",
    "sku": "F0",
    "tts_output_format": "riff-24khz-16bit-mono-pcm",
    "default_voice": "en-US-Ava:DragonHDV3Neural",
    "coach_voice": "en-US-Ava:DragonHDV3Neural",
    "voice_style": "",
    "voice_role": "",
    "speech_rate": "+5%",
    "voice_presets": [
      {
        "id": "ava",
        "label": "Ava (美式 HD V3)",
        "voice": "en-US-Ava:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%"
      },
      {
        "id": "xiaochen",
        "label": "晓辰 (中文 HD V3)",
        "voice": "zh-CN-Xiaochen:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%"
      },
      {
        "id": "meera",
        "label": "Meera (印度英语 HD V3)",
        "voice": "en-IN-Meera:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%"
      },
      {
        "id": "arjun",
        "label": "Arjun (印度男声 HD V3)",
        "voice": "en-IN-Arjun:DragonHDV3Neural",
        "style": "",
        "role": "",
        "rate": "+5%"
      }
    ]
  }
}
```

保存后重启 Hub（`codewhisper stop-hub && codewhisper start-hub --background`），之后点击状态栏音色按钮（或运行 `CodeWhisper: Select Voice`）即可看到并一键切换新列表中的全部预设。

---

## 5. 相关文档

- 跨设备安装与迁移指南：[docs/setup-guide.md](setup-guide.md)
- 系统架构与状态机详解：[docs/architecture.md](architecture.md)
- 项目总览与快捷键速查：[README.md](../README.md)
