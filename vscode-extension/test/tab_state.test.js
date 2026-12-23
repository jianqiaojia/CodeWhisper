"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const {
  buildVoicePickerItems,
  buildVSCodeFocusPayload,
  computeClaudeTabSnapshot,
  computeToggleAction,
  decideStartVoiceFallback,
  findWorkspaceSession,
  formatVoiceShortName,
  isClaudePanelTab,
  isEnrolledVoiceSession,
  pickWorkspaceSessionState,
  sessionMatchesWorkspace,
} = require("../lib/tab_state");
const { HubClient, START_VOICE_TIMEOUT_MS } = require("../lib/hub_client");

function makeWebviewTab(label, viewType = "mainThreadWebview-claudeVSCodePanel") {
  return {
    label,
    input: { viewType },
  };
}

function makeCodeTab(label) {
  return {
    label,
    input: { uri: `file:///C:/Projects/CodeWhisper/${label}` },
  };
}

test("isClaudePanelTab detects mainThreadWebview-claudeVSCodePanel and rejects non-Claude tabs", () => {
  assert.equal(isClaudePanelTab(makeWebviewTab("claude-voice")), true);
  assert.equal(isClaudePanelTab(makeWebviewTab("direct", "claudeVSCodePanel")), true);
  assert.equal(isClaudePanelTab(makeWebviewTab("plan", "mainThreadWebview-claudePlanPreview")), false);
  assert.equal(isClaudePanelTab(makeCodeTab("server.py")), false);
  assert.equal(isClaudePanelTab({ label: "empty" }), false);
  assert.equal(isClaudePanelTab(null), false);
  assert.equal(isClaudePanelTab(undefined), false);
});

test("split-screen left code + right Claude keeps claude_visible true and preserves activeClaudeTabLabel", () => {
  const codeTab = makeCodeTab("extension.js");
  const claudeTab = makeWebviewTab("claude-voice");
  const leftGroup = { activeTab: codeTab, tabs: [codeTab] };
  const rightGroup = { activeTab: claudeTab, tabs: [claudeTab] };

  const snapshot = computeClaudeTabSnapshot(
    { activeTabGroup: leftGroup, all: [leftGroup, rightGroup] },
    true,
    "claude-voice"
  );

  assert.equal(snapshot.window_focused, true);
  assert.equal(snapshot.has_claude_tabs, true);
  assert.equal(snapshot.claude_visible, true);
  assert.equal(snapshot.active_claude_tab_label, "claude-voice");
  assert.deepEqual(snapshot.visible_claude_tabs, ["claude-voice"]);
  assert.deepEqual(snapshot.all_claude_tab_labels, ["claude-voice"]);
});

test("split-screen with two visible Claude tabs preserves lastActiveClaudeTabLabel when focus moves to code", () => {
  const codeTab = makeCodeTab("state_machine.py");
  const claudeA = makeWebviewTab("voice-hub");
  const claudeB = makeWebviewTab("docs-review");
  const leftGroup = { activeTab: codeTab, tabs: [codeTab] };
  const midGroup = { activeTab: claudeA, tabs: [claudeA] };
  const rightGroup = { activeTab: claudeB, tabs: [claudeB] };

  const snapshot = computeClaudeTabSnapshot(
    { activeTabGroup: leftGroup, all: [leftGroup, midGroup, rightGroup] },
    true,
    "docs-review"
  );

  assert.equal(snapshot.claude_visible, true);
  assert.equal(snapshot.active_claude_tab_label, "docs-review");
  assert.deepEqual(snapshot.visible_claude_tabs, ["voice-hub", "docs-review"]);
  assert.deepEqual(snapshot.all_claude_tab_labels, ["voice-hub", "docs-review"]);
});

test("covered Claude tab in same editor group reports has_claude_tabs true and claude_visible false", () => {
  const codeTab = makeCodeTab("audio_io.py");
  const claudeTab = makeWebviewTab("claude-voice");
  const singleGroup = { activeTab: codeTab, tabs: [claudeTab, codeTab] };

  const snapshot = computeClaudeTabSnapshot(
    { activeTabGroup: singleGroup, all: [singleGroup] },
    true,
    "claude-voice"
  );

  assert.equal(snapshot.has_claude_tabs, true);
  assert.equal(snapshot.claude_visible, false);
  assert.equal(snapshot.active_claude_tab_label, "");
  assert.deepEqual(snapshot.visible_claude_tabs, []);
  assert.deepEqual(snapshot.all_claude_tab_labels, ["claude-voice"]);
  // Remember prior tab label while it still exists so uncovering restores smoothly.
  assert.equal(snapshot.nextLastActiveClaudeTabLabel, "claude-voice");
});

