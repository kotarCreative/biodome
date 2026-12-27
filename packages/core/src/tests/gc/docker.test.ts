import { parse } from "yaml";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPlan } from "../../core/plan.js";
import {
  BIODOME_DOCKER_LABELS,
  BIODOME_DOCKER_RESOURCE_KINDS,
  biodomeDockerLabels,
  generateCompose,
} from "../../docker/generators/compose.js";
import { collectDocker } from "../../gc/docker.js";

const { execFileMock } = vi.hoisted(() => ({ execFileMock: vi.fn() }));

vi.mock("node:child_process", () => ({ execFile: execFileMock }));

const CUTOFF_MS = Date.UTC(2024, 0, 1);
const OLD_TIME = "2023-01-01T00:00:00.000Z";
const NEW_TIME = "2024-06-01T00:00:00.000Z";
const PROJECT = "project-a";
const HEX_SUFFIX = "a1b2c3d4";

interface MockImage {
  Id: string;
  RepoTags: string[] | null;
  Created: string;
  Size: number;
  Config: { Labels: Record<string, string> };
}

interface MockVolume {
  Name: string;
  CreatedAt: string;
  Labels: Record<string, string>;
  Driver?: string;
  Scope?: string;
  Options?: unknown;
}

interface MockContainer {
  Id: string;
  Image: string;
  Config?: { Image?: string };
  Mounts?: Array<{ Type: string; Name?: string }>;
  HostConfig?: { Binds?: string[] };
  State?: { Status: string };
}

interface DockerInvocation {
  args: string[];
  env?: Record<string, string | undefined>;
}

interface MockDocker {
  images: MockImage[];
  volumes: MockVolume[];
  containers: MockContainer[];
  invocations: DockerInvocation[];
  calls: string[][];
  failures: Map<string, string>;
  failRemoval: Set<string>;
  contextName: string;
  contextEndpoint: string;
  psCalls: number;
  onCall?: (args: string[]) => void;
}

type ExecCallback = (
  error: (Error & { code?: number }) | null,
  stdout: string,
  stderr: string,
) => void;

function installDockerMock(): MockDocker {
  const state: MockDocker = {
    images: [],
    volumes: [],
    containers: [],
    invocations: [],
    calls: [],
    failures: new Map(),
    failRemoval: new Set(),
    contextName: "default",
    contextEndpoint: "unix:///var/run/docker.sock",
    psCalls: 0,
  };

  execFileMock.mockReset();
  execFileMock.mockImplementation(
    (
      command: string,
      args: string[],
      options: { env?: Record<string, string | undefined> } | undefined,
      callback: ExecCallback,
    ): void => {
      expect(command).toBe("docker");
      const env = options?.env ? { ...options.env } : undefined;
      state.calls.push([...args]);
      state.invocations.push({ args: [...args], env });
      if (args[0] === "ps") state.psCalls += 1;
      state.onCall?.(args);

      const respond = (code: number, stdout = "", stderr = ""): void => {
        if (code === 0) {
          callback(null, stdout, "");
        } else {
          callback(
            Object.assign(new Error(stderr || `docker exited with code ${code}`), { code }),
            stdout,
            stderr,
          );
        }
      };

      const failure = state.failures.get(args.slice(0, 2).join(" "));
      if (failure) return respond(1, "", failure);

      if (args[0] === "context" && args[1] === "show") {
        return respond(0, `${state.contextName}\n`);
      }
      if (args[0] === "context" && args[1] === "inspect") {
        return respond(
          0,
          JSON.stringify([
            {
              Name: state.contextName,
              Endpoints: { docker: { Host: state.contextEndpoint } },
            },
          ]),
        );
      }
      if (args[0] === "ps") {
        return respond(0, state.containers.map((container) => container.Id).join("\n"));
      }
      if (args[0] === "container" && args[1] === "inspect") {
        const found = args
          .slice(2)
          .map((id) => state.containers.find((container) => container.Id === id));
        if (found.some((container) => container === undefined)) {
          return respond(1, "", "Error: No such container");
        }
        return respond(0, JSON.stringify(found));
      }
      if (args[0] === "image" && args[1] === "ls") {
        return respond(0, Array.from(new Set(state.images.map((image) => image.Id))).join("\n"));
      }
      if (args[0] === "image" && args[1] === "inspect") {
        const found = args.slice(2).map((id) => state.images.find((image) => image.Id === id));
        if (found.some((image) => image === undefined)) {
          return respond(1, "", "Error: No such image");
        }
        return respond(0, JSON.stringify(found));
      }
      if (args[0] === "image" && args[1] === "rm") {
        const id = args[args.length - 1];
        if (state.failRemoval.has(`image:${id}`)) {
          return respond(1, "", `conflict: unable to delete ${id}`);
        }
        state.images = state.images.filter((image) => image.Id !== id);
        return respond(0, `Deleted: ${id}\n`);
      }
      if (args[0] === "volume" && args[1] === "ls") {
        return respond(0, state.volumes.map((volume) => volume.Name).join("\n"));
      }
      if (args[0] === "volume" && args[1] === "inspect") {
        const found = args
          .slice(2)
          .map((name) => state.volumes.find((volume) => volume.Name === name));
        if (found.some((volume) => volume === undefined)) {
          return respond(1, "", "Error: No such volume");
        }
        return respond(0, JSON.stringify(found));
      }
      if (args[0] === "volume" && args[1] === "rm") {
        const name = args[2];
        if (state.failRemoval.has(`volume:${name}`)) {
          return respond(1, "", `volume is in use: ${name}`);
        }
        state.volumes = state.volumes.filter((volume) => volume.Name !== name);
        return respond(0, `${name}\n`);
      }
      return respond(1, "", `unexpected docker command: ${args.join(" ")}`);
    },
  );

  return state;
}

