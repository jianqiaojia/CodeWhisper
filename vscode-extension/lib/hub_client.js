"use strict";

/**
 * Zero-dependency localhost HTTP client for CodeWhisper Voice Hub.
 * Reads `~/.codewhisper/hub.json` and `~/.codewhisper/hub.token` (or CODEWHISPER_DATA_DIR),
 * enforces strict `Host: 127.0.0.1:<port>` with NO `Origin` header,
 * and auto-reloads credentials on 401 or connection failure (when Hub restarts and rotates token).
 */

const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const DEFAULT_PORT = 8765;
const DEFAULT_TIMEOUT_MS = 1200;
const START_VOICE_TIMEOUT_MS = 3500;

class HubClient {
  /**
   * @param {{
   *   dataDir?: string,
   *   timeoutMs?: number,
   *   defaultPort?: number
   * }} [options]
   */
  constructor(options = {}) {
    this._dataDir = options.dataDir || process.env.CODEWHISPER_DATA_DIR || path.join(os.homedir(), ".codewhisper");
    this._timeoutMs = typeof options.timeoutMs === "number" && options.timeoutMs > 0
      ? options.timeoutMs
      : DEFAULT_TIMEOUT_MS;
    this._defaultPort = typeof options.defaultPort === "number" && options.defaultPort > 0
      ? options.defaultPort
      : DEFAULT_PORT;
    this._port = this._defaultPort;
    this._token = "";
    this._loaded = false;
  }

  get dataDir() {
    return this._dataDir;
  }

  get port() {
    return this._port;
  }

  /**
   * Reload port from `hub.json` and Bearer token from `hub.token`.
   * Never throws if files are missing or temporarily unreadable.
   */
  reloadCredentials() {
    let port = this._defaultPort;
    try {
      const infoPath = path.join(this._dataDir, "hub.json");
      const raw = fs.readFileSync(infoPath, "utf8");
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.port === "number" && Number.isInteger(parsed.port) && parsed.port > 0 && parsed.port <= 65535) {
        port = parsed.port;
      }
    } catch (_err) {
      // Hub may not have written hub.json yet; fall back to defaultPort.
    }

    let token = "";
    try {
      const tokenPath = path.join(this._dataDir, "hub.token");
      token = fs.readFileSync(tokenPath, "utf8").trim();
    } catch (_err) {
      token = "";
    }

    this._port = port;
    this._token = token;
    this._loaded = true;
    return { port, token };
  }

  /**
   * Perform a single raw localhost HTTP request without throwing.
   *
   * @param {"GET" | "POST"} method
   * @param {string} urlPath
   * @param {any} [body]
   * @param {number} [timeoutMs]
   * @returns {Promise<{ ok: boolean, statusCode: number, data: any, error?: string }>}
   */
  _requestOnce(method, urlPath, body, timeoutMs) {
    return new Promise((resolve) => {
      const payload = body !== undefined && body !== null ? JSON.stringify(body) : null;
      const effectiveTimeoutMs =
        typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : this._timeoutMs;
      const headers = {
        Host: `127.0.0.1:${this._port}`,
        Accept: "application/json",
      };
      if (this._token) {
        headers.Authorization = `Bearer ${this._token}`;
      }
      if (payload !== null) {
        headers["Content-Type"] = "application/json";
        headers["Content-Length"] = Buffer.byteLength(payload, "utf8");
      }

      let settled = false;
      const finish = (result) => {
        if (!settled) {
          settled = true;
          resolve(result);
        }
      };

      const req = http.request(
        {
          hostname: "127.0.0.1",
          port: this._port,
          path: urlPath,
          method,
          headers,
          timeout: effectiveTimeoutMs,
        },
        (res) => {
          const chunks = [];
          res.on("data", (chunk) => chunks.push(chunk));
          res.on("end", () => {
            const statusCode = res.statusCode || 0;
            const rawText = Buffer.concat(chunks).toString("utf8");
            let data = null;
            if (rawText) {
              try {
                data = JSON.parse(rawText);
              } catch (_err) {
                finish({
                  ok: false,
                  statusCode,
                  data: null,
                  error: "invalid_json",
                });
                return;
              }
            }
            finish({
              ok: statusCode >= 200 && statusCode < 300,
              statusCode,
              data,
            });
          });
        }
      );

      req.on("timeout", () => {
        req.destroy(new Error("timeout"));
      });

      req.on("error", (err) => {
        finish({
          ok: false,
          statusCode: 0,
          data: null,
          error: err && err.message ? err.message : "connection_error",
        });
      });

      if (payload !== null) {
        req.write(payload);
      }
      req.end();
    });
  }

  /**
   * Perform an authenticated request, auto-reloading credentials once on 401 or connection error
   * (e.g. when Hub restarts on a new port or rotates `hub.token`).
   *
   * @param {"GET" | "POST"} method
   * @param {string} urlPath
   * @param {any} [body]
   * @param {{ timeoutMs?: number }} [options]
   * @returns {Promise<{ ok: boolean, statusCode: number, data: any, error?: string }>}
   */
  async request(method, urlPath, body, options) {
    if (!this._loaded || !this._token) {
      this.reloadCredentials();
    }

    const timeoutMs = options && typeof options.timeoutMs === "number" ? options.timeoutMs : undefined;
    const prevPort = this._port;
    const prevToken = this._token;
    const first = await this._requestOnce(method, urlPath, body, timeoutMs);

    if (first.ok) {
      return first;
    }

    if (first.statusCode === 401 || first.statusCode === 0) {
      this.reloadCredentials();
      const credsChanged = this._port !== prevPort || this._token !== prevToken;
      if (credsChanged) {
        return this._requestOnce(method, urlPath, body, timeoutMs);
      }
    }

    return first;
  }

  async getStatus() {
    return this.request("GET", "/status");
  }

  async postVSCodeFocus(payload) {
    return this.request("POST", "/control/vscode-focus", payload);
  }

  async postStartVoice(payload) {
    return this.request("POST", "/control/start-voice", payload, {
      timeoutMs: START_VOICE_TIMEOUT_MS,
    });
  }

  async postMute(muted) {
    return this.request("POST", "/control/mute", { muted: Boolean(muted) });
  }

  async postInterrupt(target) {
    return this.request("POST", "/control/interrupt", target ? { target: String(target) } : {});
  }

  async postFocus(target) {
    return this.request("POST", "/control/focus", { target: String(target) });
  }

  async postVoiceControl(payload) {
    return this.request("POST", "/control/voice", payload || {});
  }
}

module.exports = {
  DEFAULT_PORT,
  DEFAULT_TIMEOUT_MS,
  START_VOICE_TIMEOUT_MS,
  HubClient,
};