test("switching between two Claude tabs updates active_claude_tab_label and all_claude_tab_labels", () => {
  const claudeA = makeWebviewTab("claude-voice");
  const claudeB = makeWebviewTab("refactor-audio");

  const groupOnA = { activeTab: claudeA, tabs: [claudeA, claudeB] };
  const snapA = computeClaudeTabSnapshot({ activeTabGroup: groupOnA, all: [groupOnA] }, true, "");
  assert.equal(snapA.active_claude_tab_label, "claude-voice");
  assert.deepEqual(snapA.visible_claude_tabs, ["claude-voice"]);
  assert.deepEqual(snapA.all_claude_tab_labels, ["claude-voice", "refactor-audio"]);

  const groupOnB = { activeTab: claudeB, tabs: [claudeA, claudeB] };
  const snapB = computeClaudeTabSnapshot(
    { activeTabGroup: groupOnB, all: [groupOnB] },
    true,
    snapA.nextLastActiveClaudeTabLabel
  );
  assert.equal(snapB.active_claude_tab_label, "refactor-audio");
  assert.deepEqual(snapB.visible_claude_tabs, ["refactor-audio"]);
  assert.deepEqual(snapB.all_claude_tab_labels, ["claude-voice", "refactor-audio"]);
});

test("sidebar-only mode reports has_claude_tabs false and claude_visible false", () => {
  const codeTab = makeCodeTab("README.md");
  const group = { activeTab: codeTab, tabs: [codeTab] };

  const snapshot = computeClaudeTabSnapshot({ activeTabGroup: group, all: [group] }, true, "");
  assert.equal(snapshot.has_claude_tabs, false);
  assert.equal(snapshot.claude_visible, false);
  assert.equal(snapshot.active_claude_tab_label, "");
  assert.deepEqual(snapshot.visible_claude_tabs, []);
  assert.deepEqual(snapshot.all_claude_tab_labels, []);

  const payload = buildVSCodeFocusPayload({
    windowId: "win-123",
    workspacePath: "C:\\Projects\\CodeWhisper",
    workspaceName: "CodeWhisper",
    snapshot,
    overlaySuppressed: true,
  });
  assert.deepEqual(payload, {
    window_id: "win-123",
    workspace_path: "C:\\Projects\\CodeWhisper",
    workspace_name: "CodeWhisper",
    window_focused: true,
    has_claude_tabs: false,
    claude_visible: false,
    active_claude_tab_label: "",
    visible_claude_tabs: [],
    all_claude_tab_labels: [],
    overlay_suppressed: true,
  });
});

