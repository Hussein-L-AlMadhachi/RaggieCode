import * as vscode from "vscode";
import { spawn, type ChildProcess } from "node:child_process";
import {
  ensureVenv,
  isDefaultPythonPath,
  isVenvPlatform,
} from "./venvManager";
import * as net from "node:net";
import * as path from "node:path";
import * as http from "node:http";

/** Lifecycle states surfaced through onStateChange. */
export type ServerState = "stopped" | "starting" | "running" | "error";

const READY_TIMEOUT_MS = 30_000;
const POLL_INTERVAL_MS = 300;
const PROBE_TIMEOUT_MS = 1_500;
const KILL_GRACE_MS = 3_000;
const LOG_RING_SIZE = 200;

/** What the raggie server's /identity endpoint reports about itself. */
export interface Identity {
  raggie: boolean;
  cwd?: string;
  port?: number;
  /** OS process id, used to replace an out-of-date server we reused. */
  pid?: number;
  /** Installed raggiecode version reported by the server (e.g. "1.1.1"). */
  version?: string;
  /** True when any HTTP process (raggie or not) answered on the port. */
  answered?: boolean;
}

/** Minimum raggiecode version this extension requires the backend to run. */
export const EXPECTED_BACKEND_VERSION = "1.1.1";

/**
 * True when an installed version is strictly older than the expected version.
 * Missing versions and the "dev" marker (source checkout) are treated as
 * current so development never triggers a self-upgrade loop.
 */
export function isBackendBehind(
  installed: string | undefined,
  expected: string = EXPECTED_BACKEND_VERSION
): boolean {
  if (!installed || installed === "dev") {
    return false;
  }
  return compareVersions(installed, expected) < 0;
}

function compareVersions(a: string, b: string): number {
  const segments = (v: string) =>
    v.split(".").map((n) => {
      const parsed = Number.parseInt(n, 10);
      return Number.isNaN(parsed) ? 0 : parsed;
    });
  const pa = segments(a);
  const pb = segments(b);
  const length = Math.max(pa.length, pb.length);
  for (let i = 0; i < length; i++) {
    const da = pa[i] ?? 0;
    const db = pb[i] ?? 0;
    if (da !== db) {
      return da - db;
    }
  }
  return 0;
}

export function parseIdentity(body: string): Identity {
  try {
    const payload = JSON.parse(body) as {
      service?: unknown;
      cwd?: unknown;
      port?: unknown;
      pid?: unknown;
      version?: unknown;
    };
    if (payload.service !== "raggie-acp") {
      return { raggie: false, answered: true };
    }
    return {
      raggie: true,
      cwd: typeof payload.cwd === "string" ? payload.cwd : undefined,
      port: typeof payload.port === "number" ? payload.port : undefined,
      pid: typeof payload.pid === "number" ? payload.pid : undefined,
      version:
        typeof payload.version === "string" ? payload.version : undefined,
      answered: true,
    };
  } catch {
    // HTTP body that is not JSON: a non-raggie server is listening.
    return { raggie: false, answered: true };
  }
}

/**
 * Ask the server listening on `port` what it is. Resolves
 * { raggie: false } for anything that is not a raggie server with an
 * /identity endpoint (including no listener at all).
 */
async function probeIdentity(port: number, timeoutMs: number): Promise<Identity> {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value: Identity) => {
      if (!settled) {
        settled = true;
        req.destroy();
        resolve(value);
      }
    };

    // The tsconfig lib is ES2022 without DOM, so the typed global fetch is not
    // guaranteed; probe with node:http instead.
    const req = http.get(
      { host: "127.0.0.1", port, path: "/identity", timeout: timeoutMs },
      (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk: string) => {
          body += chunk;
        });
        res.on("end", () => finish(parseIdentity(body)));
        res.on("error", () => finish({ raggie: false }));
      }
    );
    req.on("timeout", () => finish({ raggie: false }));
    req.on("error", () => finish({ raggie: false }));
  });
}

/** Compare absolute paths; case-insensitive on win32, case-sensitive elsewhere. */
export function isSamePath(a: string, b: string): boolean {
  const normalize = (p: string) => {
    const resolved = path.resolve(p);
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
  };
  return normalize(a) === normalize(b);
}

/**
 * Grab a free ephemeral port by briefly binding to port 0 on loopback.
 * Iterative: a single promise, no recursion.
 */
function pickFreePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    let found = 0;
    server.once("error", (err: Error) => {
      server.close();
      reject(err);
    });
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      if (addr && typeof addr === "object") {
        found = addr.port;
      }
      server.close(() => {
        if (found > 0) {
          resolve(found);
        } else {
          reject(new Error("could not pick a free port"));
        }
      });
    });
  });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** True while the OS reports a process with `pid` still exists. */
function isPidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/**
 * Owns the lifecycle of the `raggie` CLI server process for the workspace.
 * Emits state transitions and (once per incident) an error message built from
 * the most recent log lines.
 */
export class RaggieServerManager {
  private state: ServerState = "stopped";
  private child: ChildProcess | null = null;
  /** True when the running server was already up before start() (not ours). */
  private external = false;
  /** pid of an external server we reused, so it can be replaced on upgrade. */
  private externalPid?: number;
  /** Actual port the running server answers on; undefined until bound. */
  private boundPort?: number;
  /** Incremented on start/stop so stale async loops become no-ops. */
  private generation = 0;
  private logs: string[] = [];
  private errorSurfaced = false;
  private backendUpdateAttempted = false;
  private disposed = false;

  private readonly stateEmitter = new vscode.EventEmitter<ServerState>();
  private readonly errorEmitter = new vscode.EventEmitter<string>();
  private readonly backendBehindEmitter = new vscode.EventEmitter<{
    installed: string;
    expected: string;
  }>();

  /** Fires on every lifecycle transition: stopped/starting/running/error. */
  readonly onStateChange = this.stateEmitter.event;
  /** Fires at most once per incident with a message including recent logs. */
  readonly onError = this.errorEmitter.event;
  /** Fires once per session when the running backend is older than expected. */
  readonly onBackendBehind = this.backendBehindEmitter.event;

  constructor(
    private readonly output: vscode.OutputChannel,
    private readonly getCwd: () => string | undefined
  ) {}

  get current(): ServerState {
    return this.state;
  }

  /**
   * Verified port of THIS window's raggie server while running, otherwise
   * undefined. Deliberately no configured-port fallback: while starting,
   * stopped, or errored, the configured port may belong to another window's
   * project instance, and silently hitting it would surface that project's
   * chats in this window. Callers must handle undefined (not running here).
   */
  get port(): number | undefined {
    return this.isState("running") ? this.boundPort : undefined;
  }

  /**
   * Resolve with this window's server port once it is running, or reject if
   * the server is stopped, errors, is disposed, or never becomes ready in
   * time. Used by the bridge to hold requests while the backend boots instead
   * of failing them with a "not running" error.
   */
  waitUntilReady(timeoutMs: number = READY_TIMEOUT_MS): Promise<number> {
    const currentPort = this.port;
    if (currentPort !== undefined) {
      return Promise.resolve(currentPort);
    }
    return new Promise((resolve, reject) => {
      const deadline = Date.now() + timeoutMs;
      const timer = setInterval(() => {
        const port = this.port;
        if (port !== undefined) {
          clearInterval(timer);
          resolve(port);
          return;
        }
        if (this.disposed || this.isState("error") || this.isState("stopped")) {
          clearInterval(timer);
          reject(new Error("Raggie server is not available."));
          return;
        }
        if (Date.now() >= deadline) {
          clearInterval(timer);
          reject(new Error("The Raggie server did not become ready in time."));
        }
      }, POLL_INTERVAL_MS);
    });
  }

