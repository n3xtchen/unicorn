// hc-session extension for pi (pi-coding-agent).
// Records the current pi session id for the enclosing herdr-core (hc) terminal.
// @ts-nocheck

import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

function resolveSocket(): string {
  if (process.env.HC_TERMINAL_SOCKET) {
    return process.env.HC_TERMINAL_SOCKET;
  }
  if (process.env.HC_SOCKET) {
    return process.env.HC_SOCKET;
  }
  const base =
    process.env.XDG_RUNTIME_DIR ||
    process.env.XDG_STATE_HOME ||
    path.join(os.homedir(), ".local", "state");
  const session = process.env.HC_SESSION || "default";
  return path.join(base, "herdr-core", session, "default.sock");
}

function getCacheDir(): string {
  return process.env.HC_SESSION_CACHE_DIR || path.join(os.homedir(), ".cache", "hc-session");
}

function logError(msg: string): void {
  const cacheDir = getCacheDir();
  const logFile = path.join(cacheDir, "error.log");
  try {
    fs.mkdirSync(cacheDir, { recursive: true });
    const ts = new Date().toISOString();
    fs.appendFileSync(logFile, `${ts} [pi-ext] ${msg}\n`, "utf8");
  } catch {
    // Never break pi.
  }
}

function recordPath(cacheDir: string, terminalId: string, socketVal: string): string {
  const sockHash = crypto.createHash("sha256").update(socketVal, "utf8").digest("hex").slice(0, 16);
  const safeTid = terminalId.replace(/[^A-Za-z0-9._-]/g, "_");
  return path.join(cacheDir, `${sockHash}__${safeTid}.json`);
}

function isPidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) {
    return false;
  }
  try {
    process.kill(pid, 0);
    return true;
  } catch (err: any) {
    // EPERM means the process exists but is owned by another user.
    return err?.code === "EPERM";
  }
}

function isDescendant(pid: number, ancestorPid: number): boolean {
  let cur = pid;
  for (let depth = 0; depth < 32; depth += 1) {
    try {
      const out = execFileSync("ps", ["-o", "ppid=", "-p", String(cur)], {
        encoding: "utf8",
        stdio: ["ignore", "pipe", "ignore"],
        timeout: 1000,
      }).trim();
      const ppid = Number.parseInt(out, 10);
      if (!Number.isInteger(ppid) || ppid <= 1) {
        return false;
      }
      if (ppid === ancestorPid) {
        return true;
      }
      cur = ppid;
    } catch {
      return false;
    }
  }
  return false;
}

function writeSessionRecord(terminalId: string, socketVal: string, ctx: any): void {
  if (!terminalId) {
    return;
  }

  let sessionId: unknown;
  try {
    sessionId = ctx?.sessionManager?.getSessionId?.();
  } catch (err: any) {
    logError(`getSessionId failed: ${err?.message ?? err}`);
    return;
  }

  if (typeof sessionId !== "string" || sessionId.length === 0) {
    return;
  }

  const cacheDir = getCacheDir();
  const target = recordPath(cacheDir, terminalId, socketVal);
  const myPid = process.pid;

  // Nested-call guard: do not overwrite a live ancestor agent's record.
  try {
    if (fs.existsSync(target)) {
      const existing = JSON.parse(fs.readFileSync(target, "utf8"));
      const existingPid = Number(existing?.pid);
      if (
        Number.isInteger(existingPid) &&
        existingPid > 0 &&
        existingPid !== myPid &&
        isPidAlive(existingPid) &&
        isDescendant(myPid, existingPid)
      ) {
        return;
      }
    }
  } catch (err: any) {
    logError(`read existing record failed: ${err?.message ?? err}`);
  }

  let cwd = process.cwd();
  try {
    const smCwd = ctx?.sessionManager?.getCwd?.();
    if (typeof smCwd === "string" && smCwd.length > 0) {
      cwd = smCwd;
    }
  } catch {
    // Fallback to process.cwd().
  }

  const payload = `${JSON.stringify(
    {
      agent: "pi",
      session_id: sessionId,
      terminal_id: terminalId,
      pid: myPid,
      cwd,
      updated_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    },
    null,
    2,
  )}\n`;

  const tmp = path.join(
    cacheDir,
    `.tmp.${myPid}.${Date.now()}.${Math.random().toString(36).slice(2)}`,
  );
  try {
    fs.mkdirSync(cacheDir, { recursive: true });
    fs.writeFileSync(tmp, payload, { encoding: "utf8", mode: 0o600 });
    fs.renameSync(tmp, target);
  } catch (err: any) {
    try {
      fs.unlinkSync(tmp);
    } catch {
      // Ignore cleanup failure.
    }
    logError(`atomic write failed: ${err?.message ?? err}`);
  }
}

export default function (pi: any) {
  const terminalId = process.env.HC_TERMINAL_ID || "";
  if (!terminalId) {
    return;
  }
  const socketVal = resolveSocket();

  // session_start fires for "startup", "reload", "new", "resume", and "fork".
  pi.on("session_start", (_event: any, ctx: any) => {
    try {
      // Ignore headless modes (print/json/rpc) so nested sub-invocations do not overwrite TUI.
      if (ctx?.mode ? ctx.mode !== "tui" : ctx?.hasUI === false) {
        return;
      }
      writeSessionRecord(terminalId, socketVal, ctx);
    } catch (err: any) {
      logError(`session_start handler error: ${err?.message ?? err}`);
    }
  });
}