test("computeToggleAction handles all workspace & hub states accurately", () => {
  const ws = { workspacePath: "C:\\Projects\\CodeWhisper", workspaceName: "CodeWhisper" };
  const otherSession = {
    session_id: "sess-other",
    cwd: "C:\\Projects\\OtherRepo",
    workspace_name: "OtherRepo",
    tab_label: "other-tab",
    state: "listening",
    enrolled_voice: true,
  };

  // Hub offline
  assert.deepEqual(computeToggleAction(null, ws, "claude-voice"), { action: "start_voice" });

  // No session in this workspace (only other workspace active)
  assert.deepEqual(
    computeToggleAction(
      { muted: false, active_session_id: "sess-other", sessions: [otherSession] },
      ws,
      "claude-voice"
    ),
    { action: "start_voice" }
  );

  // Speaking in this workspace -> interrupt (immediately cut speech & jump to listening)
  assert.deepEqual(
    computeToggleAction(
      {
        muted: false,
        active_session_id: "sess-cw",
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "C:/Projects/CodeWhisper/",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "speaking",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "interrupt", target: "sess-cw" }
  );

  // Listening in this workspace -> mute
  assert.deepEqual(
    computeToggleAction(
      {
        muted: false,
        active_session_id: "sess-cw",
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "c:\\projects\\codewhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "listening",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "mute" }
  );

  // Busy in this workspace -> mute (so Claude parks silently on reply)
  assert.deepEqual(
    computeToggleAction(
      {
        muted: false,
        active_session_id: "sess-cw",
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "busy",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "mute" }
  );

  // Parked in this workspace while another workspace is active -> focus here
  assert.deepEqual(
    computeToggleAction(
      {
        muted: false,
        active_session_id: "sess-other",
        sessions: [
          otherSession,
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "parked",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "focus", target: "sess-cw" }
  );

  // Hub muted while this workspace has parked session (and another session was active) -> unmute + focusTarget
  assert.deepEqual(
    computeToggleAction(
      {
        muted: true,
        active_session_id: "sess-other",
        sessions: [
          { ...otherSession, state: "parked" },
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "parked",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "unmute", focusTarget: "sess-cw" }
  );

  // Hub muted while this workspace is already active -> plain unmute
  assert.deepEqual(
    computeToggleAction(
      {
        muted: true,
        active_session_id: "sess-cw",
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "parked",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "unmute" }
  );

  // Hub muted while only another workspace has a parked session -> do NOT unmute another workspace; start_voice here
  assert.deepEqual(
    computeToggleAction(
      {
        muted: true,
        active_session_id: "sess-other",
        sessions: [{ ...otherSession, state: "parked" }],
      },
      ws,
      ""
    ),
    { action: "start_voice" }
  );

  // Empty window (no workspace folder) while another workspace is muted -> start_voice, NOT unmute
  assert.deepEqual(
    computeToggleAction(
      {
        muted: true,
        active_session_id: "sess-other",
        sessions: [{ ...otherSession, state: "parked" }],
      },
      { workspacePath: "", workspaceName: "", workspacePaths: [], workspaceNames: [] },
      ""
    ),
    { action: "start_voice" }
  );

  // Idle session in this workspace -> start_voice
  assert.deepEqual(
    computeToggleAction(
      {
        muted: false,
        active_session_id: null,
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state: "idle",
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    ),
    { action: "start_voice" }
  );
});

test("pickWorkspaceSessionState derives context keys and active-only status bar", () => {
  const ws = { workspacePath: "C:\\Projects\\CodeWhisper", workspaceName: "CodeWhisper" };

  // Hub offline -> hidden
  const offline = pickWorkspaceSessionState(null, ws, "claude-voice");
  assert.equal(offline.showStatusBar, false);
  assert.equal(offline.voiceActive, false);
  assert.equal(offline.voicePaused, false);

  // Only other workspace active -> non-voice window stays spotless
  const otherOnly = pickWorkspaceSessionState(
    {
      muted: false,
      paused: false,
      active_session_id: "sess-other",
      sessions: [
        {
          session_id: "sess-other",
          cwd: "C:\\Projects\\OtherRepo",
          workspace_name: "OtherRepo",
          state: "listening",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    ""
  );
  assert.equal(otherOnly.showStatusBar, false);
  assert.equal(otherOnly.voiceActive, false);
  assert.equal(otherOnly.voicePaused, false);

  // Listening
  const listening = pickWorkspaceSessionState(
    {
      muted: false,
      paused: false,
      active_session_id: "sess-cw",
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "listening",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(listening.voiceActive, true);
  assert.equal(listening.voicePaused, false);
  assert.equal(listening.showStatusBar, true);
  assert.equal(listening.statusBarText, "$(mic) Listening");
  assert.equal(
    listening.statusBarTooltip,
    "CodeWhisper: Listening — click or press Alt+Q to pause"
  );

  // Speaking
  const speaking = pickWorkspaceSessionState(
    {
      muted: false,
      paused: false,
      active_session_id: "sess-cw",
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "speaking",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(speaking.voiceActive, true);
  assert.equal(speaking.voicePaused, false);
  assert.equal(speaking.showStatusBar, true);
  assert.equal(speaking.statusBarText, "$(unmute) Speaking");
  assert.equal(
    speaking.statusBarTooltip,
    "CodeWhisper: Speaking — click or press Alt+Q to interrupt and speak"
  );

  // Busy (not paused)
  const busy = pickWorkspaceSessionState(
    {
      muted: false,
      paused: false,
      active_session_id: "sess-cw",
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "busy",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(busy.voiceActive, true);
  assert.equal(busy.voicePaused, false);
  assert.equal(busy.showStatusBar, true);
  assert.equal(busy.statusBarText, "$(sync~spin) Voice Busy");

  // Parked / muted
  const paused = pickWorkspaceSessionState(
    {
      muted: true,
      paused: true,
      active_session_id: "sess-cw",
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "parked",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(paused.voiceActive, false);
  assert.equal(paused.voicePaused, true);
  assert.equal(paused.showStatusBar, true);
  assert.equal(paused.statusBarText, "$(debug-pause) Voice Paused");

  // Idle session -> hidden
  const idle = pickWorkspaceSessionState(
    {
      muted: false,
      paused: false,
      active_session_id: null,
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "idle",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(idle.showStatusBar, false);
  assert.equal(idle.voiceActive, false);
  assert.equal(idle.voicePaused, false);
});

test("HubClient enforces strict Host, omits Origin, and auto-reloads rotated token on 401", async (t) => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codewhisper-ext-test-"));
  t.after(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  let expectedToken = "token-v1";
  const seenRequests = [];

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      seenRequests.push({
        method: req.method,
        url: req.url,
        host: req.headers.host,
        origin: req.headers.origin,
        authorization: req.headers.authorization,
        body: bodyStr ? JSON.parse(bodyStr) : null,
      });

      if (req.headers.origin !== undefined) {
        res.writeHead(403, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ detail: "Origin header is not permitted" }));
        return;
      }

      if (req.headers.authorization !== `Bearer ${expectedToken}`) {
        res.writeHead(401, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ detail: "Invalid or missing bearer token" }));
        return;
      }

      res.writeHead(200, { "Content-Type": "application/json" });
      if (req.url === "/status") {
        res.end(JSON.stringify({ ok: true, muted: false, sessions: [] }));
        return;
      }
      res.end(JSON.stringify({ ok: true, companion_connected: true }));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const port = server.address().port;
  fs.writeFileSync(path.join(tmpDir, "hub.json"), JSON.stringify({ port }), "utf8");
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "token-v1\n", "utf8");

  const client = new HubClient({ dataDir: tmpDir, timeoutMs: 1000 });

  // 1. Normal authenticated request
  const firstRes = await client.getStatus();
  assert.equal(firstRes.ok, true);
  assert.equal(firstRes.statusCode, 200);
  assert.equal(seenRequests[0].host, `127.0.0.1:${port}`);
  assert.equal(seenRequests[0].origin, undefined);
  assert.equal(seenRequests[0].authorization, "Bearer token-v1");

  // 2. Simulate Hub restart rotating hub.token -> first attempt gets 401, client reloads and retries once!
  expectedToken = "token-v2";
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "token-v2\n", "utf8");

  const focusRes = await client.postVSCodeFocus({
    window_id: "win-1",
    workspace_path: "C:\\Projects\\CodeWhisper",
    workspace_name: "CodeWhisper",
    window_focused: true,
    has_claude_tabs: true,
    claude_visible: true,
    active_claude_tab_label: "claude-voice",
    visible_claude_tabs: ["claude-voice"],
    all_claude_tab_labels: ["claude-voice"],
    overlay_suppressed: true,
  });

  assert.equal(focusRes.ok, true);
  assert.equal(focusRes.statusCode, 200);
  assert.equal(seenRequests.length, 3);
  assert.equal(seenRequests[1].authorization, "Bearer token-v1");
  assert.equal(seenRequests[2].authorization, "Bearer token-v2");
  assert.equal(seenRequests[2].origin, undefined);
  assert.equal(seenRequests[2].body.overlay_suppressed, true);
});

test("unenrolled Claude tab in same workspace returns null session, hides UI, and starts /voice", () => {
  const ws = { workspacePath: "C:\\Projects\\CodeWhisper", workspaceName: "CodeWhisper" };
  const status = {
    muted: false,
    paused: false,
    active_session_id: "sess-a",
    sessions: [
      {
        session_id: "sess-a",
        cwd: "C:\\Projects\\CodeWhisper",
        workspace_name: "CodeWhisper",
        tab_label: "Tab A",
        state: "parked",
        enrolled_voice: true,
      },
    ],
  };

  // Active tab is unenrolled "Tab B" while only "Tab A" is bound -> must NOT fall back to Tab A
  assert.equal(findWorkspaceSession(status, ws, "Tab B"), null);

  const ui = pickWorkspaceSessionState(status, ws, "Tab B");
  assert.equal(ui.showStatusBar, false);
  assert.equal(ui.voiceActive, false);
  assert.equal(ui.voicePaused, false);
  assert.equal(ui.session, null);

  assert.deepEqual(computeToggleAction(status, ws, "Tab B"), { action: "start_voice" });

  // If an unbound session exists alongside a bound one, active "Tab B" can fall back to the unbound session only
  const statusWithUnbound = {
    muted: false,
    paused: false,
    active_session_id: "sess-a",
    sessions: [
      ...status.sessions,
      {
        session_id: "sess-unbound",
        cwd: "C:\\Projects\\CodeWhisper",
        workspace_name: "CodeWhisper",
        tab_label: "",
        state: "listening",
        enrolled_voice: true,
      },
    ],
  };
  const foundUnbound = findWorkspaceSession(statusWithUnbound, ws, "Tab B");
  assert.equal(foundUnbound && foundUnbound.session_id, "sess-unbound");
});

test("multi-root workspace matches sessions in any folder via workspacePaths and workspaceNames", () => {
  const multiRoot = {
    workspacePath: "C:\\Projects\\FolderA",
    workspaceName: "FolderA",
    workspacePaths: ["C:\\Projects\\FolderA", "C:\\Projects\\FolderB"],
    workspaceNames: ["FolderA", "FolderB"],
  };
  const sessionInB = {
    session_id: "sess-b",
    cwd: "C:\\Projects\\FolderB\\subpkg",
    workspace_name: "FolderB",
    tab_label: "claude-b",
    state: "listening",
    enrolled_voice: true,
  };
  const sessionElsewhere = {
    session_id: "sess-c",
    cwd: "C:\\Projects\\FolderC",
    workspace_name: "FolderC",
    tab_label: "claude-c",
    state: "listening",
    enrolled_voice: true,
  };

  assert.equal(sessionMatchesWorkspace(sessionInB, multiRoot), true);
  assert.equal(sessionMatchesWorkspace(sessionElsewhere, multiRoot), false);

  const status = {
    muted: false,
    paused: false,
    active_session_id: "sess-b",
    sessions: [sessionInB],
  };
  const matched = findWorkspaceSession(status, multiRoot, "claude-b");
  assert.equal(matched && matched.session_id, "sess-b");

  const ui = pickWorkspaceSessionState(status, multiRoot, "claude-b");
  assert.equal(ui.voiceActive, true);
  assert.equal(ui.showStatusBar, true);
  assert.equal(ui.statusBarText, "$(mic) Listening");
});

test("HubClient error paths: 401 unchanged token avoids duplicate retry, HTML 200 fails as invalid_json, and 500 returns ok:false", async (t) => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codewhisper-ext-err-test-"));
  t.after(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  let mode = "401";
  let requestCount = 0;

  const server = http.createServer((_req, res) => {
    requestCount += 1;
    if (mode === "401") {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Unauthorized" }));
      return;
    }
    if (mode === "html200") {
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end("<html><body>Some other local service</body></html>");
      return;
    }
    if (mode === "500") {
      res.writeHead(500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ detail: "Internal Server Error" }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true }));
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const port = server.address().port;
  fs.writeFileSync(path.join(tmpDir, "hub.json"), JSON.stringify({ port }), "utf8");
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "static-wrong-token\n", "utf8");

  const client = new HubClient({ dataDir: tmpDir, timeoutMs: 1000 });

  // 1. 401 with unchanged token on disk -> MUST make only 1 HTTP request (no duplicate retry)
  mode = "401";
  requestCount = 0;
  const res401 = await client.getStatus();
  assert.equal(res401.ok, false);
  assert.equal(res401.statusCode, 401);
  assert.equal(requestCount, 1);

  // 2. 200 returning HTML -> ok: false with error: "invalid_json"
  mode = "html200";
  requestCount = 0;
  const resHtml = await client.getStatus();
  assert.equal(resHtml.ok, false);
  assert.equal(resHtml.statusCode, 200);
  assert.equal(resHtml.data, null);
  assert.equal(resHtml.error, "invalid_json");
  assert.equal(requestCount, 1);

  // 3. 500 JSON error -> ok: false
  mode = "500";
  requestCount = 0;
  const res500 = await client.getStatus();
  assert.equal(res500.ok, false);
  assert.equal(res500.statusCode, 500);
  assert.equal(requestCount, 1);
});

test("standby sessions (enrolled_voice: false) are ignored across selection, UI, and toggle", () => {
  const ws = { workspacePath: "C:\\Projects\\CodeWhisper", workspaceName: "CodeWhisper" };
  const standbySession = {
    session_id: "sess-standby",
    cwd: "C:\\Projects\\CodeWhisper",
    workspace_name: "CodeWhisper",
    tab_label: "claude-voice",
    state: "idle",
    enrolled_voice: false,
  };
  const standbyParkedEdge = {
    session_id: "sess-standby-parked",
    cwd: "C:\\Projects\\CodeWhisper",
    workspace_name: "CodeWhisper",
    tab_label: "claude-voice",
    state: "parked",
    enrolled_voice: false,
  };

  assert.equal(isEnrolledVoiceSession(standbySession), false);
  assert.equal(isEnrolledVoiceSession(standbyParkedEdge), false);
  assert.equal(isEnrolledVoiceSession(null), false);
  assert.equal(isEnrolledVoiceSession({ enrolled_voice: true }), true);
  assert.equal(isEnrolledVoiceSession({ session_id: "legacy-no-field" }), true);

  // Standby idle session alone -> hidden status bar, start_voice on toggle
  const standbyStatus = {
    muted: false,
    paused: false,
    active_session_id: "sess-standby",
    sessions: [standbySession],
  };
  assert.equal(findWorkspaceSession(standbyStatus, ws, "claude-voice"), null);

  const ui = pickWorkspaceSessionState(standbyStatus, ws, "claude-voice");
  assert.equal(ui.showStatusBar, false);
  assert.equal(ui.voiceActive, false);
  assert.equal(ui.voicePaused, false);
  assert.equal(ui.session, null);

  assert.deepEqual(computeToggleAction(standbyStatus, ws, "claude-voice"), { action: "start_voice" });

  // Even if Hub is muted or standby carries another state, enrolled_voice === false is strictly ignored
  const mutedStandbyStatus = {
    muted: true,
    paused: true,
    active_session_id: "sess-standby-parked",
    sessions: [standbyParkedEdge],
  };
  assert.equal(findWorkspaceSession(mutedStandbyStatus, ws, "claude-voice"), null);
  const mutedUi = pickWorkspaceSessionState(mutedStandbyStatus, ws, "claude-voice");
  assert.equal(mutedUi.showStatusBar, false);
  assert.equal(mutedUi.voiceActive, false);
  assert.equal(mutedUi.voicePaused, false);
  assert.deepEqual(computeToggleAction(mutedStandbyStatus, ws, "claude-voice"), { action: "start_voice" });
});

test("HubClient.postStartVoice posts exact wire payload, headers, and parses started response", async (t) => {
  assert.equal(START_VOICE_TIMEOUT_MS, 3500);

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codewhisper-start-voice-test-"));
  t.after(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  const seenRequests = [];
  let responseBody = { started: true, method: "messaging_pipe", session_id: "sess-1" };

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      seenRequests.push({
        method: req.method,
        url: req.url,
        host: req.headers.host,
        origin: req.headers.origin,
        authorization: req.headers.authorization,
        contentType: req.headers["content-type"],
        body: bodyStr ? JSON.parse(bodyStr) : null,
      });

      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(responseBody));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const port = server.address().port;
  fs.writeFileSync(path.join(tmpDir, "hub.json"), JSON.stringify({ port }), "utf8");
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "start-voice-secret\n", "utf8");

  const client = new HubClient({ dataDir: tmpDir, timeoutMs: 1000 });
  const payload = {
    workspace_path: "C:\\Projects\\CodeWhisper",
    workspace_name: "CodeWhisper",
    workspace_paths: ["C:\\Projects\\CodeWhisper", "C:\\Projects\\Other"],
    workspace_names: ["CodeWhisper", "Other"],
    tab_label: "claude-voice",
    prompt: "/voice",
  };

  const okRes = await client.postStartVoice(payload);
  assert.equal(okRes.ok, true);
  assert.equal(okRes.statusCode, 200);
  assert.deepEqual(okRes.data, { started: true, method: "messaging_pipe", session_id: "sess-1" });

  assert.equal(seenRequests.length, 1);
  assert.equal(seenRequests[0].method, "POST");
  assert.equal(seenRequests[0].url, "/control/start-voice");
  assert.equal(seenRequests[0].host, `127.0.0.1:${port}`);
  assert.equal(seenRequests[0].origin, undefined);
  assert.equal(seenRequests[0].authorization, "Bearer start-voice-secret");
  assert.equal(seenRequests[0].contentType, "application/json");
  assert.deepEqual(seenRequests[0].body, payload);

  // Also verify `{ started: false }` response parses cleanly
  responseBody = { started: false, reason: "no_live_pipe" };
  const missRes = await client.postStartVoice(payload);
  assert.equal(missRes.ok, true);
  assert.equal(missRes.statusCode, 200);
  assert.deepEqual(missRes.data, { started: false, reason: "no_live_pipe" });
});

test("HubClient.postInterrupt posts exact wire payload to /control/interrupt and parses response", async (t) => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codewhisper-interrupt-test-"));
  t.after(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  const seenRequests = [];
  let responseBody = { interrupted: true, session_id: "sess-cw", state: "speaking" };

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      seenRequests.push({
        method: req.method,
        url: req.url,
        host: req.headers.host,
        origin: req.headers.origin,
        authorization: req.headers.authorization,
        contentType: req.headers["content-type"],
        body: bodyStr ? JSON.parse(bodyStr) : null,
      });

      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(responseBody));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const port = server.address().port;
  fs.writeFileSync(path.join(tmpDir, "hub.json"), JSON.stringify({ port }), "utf8");
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "interrupt-secret\n", "utf8");

  const client = new HubClient({ dataDir: tmpDir, timeoutMs: 1000 });

  // 1. Targeted interrupt
  const targetRes = await client.postInterrupt("sess-cw");
  assert.equal(targetRes.ok, true);
  assert.equal(targetRes.statusCode, 200);
  assert.deepEqual(targetRes.data, { interrupted: true, session_id: "sess-cw", state: "speaking" });

  assert.equal(seenRequests.length, 1);
  assert.equal(seenRequests[0].method, "POST");
  assert.equal(seenRequests[0].url, "/control/interrupt");
  assert.equal(seenRequests[0].host, `127.0.0.1:${port}`);
  assert.equal(seenRequests[0].origin, undefined);
  assert.equal(seenRequests[0].authorization, "Bearer interrupt-secret");
  assert.equal(seenRequests[0].contentType, "application/json");
  assert.deepEqual(seenRequests[0].body, { target: "sess-cw" });

  // 2. Untargeted interrupt sends empty JSON object `{}`
  responseBody = { interrupted: false, reason: "not_speaking" };
  const emptyRes = await client.postInterrupt();
  assert.equal(emptyRes.ok, true);
  assert.equal(emptyRes.statusCode, 200);
  assert.deepEqual(emptyRes.data, { interrupted: false, reason: "not_speaking" });

  assert.equal(seenRequests.length, 2);
  assert.equal(seenRequests[1].method, "POST");
  assert.equal(seenRequests[1].url, "/control/interrupt");
  assert.deepEqual(seenRequests[1].body, {});
});

test("HubClient.postVoiceControl posts exact wire payload to /control/voice and parses response", async (t) => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codewhisper-voice-ctrl-test-"));
  t.after(() => {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  const seenRequests = [];
  let responseBody = {
    ok: true,
    preset_id: "xiaochen",
    label: "晓辰 (中文 HD V3)",
    voice: "zh-CN-Xiaochen:DragonHDV3Neural",
    style: "",
    role: "",
    rate: "+5%",
    persisted: true,
  };

  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const bodyStr = Buffer.concat(chunks).toString("utf8");
      seenRequests.push({
        method: req.method,
        url: req.url,
        host: req.headers.host,
        origin: req.headers.origin,
        authorization: req.headers.authorization,
        contentType: req.headers["content-type"],
        body: bodyStr ? JSON.parse(bodyStr) : null,
      });

      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(responseBody));
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));

  const port = server.address().port;
  fs.writeFileSync(path.join(tmpDir, "hub.json"), JSON.stringify({ port }), "utf8");
  fs.writeFileSync(path.join(tmpDir, "hub.token"), "voice-ctrl-secret\n", "utf8");

  const client = new HubClient({ dataDir: tmpDir, timeoutMs: 1000 });

  // 1. Cycle preset with persist: true
  const cycleRes = await client.postVoiceControl({ cycle: true, persist: true });
  assert.equal(cycleRes.ok, true);
  assert.equal(cycleRes.statusCode, 200);
  assert.deepEqual(cycleRes.data, responseBody);

  assert.equal(seenRequests.length, 1);
  assert.equal(seenRequests[0].method, "POST");
  assert.equal(seenRequests[0].url, "/control/voice");
  assert.equal(seenRequests[0].host, `127.0.0.1:${port}`);
  assert.equal(seenRequests[0].origin, undefined);
  assert.equal(seenRequests[0].authorization, "Bearer voice-ctrl-secret");
  assert.equal(seenRequests[0].contentType, "application/json");
  assert.deepEqual(seenRequests[0].body, { cycle: true, persist: true });

  // 2. Explicit voice + style + role switch
  responseBody = {
    ok: true,
    preset_id: null,
    label: "zh-CN-XiaomoNeural",
    voice: "zh-CN-XiaomoNeural",
    style: "cheerful",
    role: "Girl",
    rate: "+5%",
    persisted: true,
  };
  const explicitPayload = {
    cycle: false,
    voice: "zh-CN-XiaomoNeural",
    style: "cheerful",
    role: "Girl",
    persist: true,
  };
  const explicitRes = await client.postVoiceControl(explicitPayload);
  assert.equal(explicitRes.ok, true);
  assert.equal(explicitRes.statusCode, 200);
  assert.deepEqual(explicitRes.data, responseBody);
  assert.equal(seenRequests.length, 2);
  assert.deepEqual(seenRequests[1].body, explicitPayload);

  // 3. Omitting payload defaults to `{}`
  const emptyRes = await client.postVoiceControl();
  assert.equal(emptyRes.ok, true);
  assert.equal(seenRequests.length, 3);
  assert.deepEqual(seenRequests[2].body, {});
});

test("formatVoiceShortName extracts compact labels from parenthesized presets and Azure ShortNames", () => {
  // ASCII and fullwidth parenthesized labels
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "Ava (美式 HD V3)",
      current_voice: "en-US-Ava:DragonHDV3Neural",
    }),
    "Ava"
  );
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "晓辰 (中文 HD V3)",
      current_voice: "zh-CN-Xiaochen:DragonHDV3Neural",
    }),
    "晓辰"
  );
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "Meera（印度英语 HD V3）",
      current_voice: "en-IN-Meera:DragonHDV3Neural",
    }),
    "Meera"
  );

  // Plain custom label without parentheses
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "My Narrator",
      current_voice: "en-US-Andrew:DragonHDV3Neural",
    }),
    "My Narrator"
  );

  // Raw Azure ShortNames (when current_voice_label is empty or equals current_voice)
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "zh-CN-XiaomoNeural",
      current_voice: "zh-CN-XiaomoNeural",
    }),
    "Xiaomo"
  );
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "",
      current_voice: "en-US-Ava:DragonHDV3Neural",
    }),
    "Ava"
  );
  assert.equal(
    formatVoiceShortName({
      current_voice_label: "",
      current_voice: "en-US-EmmaMultilingualNeural",
    }),
    "Emma"
  );

  // Empty / missing fallbacks
  assert.equal(formatVoiceShortName(null), "Voice");
  assert.equal(formatVoiceShortName(undefined), "Voice");
  assert.equal(formatVoiceShortName({ current_voice: "", current_voice_label: "" }), "Voice");
});

