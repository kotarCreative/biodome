import { beforeEach, describe, expect, it, vi } from "vitest";
import { collectGarbage } from "../../gc/index.js";
import { collectDocker } from "../../gc/docker.js";
import { collectMicrovm } from "../../gc/microvm.js";

vi.mock("../../gc/docker.js", () => ({ collectDocker: vi.fn() }));
vi.mock("../../gc/microvm.js", () => ({ collectMicrovm: vi.fn() }));

describe("collectGarbage", () => {
  const request = { apply: false, cutoffMs: 1_700_000_000_000 };
  const empty = { items: [], warnings: [], errors: [] };
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(collectDocker).mockResolvedValue(empty);
    vi.mocked(collectMicrovm).mockResolvedValue(empty);
  });

  it("retains the other backend's results when a scan fails", async () => {
    vi.mocked(collectDocker).mockRejectedValue(new Error("daemon offline"));
    vi.mocked(collectMicrovm).mockResolvedValue({ ...empty, warnings: ["busy image"] });
    const report = await collectGarbage(request);
    expect(report.errors).toEqual(["docker: Error: daemon offline"]);
    expect(report.warnings).toEqual(["busy image"]);
  });

  it("limits a Docker request to Docker", async () => {
    await collectGarbage({ ...request, only: "docker", apply: true });
    expect(collectDocker).toHaveBeenCalledOnce();
    expect(collectMicrovm).not.toHaveBeenCalled();
  });

  it("fails closed on invalid cutoffs, ambiguous scope or cancellation", async () => {
    for (const extra of [
      { cutoffMs: NaN },
      { cutoffMs: Date.now() + 86_400_000 },
      { stateDir: "/tmp/custom" },
      { signal: AbortSignal.abort() },
    ]) {
      await expect(collectGarbage({ ...request, apply: true, ...extra })).rejects.toThrow();
    }
    expect(collectDocker).not.toHaveBeenCalled();
    expect(collectMicrovm).not.toHaveBeenCalled();
  });
});