function deploymentIdFor(id: string, suffix = HEX_SUFFIX): string {
  return `${id.toLowerCase().replace(/[^a-z0-9_-]/g, "-")}-${suffix}`;
}

function stagingTagFor(id: string, project = PROJECT): string {
  return `${project}-dev:${deploymentIdFor(id)}-build`;
}

function makeImage(id: string, overrides: Partial<MockImage> = {}): MockImage {
  return {
    Id: id,
    RepoTags: [stagingTagFor(id)],
    Created: OLD_TIME,
    Size: 1024,
    Config: {
      Labels: biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.devImage),
    },
    ...overrides,
  };
}

function volumeLabels(composeProject: string, extra: Record<string, string> = {}) {
  return {
    ...biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.nodeModulesVolume),
    "com.docker.compose.project": composeProject,
    ...extra,
  };
}

function makeVolume(composeProject: string, overrides: Partial<MockVolume> = {}): MockVolume {
  return {
    Name: `${composeProject}_node_modules`,
    CreatedAt: OLD_TIME,
    Labels: volumeLabels(composeProject),
    Driver: "local",
    Scope: "local",
    Options: null,
    ...overrides,
  };
}

function rmCalls(state: MockDocker): string[][] {
  return state.calls.filter((args) => args[1] === "rm");
}

const originalEnv = {
  DOCKER_HOST: process.env.DOCKER_HOST,
  DOCKER_CONTEXT: process.env.DOCKER_CONTEXT,
};

let state: MockDocker;

beforeEach(() => {
  delete process.env.DOCKER_HOST;
  delete process.env.DOCKER_CONTEXT;
  state = installDockerMock();
});