test("buildVoicePickerItems marks active preset, supports fallback matching, prepends custom active voice, and formats style/role detail", () => {
  const presets = [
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
      id: "xiaomo",
      label: "晓墨 (活力少女)",
      voice: "zh-CN-XiaomoNeural",
      style: "cheerful",
      role: "Girl",
      rate: "+3%",
    },
  ];

  // 1. Active matching by current_voice_preset_id (case-insensitive) + style/role detail string
  const byId = buildVoicePickerItems({
    current_voice: "zh-CN-XiaomoNeural",
    current_voice_label: "晓墨 (活力少女)",
    current_voice_preset_id: "XIAOMO",
    voice_presets: presets,
  });
  assert.equal(byId.length, 3);
  assert.equal(byId[0].label, "$(blank) Ava (美式 HD V3)");
  assert.equal(byId[0].isActive, false);
  assert.equal(byId[0].detail, undefined);
  assert.equal(byId[2].label, "$(check) 晓墨 (活力少女)");
  assert.equal(byId[2].description, "zh-CN-XiaomoNeural");
  assert.equal(byId[2].detail, "style: cheerful · role: Girl");
  assert.equal(byId[2].presetId, "xiaomo");
  assert.equal(byId[2].rawLabel, "晓墨 (活力少女)");
  assert.equal(byId[2].isActive, true);

  // 2. Fallback matching by current_voice when current_voice_preset_id is absent
  const byVoice = buildVoicePickerItems({
    current_voice: "ZH-CN-XIAOCHEN:DRAGONHDV3NEURAL",
    current_voice_label: "晓辰 (中文 HD V3)",
    current_voice_preset_id: "",
    voice_presets: presets,
  });
  assert.equal(byVoice.length, 3);
  assert.equal(byVoice[1].isActive, true);
  assert.equal(byVoice[1].label, "$(check) 晓辰 (中文 HD V3)");
  assert.equal(byVoice[0].isActive, false);
  assert.equal(byVoice[2].isActive, false);

  // 3. Custom active voice not in presets -> prepended with "(Current)"
  const withCustom = buildVoicePickerItems({
    current_voice: "en-IN-Arjun:DragonHDV3Neural",
    current_voice_label: "en-IN-Arjun:DragonHDV3Neural",
    current_voice_preset_id: "",
    voice_presets: presets,
  });
  assert.equal(withCustom.length, 4);
  assert.deepEqual(withCustom[0], {
    label: "$(check) en-IN-Arjun:DragonHDV3Neural",
    description: "en-IN-Arjun:DragonHDV3Neural (Current)",
    detail: undefined,
    presetId: "",
    voice: "en-IN-Arjun:DragonHDV3Neural",
    rawLabel: "en-IN-Arjun:DragonHDV3Neural",
    isActive: true,
  });
  assert.equal(withCustom[1].isActive, false);
  assert.equal(withCustom[2].isActive, false);
  assert.equal(withCustom[3].isActive, false);

  // 4. Missing or empty voice_presets falls back to the 3 default presets (ava, xiaochen, meera)
  const fallback = buildVoicePickerItems({
    current_voice: "en-IN-Meera:DragonHDV3Neural",
    current_voice_label: "Meera (印度英语 HD V3)",
    voice_presets: [],
  });
  assert.deepEqual(
    fallback.map((i) => i.presetId),
    ["ava", "xiaochen", "meera"]
  );
  assert.equal(fallback[2].isActive, true);
  assert.equal(fallback[2].label, "$(check) Meera (印度英语 HD V3)");
});