  async start(): Promise<void> {
    if (this.state === "starting" || this.state === "running") {
      return;
    }

    // Mark starting immediately so the status bar, the UI loader, and any
    // waiting bridge request see "starting" through the whole boot (identity
    // probe + spawn + readiness) instead of a misleading "stopped" gap.
    this.setState("starting");

    const config = vscode.workspace.getConfiguration("raggie");
    const configuredPort = config.get<number>("server.port", 8765);
    const expectedCwd = this.getCwd();

    this.generation++;
    const gen = this.generation;
    this.errorSurfaced = false;
    this.logs = [];

    // Identify whatever is on the configured port. A raggie server for THIS
    // window's project (e.g. after a VS Code window reload) can be reused;
    // anything else must be left alone and we spawn our own server elsewhere.
    const identity = await probeIdentity(configuredPort, PROBE_TIMEOUT_MS);
    if (gen !== this.generation) {
      return;
    }
    if (
      identity.raggie &&
      expectedCwd !== undefined &&
      identity.cwd !== undefined &&
      isSamePath(identity.cwd, expectedCwd)
    ) {
      this.external = true;
      this.externalPid = identity.pid;
      this.boundPort = identity.port ?? configuredPort;
      this.checkBackendVersion(identity);
      this.setState("running");
      return;
    }

    let spawnPort = configuredPort;
    if (identity.raggie) {
      spawnPort = await pickFreePort();
      if (gen !== this.generation) {
        return;
      }
      this.appendLog(
        `[raggie] port ${configuredPort} is used by a different project's raggie server (cwd: ${
          identity.cwd ?? "<unknown>"
        }); starting on a separate port`
      );
    } else if (identity.answered) {
      // Something non-raggie answered on the port; never attach to it.
      spawnPort = await pickFreePort();
      if (gen !== this.generation) {
        return;
      }
      this.appendLog(
        `[raggie] port ${configuredPort} is used by a non-raggie process; starting on a separate port`
      );
    }

    let pythonPath = config.get<string>("server.pythonPath", "raggie");
    const role = config.get<string>("server.role", "code");
    const extraArgs = config.get<string[]>("server.args", []);

    // On Linux/BSD, when the pythonPath was left at its default, bootstrap
    // (once) and use the dedicated stdlib venv instead of PATH resolution.
    if (isVenvPlatform() && isDefaultPythonPath(config)) {
      try {
        pythonPath = await ensureVenv(this.output);
      } catch (err) {
        this.fail(`Failed to prepare the Raggie Python environment: ${String(err)}`);
        return;
      }
      if (gen !== this.generation) {
        return;
      }
    }
    const args = [
      role,
      ".",
      "--web",
      "--acp-port",
      String(spawnPort),
      ...extraArgs,
    ];

    this.appendLog(
      `[raggie] starting: ${pythonPath} ${args.join(" ")} (cwd: ${expectedCwd ?? "<none>"})`
    );

    const child = spawn(pythonPath, args, {
      cwd: expectedCwd,
      // Plain spawn resolves commands via PATH when no path separator is
      // present, and executes the file directly when one is.
    });
    this.child = child;
    this.external = false;
    this.externalPid = undefined;
    this.setState("starting");

    // Capture the bound port the child announces on stdout so the readiness
    // poll can also verify the child itself when serve_http had to fall back
    // from the requested port (e.g. another window's server owns it).
    let announcedPort: number | undefined;
    const announceRe = /raggie web ui: http:\/\/127\.0\.0\.1:(\d+)\//;
    child.stdout?.on("data", (chunk: Buffer) => {
      const text = String(chunk);
      this.appendLog(text);
      if (announcedPort === undefined) {
        const match = announceRe.exec(text);
        if (match) {
          announcedPort = Number(match[1]);
        }
      }
    });
    child.stderr?.on("data", (chunk: Buffer) => this.appendLog(String(chunk)));

    child.on("error", (err: Error) => {
      if (gen !== this.generation) {
        return;
      }
      this.appendLog(`[raggie] failed to spawn: ${err.message}`);
      this.fail(`Failed to start the Raggie server: ${err.message}`);
    });

    child.on("exit", (code: number | null, signal: string | null) => {
      if (gen !== this.generation) {
        return;
      }
      this.appendLog(`[raggie] exited (code: ${code}, signal: ${signal})`);
      if (this.state === "starting" || this.state === "running") {
        this.fail(
          `The Raggie server exited unexpectedly (code: ${code}, signal: ${signal}).`
        );
      }
    });

    // Iterative readiness poll, no recursion. Only trust a raggie server
    // whose identity matches this window's project directory. The child may
    // have fallen back to a different port than the one we requested, so the
    // announced port is probed as well.
    const deadline = Date.now() + READY_TIMEOUT_MS;
    while (gen === this.generation && Date.now() < deadline) {
      const candidates =
        announcedPort !== undefined && announcedPort !== spawnPort
          ? [spawnPort, announcedPort]
          : [spawnPort];
      let readyPort: number | undefined;
      let readyIdentity: Identity | undefined;
      for (const candidate of candidates) {
        const identity = await probeIdentity(candidate, PROBE_TIMEOUT_MS);
        if (gen !== this.generation) {
          return;
        }
        if (
          identity.raggie &&
          expectedCwd !== undefined &&
          identity.cwd !== undefined &&
          isSamePath(identity.cwd, expectedCwd)
        ) {
          readyPort = candidate;
          readyIdentity = identity;
          break;
        }
      }
      if (readyIdentity && readyPort !== undefined) {
        // If our child already died but a raggie server for this same project
        // answers on the port, the listener is an external process; remember
        // that so stop() does not kill it.
        if (child.exitCode !== null || child.signalCode !== null) {
          this.external = true;
          this.externalPid = readyIdentity.pid;
          this.child = null;
        }
        this.boundPort = readyIdentity.port ?? readyPort;
        this.checkBackendVersion(readyIdentity);
        this.setState("running");
        return;
      }
      if (child.exitCode !== null || child.signalCode !== null) {
        break;
      }
      await sleep(POLL_INTERVAL_MS);
    }

    if (gen !== this.generation) {
      return;
    }
    if (this.isState("starting")) {
      // Server never became ready; take our child down and report.
      void this.killChild(child);
      this.child = null;
      this.fail(
        `The Raggie server did not become ready on port ${spawnPort} within ${
          READY_TIMEOUT_MS / 1000
        }s.`
      );
    }
  }

