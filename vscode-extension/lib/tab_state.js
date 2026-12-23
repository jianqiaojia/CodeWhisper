"use strict";

/**
 * Pure, dependency-free state helpers for the CodeWhisper VS Code companion.
 * No `vscode` module import so every transition is directly unit-testable with `node --test`.
 */

const CLAUDE_PANEL_VIEW_TYPE_TOKEN = "claudeVSCodePanel";

const DEFAULT_VOICE_PRESETS = [
  {
    id: "ava",
    label: "Ava (美式 HD V3)",
    voice: "en-US-Ava:DragonHDV3Neural",
    style: "",
    role: "",
    rate: "+5%",
  },
  {
    id: "xiaochen",
    label: "晓辰 (中文 HD V3)",
    voice: "zh-CN-Xiaochen:DragonHDV3Neural",
    style: "",
    role: "",
    rate: "+5%",
  },
  {
    id: "meera",
    label: "Meera (印度英语 HD V3)",
    voice: "en-IN-Meera:DragonHDV3Neural",
    style: "",
    role: "",
    rate: "+5%",
  },
];

/**
 * Extract a compact voice display name for the active-only Status Bar item.
 *
 * Examples:
 * - "Ava (美式 HD V3)" -> "Ava"
 * - "晓辰 (中文 HD V3)" -> "晓辰"
 * - "Meera (印度英语 HD V3)" -> "Meera"
 * - "zh-CN-XiaomoNeural" -> "Xiaomo"
 * - "en-US-Ava:DragonHDV3Neural" -> "Ava"
 *
 * @param {any | null | undefined} status
 * @returns {string}
 */