test("pickWorkspaceSessionState populates voiceStatusBarText strictly when showStatusBar is true", () => {
  const ws = { workspacePath: "C:\\Projects\\CodeWhisper", workspaceName: "CodeWhisper" };
  const baseVoice = {
    current_voice: "zh-CN-Xiaochen:DragonHDV3Neural",
    current_voice_label: "晓辰 (中文 HD V3)",
    current_voice_preset_id: "xiaochen",
  };

  // Hidden cases: Hub offline, standby, idle -> strictly empty strings
  const offline = pickWorkspaceSessionState(null, ws, "claude-voice");
  assert.equal(offline.showStatusBar, false);
  assert.equal(offline.voiceStatusBarText, "");
  assert.equal(offline.voiceStatusBarTooltip, "");

  const standby = pickWorkspaceSessionState(
    {
      ...baseVoice,
      muted: false,
      paused: false,
      active_session_id: "sess-standby",
      sessions: [
        {
          session_id: "sess-standby",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "listening",
          enrolled_voice: false,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(standby.showStatusBar, false);
  assert.equal(standby.voiceStatusBarText, "");
  assert.equal(standby.voiceStatusBarTooltip, "");

  const idle = pickWorkspaceSessionState(
    {
      ...baseVoice,
      muted: false,
      paused: false,
      active_session_id: null,
      sessions: [
        {
          session_id: "sess-cw",
          cwd: "C:\\Projects\\CodeWhisper",
          workspace_name: "CodeWhisper",
          tab_label: "claude-voice",
          state: "idle",
          enrolled_voice: true,
        },
      ],
    },
    ws,
    "claude-voice"
  );
  assert.equal(idle.showStatusBar, false);
  assert.equal(idle.voiceStatusBarText, "");
  assert.equal(idle.voiceStatusBarTooltip, "");

  // Active states: speaking, listening, parked, busy -> voiceStatusBarText populated
  for (const state of ["speaking", "listening", "parked", "busy"]) {
    const ui = pickWorkspaceSessionState(
      {
        ...baseVoice,
        muted: state === "parked",
        paused: state === "parked",
        active_session_id: "sess-cw",
        sessions: [
          {
            session_id: "sess-cw",
            cwd: "C:\\Projects\\CodeWhisper",
            workspace_name: "CodeWhisper",
            tab_label: "claude-voice",
            state,
            enrolled_voice: true,
          },
        ],
      },
      ws,
      "claude-voice"
    );
    assert.equal(ui.showStatusBar, true, `expected showStatusBar=true for ${state}`);
    assert.equal(ui.voiceStatusBarText, "$(account) 晓辰", `expected voice text for ${state}`);
    assert.equal(
      ui.voiceStatusBarTooltip,
      "CodeWhisper Voice: 晓辰 (中文 HD V3) — click to switch",
      `expected voice tooltip for ${state}`
    );
  }
});

test("decideStartVoiceFallback waits for standby pipe on visible Claude tabs and never spawns duplicate tabs", () => {
  // 1. Pipe injection succeeded -> started
  assert.equal(
    decideStartVoiceFallback({ ok: true, data: { started: true, method: "messaging_pipe" } }, { claude_visible: true }),
    "started"
  );

  // 2. Visible OR covered brand-new Claude tab + Hub online but pipe still booting -> wait_pipe
  assert.equal(
    decideStartVoiceFallback(
      { ok: true, data: { started: false, reason: "no_standby_session_with_pipe" } },
      { claude_visible: true, has_claude_tabs: true }
    ),
    "wait_pipe"
  );
  assert.equal(
    decideStartVoiceFallback(
      { ok: true, data: { started: false, reason: "no_standby_session_with_pipe" } },
      { claude_visible: false, has_claude_tabs: true }
    ),
    "wait_pipe"
  );

  // 3. Open Claude tab (visible or covered) + Hub offline or non-pipe failure -> focus_existing (NEVER open duplicate tab!)
  assert.equal(
    decideStartVoiceFallback({ ok: false, statusCode: 0, error: "ECONNREFUSED" }, { claude_visible: true, has_claude_tabs: true }),
    "focus_existing"
  );
  assert.equal(
    decideStartVoiceFallback({ ok: false, statusCode: 0, error: "ECONNREFUSED" }, { claude_visible: false, has_claude_tabs: true }),
    "focus_existing"
  );
  assert.equal(
    decideStartVoiceFallback(
      { ok: true, data: { started: false, reason: "pipe_error:OSError" } },
      { claude_visible: true, has_claude_tabs: true }
    ),
    "focus_existing"
  );

  // 4. NO Claude tab open at all -> open_new_tab (prefilled with /voice)
  assert.equal(
    decideStartVoiceFallback(
      { ok: true, data: { started: false, reason: "no_standby_session_with_pipe" } },
      { claude_visible: false, has_claude_tabs: false }
    ),
    "open_new_tab"
  );
  assert.equal(
    decideStartVoiceFallback({ ok: false, statusCode: 0, error: "ECONNREFUSED" }, { claude_visible: false, has_claude_tabs: false }),
    "open_new_tab"
  );
});