  async stop(force = false): Promise<void> {
    this.generation++;
    const child = this.child;
    const wasExternal = this.external;
    const externalPid = this.externalPid;
    this.child = null;
    this.external = false;
    this.externalPid = undefined;
    this.boundPort = undefined;
    this.errorSurfaced = false;

    if (child && !wasExternal && child.exitCode === null) {
      this.appendLog("[raggie] stopping server");
      // Stopped first so the exit handler does not fire an error for this kill.
      this.setState("stopped");
      await this.killChild(child);
      return;
    }

    if (wasExternal) {
      if (force && externalPid !== undefined) {
        this.appendLog(
          `[raggie] stopping external server (pid ${externalPid}) for upgrade`
        );
        this.setState("stopped");
        await this.killPid(externalPid);
        return;
      }
      this.appendLog("[raggie] leaving external server running");
    }

    this.setState("stopped");
  }

  async restart(force = false): Promise<void> {
    await this.stop(force);
    await this.start();
  }

  /** Last LOG_RING_SIZE lines of combined stdout/stderr. */
  getRecentLogs(): string {
    return this.logs.join("\n");
  }

  dispose(): void {
    this.disposed = true;
    this.generation++;
    const child = this.child;
    this.child = null;
    if (child && !this.external && child.exitCode === null) {
      void this.killChild(child);
    }
    this.external = false;
    this.externalPid = undefined;
    this.boundPort = undefined;
    this.stateEmitter.dispose();
    this.errorEmitter.dispose();
    this.backendBehindEmitter.dispose();
  }

  private setState(state: ServerState): void {
    this.state = state;
    this.stateEmitter.fire(state);
  }

  /** Report an error exactly once per incident (reset on start/stop). */
  private fail(message: string): void {
    this.setState("error");
    if (this.errorSurfaced) {
      return;
    }
    this.errorSurfaced = true;
    const logs = this.getRecentLogs();
    this.errorEmitter.fire(logs ? `${message}\n${logs}` : message);
  }

  /** State check via method so TS does not narrow this.state in loops. */
  private isState(state: ServerState): boolean {
    return this.state === state;
  }

  /**
   * Fire onBackendBehind when the running server reports a version older than
   * the expected one. Attempts only once per manager lifetime and defers the
   * fire to the next task so a handler that restarts the server does not
   * re-enter start() mid-flight.
   */
  private checkBackendVersion(identity: Identity): void {
    if (this.backendUpdateAttempted) {
      return;
    }
    const installed = identity.version;
    if (!isBackendBehind(installed)) {
      return;
    }
    this.backendUpdateAttempted = true;
    const payload = {
      installed: installed ?? "unknown",
      expected: EXPECTED_BACKEND_VERSION,
    };
    setTimeout(() => {
      if (!this.disposed) {
        this.backendBehindEmitter.fire(payload);
      }
    }, 0);
  }

  private appendLog(chunk: string): void {
    for (const line of chunk.split(/\r?\n/)) {
      if (line.length === 0) {
        continue;
      }
      this.logs.push(line);
      if (this.logs.length > LOG_RING_SIZE) {
        this.logs.splice(0, this.logs.length - LOG_RING_SIZE);
      }
      this.output.appendLine(line);
    }
  }

  /** SIGTERM, then SIGKILL after a grace period on unix; taskkill on win32. */
  private async killChild(child: ChildProcess): Promise<void> {
    if (child.exitCode !== null || child.signalCode !== null) {
      return;
    }
    if (process.platform === "win32") {
      if (child.pid !== undefined) {
        spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"]);
      }
      return;
    }

    child.kill("SIGTERM");
    // Iterative grace-period wait, no recursion.
    const deadline = Date.now() + KILL_GRACE_MS;
    while (
      child.exitCode === null &&
      child.signalCode === null &&
      Date.now() < deadline
    ) {
      await sleep(100);
    }
    if (child.exitCode === null && child.signalCode === null) {
      child.kill("SIGKILL");
    }
  }

  /** SIGTERM/SIGKILL an external server we reused, by pid (upgrade path). */
  private async killPid(pid: number): Promise<void> {
    if (process.platform === "win32") {
      spawn("taskkill", ["/pid", String(pid), "/T", "/F"]);
      return;
    }
    try {
      process.kill(pid, "SIGTERM");
    } catch {
      return; // already gone
    }
    // Iterative grace-period wait, no recursion.
    const deadline = Date.now() + KILL_GRACE_MS;
    while (Date.now() < deadline) {
      if (!isPidAlive(pid)) {
        return;
      }
      await sleep(100);
    }
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      // already gone
    }
  }
}
