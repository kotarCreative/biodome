import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  ACTION_RESULT_MAX_BYTES,
  createActionTimer,
  readActionResult,
} from "../../core/action-result.js";

describe("structured action results", () => {
  let root: string;
  let artifacts: string;
  let path: string;
  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), "biodome-result-"));
    artifacts = join(root, "artifacts");
    mkdirSync(artifacts);
    path = join(artifacts, "result.json");
  });
  afterEach(() => rmSync(root, { recursive: true, force: true }));

  function read(document: unknown) {
    writeFileSync(path, JSON.stringify(document));
    return readActionResult(path, artifacts, "current");
  }

  it("returns arbitrary domain results without interpreting their verdict", () => {
    expect(read({ runId: "current", result: { verdict: "reproduced", exitCode: 42 } })).toEqual({
      result: { verdict: "reproduced", exitCode: 42 },
    });
  });

  it.each([
    null,
    [],
    { result: {} },
    { runId: "current", result: null },
    { runId: "current", result: [] },
    { runId: "current", result: "done" },
  ])("rejects malformed result documents: %j", (document) => {
    expect(() => read(document)).toThrow();
  });

  it("rejects results left by an earlier invocation", () => {
    expect(() => read({ runId: "old", result: { verdict: "passed" } })).toThrow(/runId/);
  });

  it("rejects invalid, nonfinite and oversized JSON", () => {
    for (const contents of ["", "broken", '{"runId":"current","result":{"number":1e309}}']) {
      writeFileSync(path, contents);
      expect(() => readActionResult(path, artifacts, "current")).toThrow();
    }
    writeFileSync(path, " ".repeat(ACTION_RESULT_MAX_BYTES + 1));
    expect(() => readActionResult(path, artifacts, "current")).toThrow(/exceed/);
    writeFileSync(
      path,
      Buffer.concat([
        Buffer.from('{"runId":"current","result":{"text":"'),
        Buffer.from([0xff]),
        Buffer.from('"}}'),
      ]),
    );
    expect(() => readActionResult(path, artifacts, "current")).toThrow();
  });

  it("bounds nesting before schema decoding or serialization", () => {
    writeFileSync(
      path,
      '{"runId":"current","result":{"nested":' + "[".repeat(70) + "0" + "]".repeat(70) + "}}",
    );
    expect(() => readActionResult(path, artifacts, "current")).toThrow(/nesting/);
  });

  it("rejects directories and symlinks rather than following arbitrary host files", () => {
    expect(() => readActionResult(artifacts, artifacts, "current")).toThrow();
    const outside = join(root, "outside.json");
    writeFileSync(outside, JSON.stringify({ runId: "current", result: {} }));
    symlinkSync(outside, path);
    expect(() => readActionResult(path, artifacts, "current")).toThrow(/inside/);
    rmSync(path);
    writeFileSync(join(artifacts, "actual.json"), JSON.stringify({ runId: "current", result: {} }));
    symlinkSync(join(artifacts, "actual.json"), path);
    expect(() => readActionResult(path, artifacts, "current")).toThrow();
  });
});

describe("action timings", () => {
  it("accounts for cleanup in the total and separates each execution stage", () => {
    let now = 0;
    const timer = createActionTimer(() => now);
    now = 10;
    timer.phase("executing");
    now = 30;
    timer.phase("collecting");
    now = 50;
    timer.phase("cleaning-up");
    now = 80;
    expect(timer.snapshot()).toEqual({
      prepareMs: 10,
      executeMs: 20,
      collectMs: 20,
      cleanupMs: 30,
      totalMs: 80,
    });
    now = 100;
    expect(timer.snapshot().totalMs).toBe(100);
    expect(timer.snapshot().cleanupMs).toBe(50);
  });
});