afterEach(() => {
  for (const [key, value] of Object.entries(originalEnv)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
});

describe("Docker generator GC labels", () => {
  it("positively labels the dev image and managed node_modules volume", () => {
    const plan = createPlan("my-app");
    plan.build.nodeModulesVolume = true;
    plan.build.venvVolume = true;
    plan.build.vendorVolume = true;

    const compose = parse(generateCompose(plan)) as {
      services: { dev: { build: { labels: Record<string, string> } } };
      volumes: Record<string, { labels?: Record<string, string> }>;
    };
    const imageLabels = {
      [BIODOME_DOCKER_LABELS.managed]: "true",
      [BIODOME_DOCKER_LABELS.rebuildable]: "true",
      [BIODOME_DOCKER_LABELS.project]: "my-app",
      [BIODOME_DOCKER_LABELS.kind]: BIODOME_DOCKER_RESOURCE_KINDS.devImage,
    };
    expect(compose.services.dev.build.labels).toEqual(imageLabels);
    expect(compose.volumes.node_modules.labels).toEqual({
      ...imageLabels,
      [BIODOME_DOCKER_LABELS.kind]: BIODOME_DOCKER_RESOURCE_KINDS.nodeModulesVolume,
    });
    // Only the node_modules cache is managed/rebuildable for cross-project GC.
    expect(compose.volumes.venv.labels).toBeUndefined();
    expect(compose.volumes.vendor.labels).toBeUndefined();

    const plain = parse(generateCompose(createPlan("plain"))) as {
      volumes: Record<string, unknown>;
    };
    expect(plain.volumes.node_modules).toBeUndefined();
  });

  it("does not label user-defined node_modules named or source volumes", () => {
    const named = createPlan("my-app");
    named.build.nodeModulesVolume = true;
    named.runtime.namedVolumes.push({ name: "node_modules" });
    const namedCompose = parse(generateCompose(named)) as {
      volumes: Record<string, { labels?: Record<string, string> }>;
    };
    expect(namedCompose.volumes.node_modules).toEqual({});

    const source = createPlan("my-app");
    source.build.nodeModulesVolume = true;
    source.runtime.volumes.push({
      name: "node-modules-source",
      type: "local",
      source: "node_modules",
      target: "/workspace/node_modules",
    });
    const sourceCompose = parse(generateCompose(source)) as {
      volumes: Record<string, { labels?: Record<string, string> }>;
    };
    expect(sourceCompose.volumes.node_modules).toEqual({});
  });
});

describe("collectDocker", () => {
  it("collects only old, unused, positively labeled rebuildable resources in dry run", async () => {
    state.images = [
      makeImage("img-old", { Size: 2048 }),
      makeImage("img-legacy", { Config: { Labels: {} } }),
      makeImage("img-not-rebuildable", {
        Config: {
          Labels: {
            ...biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.devImage),
            [BIODOME_DOCKER_LABELS.rebuildable]: "false",
          },
        },
      }),
      makeImage("img-new", { Created: NEW_TIME }),
      makeImage("img-used"),
      makeImage("img-shared", {
        RepoTags: [stagingTagFor("img-shared"), `${PROJECT}-dev:other-12345678-build`],
      }),
      makeImage("img-dangling", { RepoTags: null }),
      makeImage("img-wrong-kind", {
        Config: {
          Labels: biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.nodeModulesVolume),
        },
      }),
      makeImage("img-missing-kind", {
        Config: {
          Labels: {
            [BIODOME_DOCKER_LABELS.managed]: "true",
            [BIODOME_DOCKER_LABELS.rebuildable]: "true",
            [BIODOME_DOCKER_LABELS.project]: PROJECT,
          },
        },
      }),
      makeImage("img-empty-project", {
        Config: {
          Labels: {
            ...biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.devImage),
            [BIODOME_DOCKER_LABELS.project]: "  ",
          },
        },
      }),
      makeImage("img-user-tag", { RepoTags: ["user-app:latest"] }),
      makeImage("img-bad-deployment", { RepoTags: [`${PROJECT}-dev:deploy-123-build`] }),
      makeImage("img-wrong-project-tag", {
        RepoTags: [`other-project-dev:${deploymentIdFor("wrong")}-build`],
      }),
    ];
    state.volumes = [
      makeVolume("vol-old-proj"),
      makeVolume("vol-legacy-proj", { Labels: {} }),
      makeVolume("vol-not-rebuildable-proj", {
        Labels: volumeLabels("vol-not-rebuildable-proj", {
          [BIODOME_DOCKER_LABELS.managed]: "false",
        }),
      }),
      makeVolume("vol-new-proj", { CreatedAt: NEW_TIME }),
      makeVolume("vol-used-proj"),
      makeVolume("vol-external-proj", {
        Labels: volumeLabels("vol-external-proj", {
          "com.docker.compose.volume.external": "true",
        }),
      }),
      makeVolume("vol-remote-scope", { Scope: "global" }),
      makeVolume("vol-missing-scope", { Scope: undefined }),
      makeVolume("vol-remote-driver", { Driver: "nfs" }),
      makeVolume("vol-missing-driver", { Driver: undefined }),
      makeVolume("vol-driver-options", { Options: { type: "nfs", o: "addr=10.0.0.1" } }),
      makeVolume("vol-wrong-kind", {
        Labels: volumeLabels("vol-wrong-kind", {
          ...biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.devImage),
        }),
      }),
      makeVolume("vol-missing-kind", {
        Labels: {
          [BIODOME_DOCKER_LABELS.managed]: "true",
          [BIODOME_DOCKER_LABELS.rebuildable]: "true",
          [BIODOME_DOCKER_LABELS.project]: PROJECT,
          "com.docker.compose.project": "vol-missing-kind",
        },
      }),
      makeVolume("vol-empty-project", {
        Labels: volumeLabels("vol-empty-project", {
          [BIODOME_DOCKER_LABELS.project]: "",
        }),
      }),
      makeVolume("vol-wrong-suffix", { Name: "vol-wrong-suffix_node_modules_cache" }),
      makeVolume("vol-prefix-mismatch", {
        Labels: volumeLabels("vol-prefix-mismatch", {
          "com.docker.compose.project": "different-project",
        }),
      }),
      makeVolume("vol-missing-compose-project", {
        Labels: biodomeDockerLabels(PROJECT, BIODOME_DOCKER_RESOURCE_KINDS.nodeModulesVolume),
      }),
    ];
    state.containers = [
      {
        Id: "container-stopped",
        Image: "img-used",
        State: { Status: "exited" },
        Mounts: [{ Type: "volume", Name: "vol-used-proj_node_modules" }],
      },
    ];

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: false });

    expect(result.errors).toEqual([]);
    expect(result.items).toEqual([
      {
        kind: "image",
        id: "img-old",
        tag: stagingTagFor("img-old"),
        timestampMs: Date.parse(OLD_TIME),
        bytes: 2048,
        removed: false,
      },
      {
        kind: "volume",
        id: "vol-old-proj_node_modules",
        timestampMs: Date.parse(OLD_TIME),
        removed: false,
      },
    ]);
    expect(state.calls.some((args) => args[0] === "ps" && args.includes("--all"))).toBe(true);
    expect(rmCalls(state)).toEqual([]);
    expect(state.calls.some((args) => args.some((arg) => arg === "--force" || arg === "-f"))).toBe(
      false,
    );
  });

  it("removes eligible resources without force and reports removed items", async () => {
    state.images = [makeImage("img-old"), makeImage("img-legacy", { Config: { Labels: {} } })];
    state.volumes = [makeVolume("vol-old-proj"), makeVolume("vol-legacy-proj", { Labels: {} })];

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.errors).toEqual([]);
    expect(result.items.map((item) => [item.kind, item.id, item.removed])).toEqual([
      ["image", "img-old", true],
      ["volume", "vol-old-proj_node_modules", true],
    ]);
    expect(rmCalls(state)).toEqual([
      ["image", "rm", "--no-prune", "img-old"],
      ["volume", "rm", "vol-old-proj_node_modules"],
    ]);
    expect(state.images.map((image) => image.Id)).toEqual(["img-legacy"]);
    expect(state.volumes.map((volume) => volume.Name)).toEqual(["vol-legacy-proj_node_modules"]);
  });

  it("re-checks usage immediately before removal and skips newly used resources", async () => {
    state.images = [makeImage("img-old")];
    state.volumes = [makeVolume("vol-old-proj")];
    state.onCall = (args) => {
      if (args[0] === "ps" && state.psCalls === 2) {
        state.containers.push({
          Id: "container-new",
          Image: "img-old",
          Mounts: [{ Type: "volume", Name: "vol-old-proj_node_modules" }],
        });
      }
    };

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.errors).toEqual([]);
    expect(result.items).toEqual([]);
    expect(result.warnings).toHaveLength(2);
    expect(rmCalls(state)).toEqual([]);
    expect(state.images).toHaveLength(1);
    expect(state.volumes).toHaveLength(1);
  });

  it("re-checks labels before removal and skips resources that lost their label", async () => {
    state.images = [makeImage("img-old")];
    let inspectCalls = 0;
    state.onCall = (args) => {
      if (args[0] === "image" && args[1] === "inspect") {
        inspectCalls += 1;
        if (inspectCalls === 2) {
          state.images[0].Config.Labels = {};
        }
      }
    };

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.errors).toEqual([]);
    expect(result.items).toEqual([]);
    expect(result.warnings.join("\n")).toMatch(/no longer eligible/);
    expect(rmCalls(state)).toEqual([]);
  });

  it("requires rechecked resource identity and timestamp to match before removal", async () => {
    state.volumes = [makeVolume("vol-old-proj")];
    let inspectCalls = 0;
    state.onCall = (args) => {
      if (args[0] === "volume" && args[1] === "inspect") {
        inspectCalls += 1;
        if (inspectCalls === 2) {
          state.volumes[0].CreatedAt = "2022-01-01T00:00:00.000Z";
        }
      }
    };

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.errors).toEqual([]);
    expect(result.items).toEqual([]);
    expect(result.warnings.join("\n")).toMatch(/identity changed/);
    expect(rmCalls(state)).toEqual([]);
    expect(state.volumes).toHaveLength(1);
  });

  it("reports removal failures and keeps processing other candidates", async () => {
    state.images = [makeImage("img-old")];
    state.volumes = [makeVolume("vol-old-proj")];
    state.failRemoval.add("image:img-old");

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.items.map((item) => [item.kind, item.id, item.removed])).toEqual([
      ["image", "img-old", false],
      ["volume", "vol-old-proj_node_modules", true],
    ]);
    expect(result.errors).toHaveLength(1);
    expect(result.errors[0]).toMatch(/Failed to remove Docker image img-old/);
    expect(state.images).toHaveLength(1);
    expect(state.volumes).toHaveLength(0);
  });

  it("fails closed when container usage cannot be inspected", async () => {
    state.images = [makeImage("img-old")];
    state.volumes = [makeVolume("vol-old-proj")];
    state.containers = [{ Id: "container-1", Image: "unrelated" }];
    state.failures.set("container inspect", "daemon unavailable");

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.items).toEqual([]);
    expect(result.errors.join("\n")).toMatch(/Failed to inspect Docker containers/);
    expect(rmCalls(state)).toEqual([]);
    expect(state.images).toHaveLength(1);
    expect(state.volumes).toHaveLength(1);
  });

  it("pins the resolved local endpoint via DOCKER_HOST and unsets DOCKER_CONTEXT", async () => {
    process.env.DOCKER_CONTEXT = "local-context";
    state.contextName = "local-context";
    state.contextEndpoint = "unix:///tmp/biodome-pinned.sock";
    state.images = [makeImage("img-old")];
    state.volumes = [makeVolume("vol-old-proj")];

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: false });

    expect(result.items).toHaveLength(2);
    const resourceInvocations = state.invocations.filter((call) => call.args[0] !== "context");
    expect(resourceInvocations.length).toBeGreaterThan(0);
    for (const invocation of resourceInvocations) {
      expect(invocation.env?.DOCKER_HOST).toBe("unix:///tmp/biodome-pinned.sock");
      expect(invocation.env && Object.hasOwn(invocation.env, "DOCKER_CONTEXT")).toBe(false);
    }
  });

  it("skips non-local DOCKER_HOST without invoking the Docker CLI and redacts credentials", async () => {
    process.env.DOCKER_HOST = "tcp://alice:secret@10.0.0.9:2375";

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: false });

    expect(result.items).toEqual([]);
    const warning = result.warnings.join("\n");
    expect(warning).toMatch(/not a local Docker endpoint/);
    expect(warning).toContain("tcp://10.0.0.9:2375");
    expect(warning).not.toContain("alice");
    expect(warning).not.toContain("secret");
    expect(execFileMock).not.toHaveBeenCalled();
  });

  it("skips Docker contexts whose endpoint is not local and redacts credentials", async () => {
    state.contextName = "remote";
    state.contextEndpoint = "tcp://user:pass@10.0.0.5:2375";
    state.images = [makeImage("img-old")];

    const result = await collectDocker({ cutoffMs: CUTOFF_MS, apply: true });

    expect(result.items).toEqual([]);
    const warning = result.warnings.join("\n");
    expect(warning).toMatch(/non-local endpoint/);
    expect(warning).toContain("tcp://10.0.0.5:2375");
    expect(warning).not.toContain("user");
    expect(warning).not.toContain("pass");
    expect(state.calls.every((args) => args[0] === "context")).toBe(true);
    expect(rmCalls(state)).toEqual([]);
  });

  it("respects an aborted signal before discovery and before removal", async () => {
    execFileMock.mockClear();
    await expect(
      collectDocker({ cutoffMs: CUTOFF_MS, apply: true, signal: AbortSignal.abort() }),
    ).rejects.toThrow();
    expect(execFileMock).not.toHaveBeenCalled();

    state = installDockerMock();
    state.images = [makeImage("img-old")];
    const controller = new AbortController();
    let inspectCalls = 0;
    state.onCall = (args) => {
      if (args[0] === "image" && args[1] === "inspect") {
        inspectCalls += 1;
        if (inspectCalls === 2) controller.abort();
      }
    };

    await expect(
      collectDocker({ cutoffMs: CUTOFF_MS, apply: true, signal: controller.signal }),
    ).rejects.toThrow();
    expect(rmCalls(state)).toEqual([]);
    expect(state.images).toHaveLength(1);
  });
});
