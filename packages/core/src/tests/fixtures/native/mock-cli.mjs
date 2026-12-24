#!/usr/bin/env node
import { appendFileSync, readFileSync, writeSync } from "node:fs";
import { setTimeout as delay } from "node:timers/promises";

function readControl() {
  const file = process.env.MOCK_CONTROL_FILE;
  if (!file) return {};
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return {};
  }
}

const argv = process.argv.slice(2);
const control = readControl();
const logPath = process.env.MOCK_CLI_LOG;
const captured = {};
const captureKeys = new Set([
  "MOCK_HOST_MARKER",
  "MOCK_OVERRIDE",
  "MOCK_CALL_MARKER",
  "BIODOME_TEMPLATE",
  ...(process.env.MOCK_CAPTURE_ENV ?? "")
    .split(",")
    .map((key) => key.trim())
    .filter(Boolean),
]);
for (const key of captureKeys) {
  if (Object.prototype.hasOwnProperty.call(process.env, key)) {
    captured[key] = process.env[key];
  }
}

if (logPath) {
  appendFileSync(logPath, `${JSON.stringify({ argv, cwd: process.cwd(), captured })}\n`, "utf8");
}

const out = (value) => {
  const bytes = Buffer.isBuffer(value) ? value : Buffer.from(String(value), "utf8");
  if (bytes.length > 0) writeSync(1, bytes);
};
const err = (value) => {
  const bytes = Buffer.isBuffer(value) ? value : Buffer.from(String(value), "utf8");
  if (bytes.length > 0) writeSync(2, bytes);
};

if (argv[0] === "resolve") {
  if (process.env.MOCK_RESOLVE_STDOUT !== undefined) out(process.env.MOCK_RESOLVE_STDOUT);
  if (process.env.MOCK_RESOLVE_STDERR !== undefined) err(process.env.MOCK_RESOLVE_STDERR);
  process.exit(Number(process.env.MOCK_RESOLVE_EXIT_CODE ?? "0"));
}

if (
  argv[0] === "prepare" &&
  (control.prepareStdout !== undefined ||
    control.preparePath !== undefined ||
    control.prepareExitCode !== undefined ||
    control.prepareStderr !== undefined)
) {
  const output =
    control.prepareStdout !== undefined
      ? control.prepareStdout
      : `${control.preparePrefix ?? ""}BIODOME_TEMPLATE=${control.preparePath}\n`;
  out(output);
  err(control.prepareStderr ?? "");
  process.exit(Number(control.prepareExitCode ?? "0"));
}

if (argv[0] === "vm") {
  const sub = argv[1];
  if (typeof control.vmDelayMs === "number" && control.vmDelayMs > 0) {
    await delay(control.vmDelayMs);
  }
  const fail = (message) => {
    err(`${message}\n`);
    process.exit(1);
  };
  if (sub === "fork") {
    if (control.failVmFork === true || control.failVmForkFor === argv[2]) {
      fail("fork failed");
    }
    out(control.forkStdout ?? "");
    process.exit(0);
  }
  if (sub === "rm") {
    if (control.failVmRm === true || control.failVmRmFor === argv[2]) {
      fail("rm failed");
    }
    out(control.vmStdout ?? "");
    process.exit(0);
  }
  if (sub === "exec") {
    if (control.failVmExec === true) fail("exec failed");
    if (control.execStdoutBase64) out(Buffer.from(control.execStdoutBase64, "base64"));
    if (control.execStderrBase64) err(Buffer.from(control.execStderrBase64, "base64"));
    process.exit(Number(control.execExitCode ?? 0));
  }
  if (sub === "push") {
    if (control.failVmPush === true) fail("push failed");
    out(control.vmStdout ?? "");
    process.exit(Number(control.pushExitCode ?? 0));
  }
  if (sub === "pull") {
    if (control.failVmPull === true) fail("pull failed");
    out(control.vmStdout ?? "");
    process.exit(Number(control.pullExitCode ?? 0));
  }
  out(control.vmStdout ?? "");
  process.exit(Number(control.vmExitCode ?? 0));
}

if (process.env.MOCK_STDOUT !== undefined) out(process.env.MOCK_STDOUT);
if (process.env.MOCK_STDERR !== undefined) err(process.env.MOCK_STDERR);
process.exit(Number(process.env.MOCK_EXIT_CODE ?? "0"));
