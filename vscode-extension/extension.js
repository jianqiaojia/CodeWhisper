"use strict";

/**
 * CodeWhisper Voice — minimal VS Code companion extension.
 *
 * UI footprint:
 * - Single dynamic mic/pause icon on Claude Code editor panel (`editor/title`)
 *   and sidebar (`view/title`) title bars, with `Alt+Q` as the sole keyboard shortcut.
 * - Active-only right Status Bar indicators (voice status + click-to-switch voice picker
 *   via `codewhisper.selectVoice`), completely hidden whenever idle or Hub is offline.
 *
 * Focus & Follow-Focus:
 * - Reports exact VS Code window focus, split-screen Claude visibility, and active
 *   Claude tab label to the local CodeWhisper Hub via `POST /control/vscode-focus`.
 */

const crypto = require("crypto");
const path = require("path");
const vscode = require("vscode");

const { HubClient } = require("./lib/hub_client");
const {
  buildVoicePickerItems,
  buildVSCodeFocusPayload,
  computeClaudeTabSnapshot,
  computeToggleAction,
  decideStartVoiceFallback,
  pickWorkspaceSessionState,
} = require("./lib/tab_state");

const POLL_ONLINE_MS = 1500;
const POLL_OFFLINE_MS = 5000;
const FOCUS_DEBOUNCE_MS = 40;
const START_VOICE_RETRY_INTERVAL_MS = 500;
const START_VOICE_RETRY_MAX_MS = 15000;

let activeController = null;

function getWorkspaceInfo() {
  const folders = vscode.workspace.workspaceFolders;
  if (Array.isArray(folders) && folders.length > 0) {
    const workspacePaths = [];
    const workspaceNames = [];
    for (const folder of folders) {
      if (!folder || !folder.uri) {
        continue;
      }
      const fp = folder.uri.fsPath || "";
      const fn = folder.name || (fp ? path.basename(fp) : "");
      if (fp) {
        workspacePaths.push(fp);
      }
      if (fn) {
        workspaceNames.push(fn);
      }
    }

    let primary = folders[0];
    const activeEditor = vscode.window.activeTextEditor;
    if (
      activeEditor &&
      activeEditor.document &&
      activeEditor.document.uri &&
      typeof vscode.workspace.getWorkspaceFolder === "function"
    ) {
      const editorFolder = vscode.workspace.getWorkspaceFolder(activeEditor.document.uri);
      if (editorFolder && editorFolder.uri) {
        primary = editorFolder;
      }
    }

    const fsPath = primary && primary.uri ? primary.uri.fsPath || "" : "";
    const name = (primary && primary.name) || (fsPath ? path.basename(fsPath) : "");
    return {
      workspacePath: fsPath,
      workspaceName: name,
      workspacePaths,
      workspaceNames,
    };
  }
  const fallbackName = typeof vscode.workspace.name === "string" ? vscode.workspace.name : "";
  return {
    workspacePath: "",
    workspaceName: fallbackName,
    workspacePaths: [],
    workspaceNames: fallbackName ? [fallbackName] : [],
  };
}

class CompanionController {
  constructor() {
    this.windowId = crypto.randomUUID();
    this.client = new HubClient();
    this.lastActiveClaudeTabLabel = "";
    this.lastHubStatus = null;
    this.hubReachable = false;
    this.disposed = false;

    this.pollTimer = null;
    this.debounceTimer = null;
    this.startRefreshTimer = null;
    this.pollInFlight = false;
    this.focusPushPromise = null;
    this.focusPushPending = false;

    this.lastVoiceActive = null;
    this.lastVoicePaused = null;
    this.voiceToastDisposable = null;
    this.voicePickerOpen = false;
    this.startVoiceInFlight = false;
    this.startRetryTimer = null;
    this.startRetryResolve = null;

    this.statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
    this.statusBar.command = "codewhisper.toggleVoice";
    this.statusBar.hide();

    this.voiceStatusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 99);
    this.voiceStatusBar.command = "codewhisper.selectVoice";
    this.voiceStatusBar.hide();