function formatVoiceShortName(status) {
  if (!status || typeof status !== "object") {
    return "Voice";
  }

  const rawLabel =
    typeof status.current_voice_label === "string" ? status.current_voice_label.trim() : "";
  const rawVoice =
    typeof status.current_voice === "string" ? status.current_voice.trim() : "";

  if (rawLabel) {
    const parenIdx = rawLabel.search(/[(\uff08]/);
    if (parenIdx > 0) {
      const prefix = rawLabel.slice(0, parenIdx).trim();
      if (prefix) {
        return prefix;
      }
    }
    // If label is not just a raw Azure ShortName, return it directly.
    if (!/^[a-z]{2,3}-[A-Z]{2,4}-/.test(rawLabel)) {
      return rawLabel;
    }
  }

  const azureName = rawVoice || rawLabel;
  if (azureName) {
    const stripped = azureName
      .replace(/^[a-z]{2,3}-[A-Z]{2,4}-/, "")
      .replace(/:.*$/, "")
      .replace(/(?:MultilingualNeural|Neural)$/, "")
      .trim();
    if (stripped) {
      return stripped;
    }
    return azureName;
  }

  return "Voice";
}

/**
 * Build VS Code QuickPick items for the active-only Status Bar voice selector.
 *
 * @param {any | null | undefined} status
 * @returns {Array<{
 *   label: string,
 *   description: string,
 *   detail?: string,
 *   presetId: string,
 *   voice: string,
 *   rawLabel: string,
 *   isActive: boolean
 * }>}
 */
function buildVoicePickerItems(status) {
  const safeStatus = status && typeof status === "object" ? status : {};
  const rawPresets =
    Array.isArray(safeStatus.voice_presets) && safeStatus.voice_presets.length > 0
      ? safeStatus.voice_presets
      : DEFAULT_VOICE_PRESETS;

  const currentPresetId = normalizeLabel(safeStatus.current_voice_preset_id);
  const currentVoice = normalizeLabel(safeStatus.current_voice);
  const currentVoiceRaw =
    typeof safeStatus.current_voice === "string" ? safeStatus.current_voice.trim() : "";
  const currentVoiceLabelRaw =
    typeof safeStatus.current_voice_label === "string"
      ? safeStatus.current_voice_label.trim()
      : "";

  let matchedAny = false;
  const items = [];

  for (const rawPreset of rawPresets) {
    if (!rawPreset || typeof rawPreset !== "object") {
      continue;
    }
    const presetId = typeof rawPreset.id === "string" ? rawPreset.id.trim() : "";
    const voice = typeof rawPreset.voice === "string" ? rawPreset.voice.trim() : "";
    const rawLabel =
      (typeof rawPreset.label === "string" && rawPreset.label.trim()) || voice || presetId;
    if (!rawLabel && !voice) {
      continue;
    }

    const style = typeof rawPreset.style === "string" ? rawPreset.style.trim() : "";
    const role = typeof rawPreset.role === "string" ? rawPreset.role.trim() : "";

    let isActive = false;
    if (currentPresetId) {
      isActive = normalizeLabel(presetId) === currentPresetId;
    } else if (currentVoice) {
      isActive = normalizeLabel(voice) === currentVoice;
    }
    if (isActive) {
      matchedAny = true;
    }

    const extraParts = [];
    if (style) {
      extraParts.push(`style: ${style}`);
    }
    if (role) {
      extraParts.push(`role: ${role}`);
    }

    items.push({
      label: `${isActive ? "$(check)" : "$(blank)"} ${rawLabel}`,
      description: voice,
      detail: extraParts.length ? extraParts.join(" · ") : undefined,
      presetId,
      voice,
      rawLabel,
      isActive,
    });
  }

  if (currentVoiceRaw && !matchedAny) {
    const customLabel = currentVoiceLabelRaw || currentVoiceRaw;
    items.unshift({
      label: `$(check) ${customLabel}`,
      description: `${currentVoiceRaw} (Current)`,
      detail: undefined,
      presetId: "",
      voice: currentVoiceRaw,
      rawLabel: customLabel,
      isActive: true,
    });
  }

  return items;
}

/**
 * Normalize a filesystem path for cross-platform case-insensitive comparison on Windows
 * while keeping POSIX paths cleanly canonicalized.
 *
 * @param {string | undefined | null} rawPath
 * @returns {string}
 */
function normalizePath(rawPath) {
  if (typeof rawPath !== "string") {
    return "";
  }
  let cleaned = rawPath.trim();
  if (!cleaned) {
    return "";
  }
  cleaned = cleaned.replace(/\//g, "\\").replace(/\\+$/, "");
  // Keep root drive slash like "C:\" if stripping trailing slashes left "C:"
  if (/^[a-zA-Z]:$/.test(cleaned)) {
    cleaned += "\\";
  }
  return cleaned.toLowerCase();
}

/**
 * Normalize a workspace or tab label for case-insensitive matching.
 *
 * @param {string | undefined | null} value
 * @returns {string}
 */
function normalizeLabel(value) {
  if (typeof value !== "string") {
    return "";
  }
  return value.trim().toLowerCase();
}

/**
 * Detect whether a VS Code Tab object represents a Claude Code editor webview panel.
 * On VS Code 1.150+ with anthropic.claude-code 2.1.x, `tab.input` is a TabInputWebview
 * whose `viewType` is `"mainThreadWebview-claudeVSCodePanel"`.
 *
 * @param {any} tab
 * @returns {boolean}
 */
function isClaudePanelTab(tab) {
  if (!tab || typeof tab !== "object") {
    return false;
  }
  const input = tab.input;
  if (!input || typeof input !== "object") {
    return false;
  }
  const viewType = input.viewType;
  if (typeof viewType !== "string" || !viewType) {
    return false;
  }
  return viewType.includes(CLAUDE_PANEL_VIEW_TYPE_TOKEN);
}

/**
 * Compute a Claude panel visibility and multi-tab snapshot from VS Code's `window.tabGroups`.
 *
 * @param {{ activeTabGroup?: any, all?: any[] } | null | undefined} tabGroups
 * @param {boolean} windowFocused
 * @param {string} [lastActiveClaudeTabLabel=""]
 * @returns {{
 *   window_focused: boolean,
 *   has_claude_tabs: boolean,
 *   claude_visible: boolean,
 *   active_claude_tab_label: string,
 *   visible_claude_tabs: string[],
 *   all_claude_tab_labels: string[],
 *   nextLastActiveClaudeTabLabel: string
 * }}
 */
function computeClaudeTabSnapshot(tabGroups, windowFocused, lastActiveClaudeTabLabel = "") {
  const groups = tabGroups && Array.isArray(tabGroups.all) ? tabGroups.all : [];
  const allClaudeTabLabels = [];
  const seenAll = new Set();
  const visibleClaudeTabs = [];
  const seenVisible = new Set();

  for (const group of groups) {
    if (!group || typeof group !== "object") {
      continue;
    }
    const tabs = Array.isArray(group.tabs) ? group.tabs : [];
    for (const tab of tabs) {
      if (!isClaudePanelTab(tab)) {
        continue;
      }
      const label = typeof tab.label === "string" ? tab.label.trim() : "";
      if (label && !seenAll.has(label)) {
        seenAll.add(label);
        allClaudeTabLabels.push(label);
      }
    }
    if (isClaudePanelTab(group.activeTab)) {
      const activeLabel = typeof group.activeTab.label === "string" ? group.activeTab.label.trim() : "";
      if (activeLabel && !seenVisible.has(activeLabel)) {
        seenVisible.add(activeLabel);
        visibleClaudeTabs.push(activeLabel);
      }
      if (activeLabel && !seenAll.has(activeLabel)) {
        seenAll.add(activeLabel);
        allClaudeTabLabels.push(activeLabel);
      }
    }
  }

  let activeClaudeTabLabel = "";
  const activeGroupTab = tabGroups && tabGroups.activeTabGroup ? tabGroups.activeTabGroup.activeTab : null;
  if (isClaudePanelTab(activeGroupTab)) {
    activeClaudeTabLabel = typeof activeGroupTab.label === "string" ? activeGroupTab.label.trim() : "";
  }

  const prevLabel = typeof lastActiveClaudeTabLabel === "string" ? lastActiveClaudeTabLabel.trim() : "";
  if (!activeClaudeTabLabel && prevLabel && visibleClaudeTabs.includes(prevLabel)) {
    activeClaudeTabLabel = prevLabel;
  }
  if (!activeClaudeTabLabel && visibleClaudeTabs.length > 0) {
    activeClaudeTabLabel = visibleClaudeTabs[0];
  }

  const nextLastActiveClaudeTabLabel = activeClaudeTabLabel || (allClaudeTabLabels.includes(prevLabel) ? prevLabel : "");

  return {
    window_focused: Boolean(windowFocused),
    has_claude_tabs: allClaudeTabLabels.length > 0,
    claude_visible: visibleClaudeTabs.length > 0,
    active_claude_tab_label: activeClaudeTabLabel,
    visible_claude_tabs: visibleClaudeTabs,
    all_claude_tab_labels: allClaudeTabLabels,
    nextLastActiveClaudeTabLabel,
  };
}

/**
 * Build the exact Frozen Wire Contract payload for `POST /control/vscode-focus`.
 *
 * @param {{
 *   windowId: string,
 *   workspacePath: string,
 *   workspaceName: string,
 *   snapshot: ReturnType<typeof computeClaudeTabSnapshot>,
 *   overlaySuppressed?: boolean
 * }} params
 */
function buildVSCodeFocusPayload({
  windowId,
  workspacePath,
  workspaceName,
  snapshot,
  overlaySuppressed = true,
}) {
  return {
    window_id: String(windowId || ""),
    workspace_path: String(workspacePath || ""),
    workspace_name: String(workspaceName || ""),
    window_focused: Boolean(snapshot && snapshot.window_focused),
    has_claude_tabs: Boolean(snapshot && snapshot.has_claude_tabs),
    claude_visible: Boolean(snapshot && snapshot.claude_visible),
    active_claude_tab_label: String((snapshot && snapshot.active_claude_tab_label) || ""),
    visible_claude_tabs: Array.isArray(snapshot && snapshot.visible_claude_tabs)
      ? [...snapshot.visible_claude_tabs]
      : [],
    all_claude_tab_labels: Array.isArray(snapshot && snapshot.all_claude_tab_labels)
      ? [...snapshot.all_claude_tab_labels]
      : [],
    overlay_suppressed: Boolean(overlaySuppressed),
  };
}

/**
 * Check whether a Hub SessionInfo belongs to the current VS Code workspace
 * (supporting both single-root and multi-root workspaces).
 *
 * @param {any} session
 * @param {{
 *   workspacePath?: string,
 *   workspaceName?: string,
 *   workspacePaths?: string[],
 *   workspaceNames?: string[]
 * }} workspace
 * @returns {boolean}
 */
function sessionMatchesWorkspace(session, workspace) {
  if (!session || typeof session !== "object" || !workspace || typeof workspace !== "object") {
    return false;
  }

  const candidatePaths = [];
  if (typeof workspace.workspacePath === "string" && workspace.workspacePath) {
    candidatePaths.push(workspace.workspacePath);
  }
  if (Array.isArray(workspace.workspacePaths)) {
    for (const p of workspace.workspacePaths) {
      if (typeof p === "string" && p) {
        candidatePaths.push(p);
      }
    }
  }

  const sessPath = normalizePath(session.cwd);
  if (sessPath) {
    for (const rawWsPath of candidatePaths) {
      const wsPath = normalizePath(rawWsPath);
      if (!wsPath) {
        continue;
      }
      if (wsPath === sessPath) {
        return true;
      }
      // Support subfolder match in case Claude was launched in a subdirectory of the workspace
      const prefix = wsPath.endsWith("\\") ? wsPath : wsPath + "\\";
      if (sessPath.startsWith(prefix)) {
        return true;
      }
    }
  }

  const candidateNames = [];
  if (typeof workspace.workspaceName === "string" && workspace.workspaceName) {
    candidateNames.push(workspace.workspaceName);
  }
  if (Array.isArray(workspace.workspaceNames)) {
    for (const name of workspace.workspaceNames) {
      if (typeof name === "string" && name) {
        candidateNames.push(name);
      }
    }
  }

  const sessName = normalizeLabel(session.workspace_name);
  if (sessName) {
    for (const rawWsName of candidateNames) {
      const wsName = normalizeLabel(rawWsName);
      if (wsName && wsName === sessName) {
        return true;
      }
    }
  }

  return false;
}

/**
 * Return true iff a Hub session is actively enrolled in voice mode.
 * Standby sessions auto-registered at MCP startup carry `enrolled_voice: false`
 * and must always be ignored by workspace session selection and UI state helpers.
 *
 * @param {any} session
 * @returns {boolean}
 */
function isEnrolledVoiceSession(session) {
  if (!session || typeof session !== "object") {
    return false;
  }
  return session.enrolled_voice !== false;
}

/**
 * Pick the highest-priority enrolled session for the current workspace.
 * Priority:
 *  1. Matching `tab_label` == `activeClaudeTabLabel` (if non-empty)
 *  2. If `activeClaudeTabLabel` is non-empty and unmatched, restrict fallback ONLY to
 *     unbound sessions (`!normalizeLabel(s.tab_label)`). If all enrolled workspace sessions
 *     are already bound to other tabs, return `null` (matches Hub's exact routing rule).
 *  3. Hub's `active_session_id` (within candidate pool)
 *  4. Session in `speaking` or `listening`
 *  5. Session in `parked`
 *  6. Session in `busy`
 *  7. Most recently active (`last_converse_ts` / `last_seen_ts`) enrolled session in workspace
 *
 * @param {any} status - Hub `/status` response
 * @param {{
 *   workspacePath?: string,
 *   workspaceName?: string,
 *   workspacePaths?: string[],
 *   workspaceNames?: string[]
 * }} workspace
 * @param {string} [activeClaudeTabLabel=""]
 * @returns {any | null}
 */
function findWorkspaceSession(status, workspace, activeClaudeTabLabel = "") {
  if (!status || !Array.isArray(status.sessions)) {
    return null;
  }
  const enrolled = status.sessions.filter(
    (s) => isEnrolledVoiceSession(s) && sessionMatchesWorkspace(s, workspace)
  );
  if (enrolled.length === 0) {
    return null;
  }

  let candidates = enrolled;
  const wantedTab = normalizeLabel(activeClaudeTabLabel);
  if (wantedTab) {
    const tabMatch = enrolled.find((s) => normalizeLabel(s.tab_label) === wantedTab);
    if (tabMatch) {
      return tabMatch;
    }
    candidates = enrolled.filter((s) => !normalizeLabel(s.tab_label));
    if (candidates.length === 0) {
      return null;
    }
  }

  const activeId = status.active_session_id;
  if (activeId) {
    const activeMatch = candidates.find((s) => s.session_id === activeId);
    if (activeMatch) {
      return activeMatch;
    }
  }

  const stateRank = {
    speaking: 0,
    listening: 1,
    parked: 2,
    busy: 3,
    idle: 4,
  };

  const sorted = [...candidates].sort((a, b) => {
    const ra = Object.prototype.hasOwnProperty.call(stateRank, a.state) ? stateRank[a.state] : 99;
    const rb = Object.prototype.hasOwnProperty.call(stateRank, b.state) ? stateRank[b.state] : 99;
    if (ra !== rb) {
      return ra - rb;
    }
    const ta = Number(a.last_converse_ts || a.last_seen_ts || 0);
    const tb = Number(b.last_converse_ts || b.last_seen_ts || 0);
    return tb - ta;
  });

  return sorted[0] || null;
}

/**
 * Derive minimal UI presentation state (title-bar icon context keys + active-only Status Bar)
 * for the current VS Code window from Hub `/status`.
 *
 * Non-voice windows (no enrolled active/paused/busy session in this workspace) stay spotless:
 * `showStatusBar: false`, `voiceActive: false`, `voicePaused: false`.
 *
 * @param {any | null} status - Hub `/status` JSON, or `null` when Hub is offline
 * @param {{ workspacePath?: string, workspaceName?: string }} workspace
 * @param {string} [activeClaudeTabLabel=""]
 * @returns {{
 *   voiceActive: boolean,
 *   voicePaused: boolean,
 *   showStatusBar: boolean,
 *   statusBarText: string,
 *   statusBarTooltip: string,
 *   voiceStatusBarText: string,
 *   voiceStatusBarTooltip: string,
 *   session: any | null
 * }}
 */
function pickWorkspaceSessionState(status, workspace, activeClaudeTabLabel = "") {
  const hidden = {
    voiceActive: false,
    voicePaused: false,
    showStatusBar: false,
    statusBarText: "",
    statusBarTooltip: "",
    voiceStatusBarText: "",
    voiceStatusBarTooltip: "",
    session: null,
  };

  if (!status || typeof status !== "object") {
    return hidden;
  }

  const session = findWorkspaceSession(status, workspace, activeClaudeTabLabel);
  if (!session) {
    return hidden;
  }

  const state = String(session.state || "idle").toLowerCase();
  const isActiveOnHub = status.active_session_id === session.session_id;
  const isHubPaused = Boolean(
    status.muted || status.paused || status.paused_non_vscode || status.paused_hidden_claude
  );

  // Idle session: hide status bar and show default mic icon unless Hub is muted with a parked session
  if (state === "idle") {
    return hidden;
  }

  const shortVoice = formatVoiceShortName(status);
  const fullVoiceLabel =
    (typeof status.current_voice_label === "string" && status.current_voice_label.trim()) ||
    (typeof status.current_voice === "string" && status.current_voice.trim()) ||
    shortVoice;
  const voiceStatusBarText = `$(account) ${shortVoice}`;
  const voiceStatusBarTooltip = `CodeWhisper Voice: ${fullVoiceLabel} — click to switch`;

  if (state === "speaking" && !isHubPaused) {
    return {
      voiceActive: true,
      voicePaused: false,
      showStatusBar: true,
      statusBarText: "$(unmute) Speaking",
      statusBarTooltip: "CodeWhisper: Speaking — click or press Alt+Q to interrupt and speak",
      voiceStatusBarText,
      voiceStatusBarTooltip,
      session,
    };
  }

  if (state === "listening" && !isHubPaused) {
    return {
      voiceActive: true,
      voicePaused: false,
      showStatusBar: true,
      statusBarText: "$(mic) Listening",
      statusBarTooltip: "CodeWhisper: Listening — click or press Alt+Q to pause",
      voiceStatusBarText,
      voiceStatusBarTooltip,
      session,
    };
  }

  if (state === "parked" || isHubPaused) {
    let tooltip = "CodeWhisper: Voice paused — click or press Alt+Q to resume";
    if (status.muted) {
      tooltip = "CodeWhisper: Voice paused (muted) — click or press Alt+Q to resume";
    } else if (status.paused_hidden_claude) {
      tooltip = "CodeWhisper: Voice paused (Claude tab hidden) — click or press Alt+Q";
    } else if (status.paused_non_vscode) {
      tooltip = "CodeWhisper: Voice paused (VS Code unfocused)";
    } else if (!isActiveOnHub) {
      tooltip = "CodeWhisper: Voice paused (another tab active) — click to switch here";
    }
    return {
      voiceActive: false,
      voicePaused: true,
      showStatusBar: true,
      statusBarText: "$(debug-pause) Voice Paused",
      statusBarTooltip: tooltip,
      voiceStatusBarText,
      voiceStatusBarTooltip,
      session,
    };
  }

  if (state === "busy") {
    return {
      voiceActive: true,
      voicePaused: false,
      showStatusBar: true,
      statusBarText: "$(sync~spin) Voice Busy",
      statusBarTooltip: "CodeWhisper: Claude is working — click or press Alt+Q to pause before reply",
      voiceStatusBarText,
      voiceStatusBarTooltip,
      session,
    };
  }

  return hidden;
}

/**
 * Compute the workspace-scoped action when the user clicks the single `🎙` button or presses `Alt+Q`.
 *
 * @param {any | null} status - Hub `/status` JSON, or `null` when Hub is offline
 * @param {{ workspacePath?: string, workspaceName?: string }} workspace
 * @param {string} [activeClaudeTabLabel=""]
 * @returns {{ action: "unmute" | "interrupt" | "mute" | "focus" | "start_voice", focusTarget?: string, target?: string }}
 */
function computeToggleAction(status, workspace, activeClaudeTabLabel = "") {
  if (!status || typeof status !== "object") {
    return { action: "start_voice" };
  }

  const wsSession = findWorkspaceSession(status, workspace, activeClaudeTabLabel);
  const wsState = wsSession ? String(wsSession.state || "idle").toLowerCase() : "";
  const wsActiveOrLive = Boolean(wsSession && wsState !== "idle");

  // 1. If muted and THIS workspace/tab has a live enrolled session, unmute it.
  //    Do NOT unmute a completely different workspace from an empty or unrelated window.
  if (status.muted === true && wsActiveOrLive) {
    if (wsSession && wsSession.session_id && status.active_session_id !== wsSession.session_id) {
      return { action: "unmute", focusTarget: wsSession.session_id };
    }
    return { action: "unmute" };
  }

  // 2. If this workspace has an enrolled session actively speaking -> interrupt playback and jump straight to listening
  if (wsSession && wsState === "speaking") {
    return { action: "interrupt", target: wsSession.session_id };
  }

  // 3. If this workspace has an enrolled session actively listening -> mute (pause-and-park 180s)
  if (wsSession && wsState === "listening") {
    return { action: "mute" };
  }

  // 4. If this workspace has an enrolled session parked (e.g., another workspace/tab held focus) -> pull focus here
  if (wsSession && wsState === "parked" && wsSession.session_id) {
    return { action: "focus", target: wsSession.session_id };
  }

  // 5. If this workspace has an enrolled session in `busy` -> mute so Claude parks silently when done
  if (wsSession && wsState === "busy") {
    return { action: "mute" };
  }

  // 6. No active voice session for this workspace -> start `/voice`
  return { action: "start_voice" };
}

/**
 * Decide how `_startVoice` should handle a non-started `POST /control/start-voice` response.
 *
 * - `"wait_pipe"`: A Claude tab is already open in this window (visible or covered) and the Hub is online,
 *   but no standby pipe registered yet (typical for a brand-new tab still booting `claude.exe` / `codewhisper-mcp`).
 *   Poll briefly for the pipe instead of opening a duplicate tab.
 * - `"focus_existing"`: A Claude tab already exists in this window and retrying failed (or Hub is offline);
 *   never spawn a duplicate second Claude tab — focus the existing tab and prompt Ctrl+V + Enter.
 * - `"open_new_tab"`: No Claude tab exists in this window yet; open a prefilled Claude editor tab with `/voice`.
 *
 * @param {any | null | undefined} startRes
 * @param {{ claude_visible?: boolean, has_claude_tabs?: boolean } | null | undefined} snapshot
 * @returns {"started" | "wait_pipe" | "focus_existing" | "open_new_tab"}
 */
function decideStartVoiceFallback(startRes, snapshot) {
  if (startRes && startRes.ok && startRes.data && startRes.data.started === true) {
    return "started";
  }
  const hasClaudeTab = Boolean(snapshot && (snapshot.claude_visible || snapshot.has_claude_tabs));
  if (
    hasClaudeTab &&
    startRes &&
    startRes.ok &&
    startRes.data &&
    startRes.data.reason === "no_standby_session_with_pipe"
  ) {
    return "wait_pipe";
  }
  return hasClaudeTab ? "focus_existing" : "open_new_tab";
}

module.exports = {
  CLAUDE_PANEL_VIEW_TYPE_TOKEN,
  DEFAULT_VOICE_PRESETS,
  normalizePath,
  normalizeLabel,
  formatVoiceShortName,
  buildVoicePickerItems,
  isClaudePanelTab,
  isEnrolledVoiceSession,
  computeClaudeTabSnapshot,
  buildVSCodeFocusPayload,
  sessionMatchesWorkspace,
  findWorkspaceSession,
  pickWorkspaceSessionState,
  computeToggleAction,
  decideStartVoiceFallback,
};
