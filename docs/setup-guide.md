# CodeWhisper V2 跨环境 / 新机器完整安装与迁移指南

本指南覆盖在全新 **Windows 本机**、**云端 Dev Box（RDP）** 或 **macOS** 环境中从零部署 CodeWhisper V2，以及复用你已有的 **Azure AI Speech F0 免费账号** 进行无痛迁移的完整步骤。

---

## 1. 环境前置要求

| 组件 | 要求 | 说明 |
| --- | --- | --- |
| **Python** | `3.11` – `3.13`（推荐 `3.12`） | 建议使用 [`uv`](https://docs.astral.sh/uv/) 创建独立 `.venv` |
| **VS Code** | `>= 1.90.0` | 并安装官方 `Claude Code` 扩展（`anthropic.claude-code`） |
| **音频设备** | 可用麦克风 + 扬声器 / 耳机 | Dev Box / RDP 场景请开启远程音频播放与录音重定向 |
| **Azure AI Speech F0** | 已有或新建免费层 Speech 资源 | 推荐区域 `eastus2`，免费层支持全部 24kHz HD V3 音色 |
| **Node.js**（可选） | `>= 18` | 仅运行扩展单测时需要；日常打包 `.vsix` 与运行均**无需 Node/npm** |

---

## 2. 克隆代码并安装虚拟环境

### Windows（PowerShell / Git Bash）

```bash
git clone -b v2-voice-hub https://github.com/jianqiaojia/CodeWhisper.git CodeWhisper
```

进入仓库目录并创建 Python 3.12 虚拟环境与可编辑安装：

```bash
cd CodeWhisper
```

```bash
uv venv --python 3.12 .venv
```

```bash
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
```

> 如未安装 `uv`，也可用标准 `python -m venv .venv` 加 `.venv/Scripts/python.exe -m pip install -e ".[dev]"`。

### macOS

```bash
git clone -b v2-voice-hub https://github.com/jianqiaojia/CodeWhisper.git CodeWhisper
```

```bash
cd CodeWhisper
```

```bash
uv venv --python 3.12 .venv
```

```bash
uv pip install --python .venv/bin/python -e ".[dev]"
```

> macOS 首次启用语音模式时，请在“系统设置 -> 隐私与安全性 -> 麦克风”中允许 VS Code / Terminal 使用麦克风；若缺少 PortAudio 运行库，先执行 `brew install portaudio`。

---

## 3. 复用已有 Azure AI Speech F0 账号（两种零密钥落盘方式）

**安全原则：** 切勿把 Azure Speech Key、Subscription ID 或配置文件提交到 Git 仓库。CodeWhisper 仅在运行时从内存读取凭据，并在 Hub 内交换为 10 分钟短期 STS 令牌（每 8 分钟自动刷新）。

先复制示例配置到用户目录：

### Windows（Git Bash / POSIX Shell）

```bash
mkdir -p ~/.codewhisper && cp config.example.json ~/.codewhisper/config.json
```

### Windows（PowerShell）

```powershell
New-Item -ItemType Directory -Force "$HOME\.codewhisper" | Out-Null; Copy-Item .\config.example.json "$HOME\.codewhisper\config.json"
```

### macOS

```bash
mkdir -p ~/.codewhisper && cp config.example.json ~/.codewhisper/config.json
```

然后按下面任一方式接入你的 Azure Speech F0 资源：

### 方式 A（推荐，最简单）：环境变量 `AZURE_SPEECH_KEY` + `AZURE_SPEECH_REGION`

无需在新机器安装或登录 Azure CLI，直接将已有 Speech 资源的 Key 和 Region 设为**用户级环境变量**：

- **Windows（PowerShell，永久生效，设置后重启终端与 VS Code）：**

```powershell
[Environment]::SetEnvironmentVariable("AZURE_SPEECH_KEY", "<YOUR_SPEECH_KEY>", "User")
```

```powershell
[Environment]::SetEnvironmentVariable("AZURE_SPEECH_REGION", "eastus2", "User")
```

- **macOS（`~/.zshrc`，生效前执行 `source ~/.zshrc`）：**

```bash
export AZURE_SPEECH_KEY="<YOUR_SPEECH_KEY>"
```

```bash
export AZURE_SPEECH_REGION="eastus2"
```

同时确认 `~/.codewhisper/config.json` 中 `azure.region` 与你的资源区域一致（如 `"eastus2"`），`azure.sku` 保持 `"F0"`。

### 方式 B（免手动复制 Key）：隔离目录 `AZURE_CONFIG_DIR` + Azure CLI

如果你更希望通过个人 Azure CLI 会话自动拉取密钥（与公司/工作 `az` 账号完全隔离，互不串号）：

1. 在新机器安装 Azure CLI，并用独立目录登录你的个人订阅：

- **Windows（Git Bash）：**

```bash
AZURE_CONFIG_DIR="$HOME/.azure-personal" az login --use-device-code
```

- **Windows（PowerShell）：**

```powershell
$env:AZURE_CONFIG_DIR = "$HOME\.azure-personal"; az login --use-device-code
```

- **macOS：**

```bash
AZURE_CONFIG_DIR="$HOME/.azure-personal" az login --use-device-code
```

2. 在 `~/.codewhisper/config.json` 的 `azure` 段填写对应字段：

```json
{
  "azure": {
    "region": "eastus2",
    "resource_group": "<YOUR_AZURE_RESOURCE_GROUP>",
    "account_name": "<YOUR_SPEECH_RESOURCE_NAME>",
    "subscription_id": "<YOUR_AZURE_SUBSCRIPTION_ID>",
    "azure_config_dir": "~/.azure-personal",
    "sku": "F0",
    "tts_output_format": "riff-24khz-16bit-mono-pcm",
    "default_voice": "en-US-Ava:DragonHDV3Neural",
    "coach_voice": "en-US-Ava:DragonHDV3Neural",
    "voice_style": "",
    "voice_role": "",
    "speech_rate": "+5%"
  }
}
```

> **提示：** 如果你还没有创建过 Azure Speech F0 资源，可在个人订阅下执行一条 CLI 命令免费创建（每订阅允许 1 个 F0 Speech 实例）：
>
> ```bash
> AZURE_CONFIG_DIR="$HOME/.azure-personal" az cognitiveservices account create --name "<YOUR_SPEECH_RESOURCE_NAME>" --resource-group "<YOUR_AZURE_RESOURCE_GROUP>" --kind SpeechServices --sku F0 --location eastus2 --yes
> ```

---

## 4. 一键接入 Claude Code（MCP + Hooks + Permissions + `/voice` Skill）

先预览即将合并的配置（不会改动任何文件）：

### Windows

```bash
.venv/Scripts/codewhisper.exe install-claude --dry-run
```

### macOS

```bash
.venv/bin/codewhisper install-claude --dry-run
```

确认无误后执行正式安装（会自动为既有配置生成带时间戳的 `.bak` 备份）：

### Windows

```bash
.venv/Scripts/codewhisper.exe install-claude
```

### macOS

```bash
.venv/bin/codewhisper install-claude
```

该命令会自动完成以下 4 项集成，**换新机器无需手写任何 JSON 或手动拷贝 Skill**：

1. **`~/.claude.json`**：注册 `mcpServers.codewhisper`（指向当前 `.venv` 的 `codewhisper-mcp`）。
2. **`~/.claude/settings.json`**：
   - 合并 `env.MCP_TOOL_TIMEOUT=300000`（支撑 180 秒统一暂停挂起上限）。
   - 自动放行 5 个 `mcp__codewhisper__*` 工具权限（免反复弹窗确认）。
   - 注册非阻塞 `Stop` 与 `Notification` Hooks（`<5ms` 快速跳过未开启语音的普通对话）。
3. **`~/.claude/skills/voice/SKILL.md`**：自动安装随仓库内置的 `/voice` 技能文件，使你在任意 Claude Code 窗口输入 `/voice` 或按 `Alt+Q` 即可直接进入双语语音对话 + 英语口语教练模式。
4. **幂等更新：** 后续若移动仓库路径或升级版本，重新运行 `codewhisper install-claude` 即可就地刷新 MCP 与 Hook 路径（默认保留已有自定义 `/voice` Skill 且绝不覆盖软链/Junction；如需强制覆盖普通文件型内置 Skill，显式附加 `--update-skill`）。

---

## 5. 离线打包并安装 VS Code 伴侣扩展（`.vsix`）

扩展位于 `vscode-extension/`，零外部依赖，**无需安装 npm 或 `vsce`**，直接使用仓库自带的 Python 打包脚本即可：

### Windows

```bash
.venv/Scripts/python.exe vscode-extension/scripts/package_vsix.py
```

```bash
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.4.vsix --force
```

### macOS

```bash
.venv/bin/python vscode-extension/scripts/package_vsix.py
```

```bash
code --install-extension vscode-extension/dist/codewhisper-voice-0.2.4.vsix --force
```

安装完成后，**重启（或 Reload Window）所有 VS Code 窗口**，让新的 MCP Server、Hooks 与 `codewhisper-voice` 伴侣扩展一并生效。

---

## 6. 迁移旧机器配置清单（从 A 机器迁到 B 机器）

只需迁移以下 1 个非密钥配置文件（以及如采用方式 B 时的隔离 CLI 登录）：

| 项目 | 是否需要拷贝 | 说明 |
| --- | --- | --- |
| `~/.codewhisper/config.json` | 推荐拷贝（按需改路径） | 保留你的 `azure.voice_presets`、语速、VAD 阈值、打断灵敏度等个性化参数；若换了操作系统或用户名，检查 `azure_config_dir` 路径 |
| `~/.codewhisper/hub.token` / `hub.json` | **不要拷贝** | 运行时自动生成、绑定本机单实例 PID 与每用户 32B 随机令牌 |
| `~/.claude.json` / `~/.claude/settings.json` | **不要直接覆盖** | 在新机器直接运行 `codewhisper install-claude`，自动写入新机器 `.venv` 绝对路径 |
| `~/.claude/skills/voice/SKILL.md` | **无需手动拷贝** | `codewhisper install-claude` 自动从仓库安装最新版本 |

---

## 7. 安装后验证清单（Verification Checklist）

按顺序执行以下 5 项检查，全部通过即代表新环境完全就绪：

1. **全量体检（Python 依赖、音频设备、Azure F0、本地摘要器与 Hub 状态）：**

```bash
codewhisper doctor
```

2. **端到端云端语音往返自检（TTS -> 内存 WAV -> STT + 英语发音评测，无需对着麦克风说话）：**

```bash
codewhisper test-speech --coach
```

3. **后台启动 Voice Hub 并确认状态：**

```bash
codewhisper start-hub --background
```

```bash
codewhisper status
```

4. **验证扩展、快捷键与状态栏音色选择器（VS Code 内）：**
   - 打开任意工作区与 Claude Code 面板，确认标题栏只出现 **1 个** 动态 `🎙` 按钮（无多余按钮），且空闲态右下角状态栏不显示语音或音色图标。
   - 按 **`Alt+Q`**（或点击 `🎙`），当前标签页直接启动 `/voice` 并开始播报与收音；此时右下角状态栏同步显示语音状态与当前音色（如 `$(account) Ava`），播报中途再按 `Alt+Q` 应立即切停播报并转入 `Listening`。
   - 语音活跃态下点击右下角状态栏的音色按钮（如 `$(account) Ava`），在弹出的原生 QuickPick 中选择 `晓辰 (中文 HD V3)` 或 `Meera (印度英语 HD V3)`，状态栏立即更新且下一句播报实时切换音色。

5. **查看并试听音色（可选）：**

```bash
codewhisper set-voice --list
```

```bash
codewhisper audition --voices en-US-Ava:DragonHDV3Neural,zh-CN-Xiaochen:DragonHDV3Neural,en-IN-Meera:DragonHDV3Neural
```

---

## 8. 常见问题排错（Troubleshooting）

### 8.1 云端 Dev Box / RDP 找不到麦克风或扬声器

- 在本地“远程桌面连接（mstsc）” -> **本地资源** -> **远程音频 -> 设置** 中，同时勾选：
  - 远程音频播放：**在此计算机上播放**
  - 远程音频录制：**从此计算机录制**
- 若 RDP 中途重连导致音频设备句柄失效，CodeWhisper 会在下次 `PortAudioError` 时自动重建 PortAudio；也可运行 `codewhisper doctor` 检查是否已识别 `Remote Audio`。

### 8.2 执行 `CodeWhisper: Select Voice` 提示 `CodeWhisper Hub offline`

- 状态栏音色选择器仅在语音模式活跃/暂停时自动出现；如果在尚未启动过语音的全新会话里通过命令面板运行 `CodeWhisper: Select Voice`，先按一次 `Alt+Q` 启动语音，或在终端运行：

```bash
codewhisper start-hub --background
```

### 8.3 `Alt+Q` 与其他 VS Code 插件快捷键冲突

- 在 VS Code 打开 **Keyboard Shortcuts**（`Ctrl+K Ctrl+S`），搜索 `codewhisper.toggleVoice`（如需也可为 `codewhisper.selectVoice` 自行绑定快捷键），即可自由改键。

### 8.4 `codewhisper doctor` 显示 Azure 不可用并降级为 `local_fallback`

- **使用方式 A（环境变量）时：** 确认 VS Code 是在设置 `AZURE_SPEECH_KEY` 之后重新启动的（否则旧进程拿不到新环境变量）。
- **使用方式 B（`AZURE_CONFIG_DIR`）时：** 手动验证个人 CLI 会话是否过期：

```bash
AZURE_CONFIG_DIR="$HOME/.azure-personal" az account show -o table
```

- 如果提示令牌过期，重新执行一次 `az login --use-device-code` 后重启 Hub：

```bash
codewhisper stop-hub && codewhisper start-hub --background
```

### 8.5 外放扬声器播报时发生自打断，或耳机开口打断不灵敏

- 默认 `"barge_in_mode": "auto"` 会针对每句播报实时测量扬声器回声比：外放自动防自打断（此时随时按 `Alt+Q` 可 `<30ms` 手动打断并立即转入收音），佩戴耳机或启用硬件 AEC 时自动保留全双工开口打断。
- 若需强行固定模式，可在 `~/.codewhisper/config.json` 的 `audio` 段调整 `"barge_in_mode"` 为 `"always"` 或 `"off"`。

### 8.6 查看详细运行日志

- MCP Bridge 日志位于 `~/.codewhisper/logs/bridge.log`（Bridge 严格不向 `stdout` 输出任何日志，避免破坏 MCP stdio JSON-RPC）。
- 如需前台实时观察 Hub 日志：

```bash
codewhisper stop-hub && codewhisper start-hub
```

---

## 9. 相关文档

- 24kHz HD 音色、角色扮演与切换速查：[docs/voices.md](voices.md)
- 系统架构、命名管道时序与状态机图解：[docs/architecture.md](architecture.md)
- 项目首页：[README.md](../README.md)