    this.disposables = [this.statusBar, this.voiceStatusBar];
  }

  start(context) {
    this._setVoiceContexts(false, false);

    this.disposables.push(
      vscode.commands.registerCommand("codewhisper.toggleVoice", () => this.handleToggleVoice()),
      vscode.commands.registerCommand("codewhisper.pauseVoice", () => this.handleToggleVoice()),
      vscode.commands.registerCommand("codewhisper.resumeVoice", () => this.handleToggleVoice()),
      vscode.commands.registerCommand("codewhisper.selectVoice", () => this.handleSelectVoice()),
      vscode.window.onDidChangeWindowState(() => this.scheduleFocusPush()),
      vscode.window.tabGroups.onDidChangeTabs(() => this.scheduleFocusPush()),
      vscode.window.tabGroups.onDidChangeTabGroups(() => this.scheduleFocusPush()),
      vscode.workspace.onDidChangeWorkspaceFolders(() => this.scheduleFocusPush())
    );

    if (context && Array.isArray(context.subscriptions)) {
      context.subscriptions.push({ dispose: () => this.dispose() });
    }

    // Immediate initial sync, then self-rescheduling heartbeat + status poll.
    void this._runPollCycle();
  }

  dispose() {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    if (this.pollTimer) {
      clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    if (this.startRefreshTimer) {
      clearTimeout(this.startRefreshTimer);
      this.startRefreshTimer = null;
    }
    if (this.startRetryTimer) {
      clearTimeout(this.startRetryTimer);
      this.startRetryTimer = null;
    }
    if (this.startRetryResolve) {
      const resolve = this.startRetryResolve;
      this.startRetryResolve = null;
      resolve();
    }
    if (this.voiceToastDisposable) {
      try {
        this.voiceToastDisposable.dispose();
      } catch (_err) {
        // Ignore toast disposal errors during shutdown.
      }
      this.voiceToastDisposable = null;
    }
    for (const item of this.disposables) {
      try {
        item.dispose();
      } catch (_err) {
        // Ignore disposal errors during shutdown.
      }
    }
    this.disposables = [];
  }

  _captureSnapshot() {
    const windowFocused = Boolean(vscode.window.state && vscode.window.state.focused);
    const snapshot = computeClaudeTabSnapshot(
      vscode.window.tabGroups,
      windowFocused,
      this.lastActiveClaudeTabLabel
    );
    this.lastActiveClaudeTabLabel = snapshot.nextLastActiveClaudeTabLabel;
    return snapshot;
  }

  _buildFocusPayload() {
    const { workspacePath, workspaceName } = getWorkspaceInfo();
    const snapshot = this._captureSnapshot();
    return {
      workspacePath,
      workspaceName,
      snapshot,
      payload: buildVSCodeFocusPayload({
        windowId: this.windowId,
        workspacePath,
        workspaceName,
        snapshot,
        overlaySuppressed: true,
      }),
    };
  }

  scheduleFocusPush() {
    if (this.disposed) {
      return;
    }
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
    }
    this.debounceTimer = setTimeout(() => {
      this.debounceTimer = null;
      void this.pushFocusNow();
    }, FOCUS_DEBOUNCE_MS);
  }

  async pushFocusNow() {
    if (this.disposed) {
      return null;
    }
    if (this.focusPushPromise) {
      this.focusPushPending = true;
      return this.focusPushPromise;
    }
    const run = (async () => {
      let res = null;
      try {
        do {
          this.focusPushPending = false;
          const { payload } = this._buildFocusPayload();
          res = await this.client.postVSCodeFocus(payload);
          this.hubReachable = Boolean(res && res.ok);
          if (this.disposed) {
            break;
          }
        } while (this.focusPushPending);
      } finally {
        this.focusPushPromise = null;
      }
      return res;
    })();
    this.focusPushPromise = run;
    return run;
  }

  async refreshStatus() {
    if (this.disposed) {
      return null;
    }
    const res = await this.client.getStatus();
    if (this.disposed) {
      return null;
    }
    if (res && res.ok && res.data && typeof res.data === "object") {
      this.hubReachable = true;
      this.lastHubStatus = res.data;
    } else {
      this.hubReachable = false;
      this.lastHubStatus = null;
    }
    this._renderUi();
    return this.lastHubStatus;
  }

  async _runPollCycle() {
    if (this.disposed || this.pollInFlight) {
      return;
    }
    this.pollInFlight = true;
    try {
      const focusRes = await this.pushFocusNow();
      if (this.disposed) {
        return;
      }
      if (focusRes && focusRes.ok) {
        this.hubReachable = true;
        await this.refreshStatus();
      } else {
        this.hubReachable = false;
        this.lastHubStatus = null;
        this._renderUi();
      }
    } catch (_err) {
      this.hubReachable = false;
      this.lastHubStatus = null;
      this._renderUi();
    } finally {
      this.pollInFlight = false;
      if (!this.disposed) {
        const delayMs = this.hubReachable ? POLL_ONLINE_MS : POLL_OFFLINE_MS;
        this.pollTimer = setTimeout(() => {
          this.pollTimer = null;
          void this._runPollCycle();
        }, delayMs);
      }
    }
  }

  _setVoiceContexts(voiceActive, voicePaused) {
    if (this.lastVoiceActive !== voiceActive) {
      this.lastVoiceActive = voiceActive;
      void vscode.commands.executeCommand("setContext", "codewhisper.voiceActive", voiceActive);
    }
    if (this.lastVoicePaused !== voicePaused) {
      this.lastVoicePaused = voicePaused;
      void vscode.commands.executeCommand("setContext", "codewhisper.voicePaused", voicePaused);
    }
  }

  _applyUiState(ui) {
    this._setVoiceContexts(ui.voiceActive, ui.voicePaused);

    if (ui.showStatusBar) {
      this.statusBar.text = ui.statusBarText;
      this.statusBar.tooltip = ui.statusBarTooltip;
      this.statusBar.show();

      this.voiceStatusBar.text = ui.voiceStatusBarText;
      this.voiceStatusBar.tooltip = ui.voiceStatusBarTooltip;
      this.voiceStatusBar.show();
    } else {
      this.statusBar.hide();
      this.voiceStatusBar.hide();
    }
  }

  _renderUi() {
    if (this.disposed) {
      return;
    }
    const workspace = getWorkspaceInfo();
    const snapshot = this._captureSnapshot();
    const ui = pickWorkspaceSessionState(
      this.lastHubStatus,
      workspace,
      snapshot.active_claude_tab_label
    );

    this._applyUiState(ui);
  }

  async handleToggleVoice() {
    if (this.disposed) {
      return;
    }
    const workspace = getWorkspaceInfo();
    const snapshot = this._captureSnapshot();

    // Fetch fresh Hub status before deciding action so click reflects current truth.
    const status = await this.refreshStatus();
    const decision = computeToggleAction(status, workspace, snapshot.active_claude_tab_label);

    if (decision.action === "unmute") {
      if (decision.focusTarget) {
        await this.client.postFocus(decision.focusTarget);
      }
      if (snapshot.has_claude_tabs && !snapshot.claude_visible) {
        try {
          await vscode.commands.executeCommand("claude-vscode.focus");
        } catch (_err) {
          // Ignore if Claude Code focus command is unavailable.
        }
      }
      await this.client.postMute(false);
      await this.pushFocusNow();
      await this.refreshStatus();
      return;
    }

    if (decision.action === "interrupt") {
      await this.client.postInterrupt(decision.target);
      await this.refreshStatus();
      return;
    }

    if (decision.action === "mute") {
      await this.client.postMute(true);
      await this.refreshStatus();
      return;
    }

    if (decision.action === "focus" && decision.target) {
      await this.client.postFocus(decision.target);
      if (snapshot.has_claude_tabs && !snapshot.claude_visible) {
        try {
          await vscode.commands.executeCommand("claude-vscode.focus");
        } catch (_err) {
          // Ignore if Claude Code focus command is unavailable.
        }
      }
      await this.pushFocusNow();
      await this.refreshStatus();
      return;
    }

    await this._startVoice(workspace, snapshot);
  }

  _showVoiceToast(message, durationMs = 3500) {
    if (this.voiceToastDisposable) {
      try {
        this.voiceToastDisposable.dispose();
      } catch (_err) {
        // Ignore toast disposal errors.
      }
      this.voiceToastDisposable = null;
    }
    if (!this.disposed) {
      this.voiceToastDisposable = vscode.window.setStatusBarMessage(message, durationMs);
    }
  }

  async handleSelectVoice() {
    if (this.disposed || this.voicePickerOpen) {
      return;
    }
    this.voicePickerOpen = true;
    try {
      let status = null;
      const statusRes = await this.client.getStatus();
      if (this.disposed) {
        return;
      }
      if (statusRes && statusRes.ok && statusRes.data && typeof statusRes.data === "object") {
        this.hubReachable = true;
        this.lastHubStatus = statusRes.data;
        status = statusRes.data;
        this._renderUi();
      } else if (statusRes && statusRes.statusCode === 0) {
        this.hubReachable = false;
        this.lastHubStatus = null;
        this._renderUi();
        status = null;
      } else {
        status = this.lastHubStatus;
      }

      if (!status) {
        this._showVoiceToast(
          "$(account) CodeWhisper Hub offline — press Alt+Q to start voice",
          3500
        );
        return;
      }

      const items = buildVoicePickerItems(status);
      const picked = await vscode.window.showQuickPick(items, {
        title: "CodeWhisper: Select Voice",
        placeHolder: "Choose a voice preset (switches immediately & saves to config.json)",
        matchOnDescription: true,
      });

      if (!picked || this.disposed) {
        return;
      }

      if (picked.isActive) {
        this._showVoiceToast(`$(check) Voice: ${picked.rawLabel}`, 2500);
        return;
      }

      const payload = picked.presetId
        ? { cycle: false, preset_id: picked.presetId, persist: true }
        : { cycle: false, voice: picked.voice, persist: true };
      const res = await this.client.postVoiceControl(payload);
      if (this.disposed) {
        return;
      }

      if (res && res.ok && res.data && res.data.ok !== false) {
        const label =
          (typeof res.data.label === "string" && res.data.label.trim()) ||
          (typeof res.data.voice === "string" && res.data.voice.trim()) ||
          picked.rawLabel ||
          "Updated";
        await this.refreshStatus();
        this._showVoiceToast(`$(check) Voice: ${label}`, 3000);
        return;
      }

      const detail =
        res && res.data && typeof res.data.detail === "string" && res.data.detail.trim()
          ? res.data.detail.trim()
          : (res && res.error) || (res && res.statusCode ? `HTTP ${res.statusCode}` : "unavailable");
      this._showVoiceToast(`$(account) Voice switch failed (${detail})`, 3500);
    } finally {
      this.voicePickerOpen = false;
    }
  }

  _sleepRetry(ms) {
    return new Promise((resolve) => {
      if (this.disposed) {
        resolve();
        return;
      }
      this.startRetryResolve = resolve;
      this.startRetryTimer = setTimeout(() => {
        this.startRetryTimer = null;
        this.startRetryResolve = null;
        resolve();
      }, ms);
    });
  }

  async _startVoice(workspace, snapshot) {
    if (this.startVoiceInFlight) {
      this._showVoiceToast("$(sync~spin) Still waiting for Claude tab to initialize...", 3000);
      return;
    }
    this.startVoiceInFlight = true;
    try {
      let currentSnapshot = snapshot || this._captureSnapshot();
      const buildPayload = (snap) => ({
        workspace_path: (workspace && workspace.workspacePath) || "",
        workspace_name: (workspace && workspace.workspaceName) || "",
        workspace_paths: Array.isArray(workspace && workspace.workspacePaths) ? workspace.workspacePaths : [],
        workspace_names: Array.isArray(workspace && workspace.workspaceNames) ? workspace.workspaceNames : [],
        tab_label: (snap && snap.active_claude_tab_label) || "",
        prompt: "/voice",
      });

      let startRes = await this.client.postStartVoice(buildPayload(currentSnapshot));
      if (this.disposed) {
        return;
      }

      // Brand-new Claude Code tabs take ~3–8s to boot claude.exe and connect codewhisper-mcp.
      // When the user already has a Claude tab open in this window and the Hub is online,
      // poll briefly for the standby pipe instead of prematurely opening a duplicate Claude tab.
      let nextStep = decideStartVoiceFallback(startRes, currentSnapshot);
      if (nextStep === "wait_pipe") {
        this._showVoiceToast("$(sync~spin) Waiting for Claude tab to initialize...", START_VOICE_RETRY_MAX_MS + 4000);
        const deadline = Date.now() + START_VOICE_RETRY_MAX_MS;
        while (!this.disposed && Date.now() < deadline) {
          await this._sleepRetry(START_VOICE_RETRY_INTERVAL_MS);
          if (this.disposed) {
            return;
          }
          currentSnapshot = this._captureSnapshot();
          if (!currentSnapshot.claude_visible && !currentSnapshot.has_claude_tabs) {
            // User closed the Claude tab while waiting — abort silently instead of forcing a new tab.
            this._showVoiceToast("$(mic) Cancelled — Claude tab was closed", 2500);
            return;
          }
          startRes = await this.client.postStartVoice(buildPayload(currentSnapshot));
          nextStep = decideStartVoiceFallback(startRes, currentSnapshot);
          if (nextStep !== "wait_pipe") {
            break;
          }
        }
        if (nextStep === "wait_pipe") {
          nextStep = "focus_existing";
        }
      }

      if (this.disposed) {
        return;
      }

      if (nextStep === "started") {
        if (currentSnapshot && currentSnapshot.has_claude_tabs && !currentSnapshot.claude_visible) {
          try {
            await vscode.commands.executeCommand("claude-vscode.focus");
          } catch (_err) {
            // Ignore if focus command is unavailable.
          }
        }
        this._showVoiceToast("$(mic) Starting voice mode...", 4000);
        if (this.startRefreshTimer) {
          clearTimeout(this.startRefreshTimer);
        }
        this.startRefreshTimer = setTimeout(() => {
          this.startRefreshTimer = null;
          void this.refreshStatus();
        }, 1000);
        return;
      }

      // Fallback when no live messaging pipe became ready:
      // - If the user ALREADY has a Claude tab open (visible or covered), NEVER spawn a duplicate second tab!
      //   Copy /voice, focus the existing Claude tab, and tell them to paste + Enter.
      // - Only open a new prefilled Claude tab when NO Claude tab exists in this window yet.
      try {
        await vscode.env.clipboard.writeText("/voice");
      } catch (_err) {
        // Clipboard write is best-effort.
      }

      if (nextStep === "focus_existing") {
        try {
          await vscode.commands.executeCommand("claude-vscode.focus");
        } catch (_err) {
          // Ignore if focus command is unavailable.
        }
        this._showVoiceToast("$(mic) Copied /voice — press Ctrl+V & Enter in this tab", 6000);
        return;
      }

      try {
        await vscode.commands.executeCommand(
          "claude-vscode.editor.open",
          undefined,
          "/voice",
          undefined,
          undefined,
          undefined,
          { programmatic: "honor-preferred-location" }
        );
        this._showVoiceToast("$(mic) Press Enter in Claude to start /voice", 6000);
      } catch (_err) {
        try {
          await vscode.commands.executeCommand("claude-vscode.editor.openLast");
        } catch (_fallbackErr) {
          // Ignore if Claude Code extension is not installed.
        }
        void vscode.window.showInformationMessage("Copied /voice — paste and press Enter in Claude.");
      }
    } finally {
      this.startVoiceInFlight = false;
    }
  }
}

function activate(context) {
  if (activeController) {
    activeController.dispose();
  }
  activeController = new CompanionController();
  activeController.start(context);
}

function deactivate() {
  if (activeController) {
    activeController.dispose();
    activeController = null;
  }
}

module.exports = {
  activate,
  deactivate,
};
