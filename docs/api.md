# API reference

Use `@kotarcreative/biodome-core` for Node.js integrations. The CLI package
`@kotarcreative/biodome` also re-exports Core's main entry point, `./app` and
`./recipes/computer-use` for existing consumers.

## Running an environment

For a project with a `.biodome/targets/local.mjs` target that supports in-place
execution and includes Node.js, use `withEnvironment` to build, start and
clean up the target:

```typescript
import { withEnvironment } from "@kotarcreative/biodome-core";

const result = await withEnvironment({ project: process.cwd(), target: "local" }, (env) =>
  env.exec(["node", "--version"], { timeoutMs: 30_000 }),
);
console.log(result.stdout);
```

Pass `profile` alongside `target` to select a [named setup](profiles.md).
`exec` rejects on timeout or nonzero exit. Cleanup runs even if the callback
throws. If both fail, the returned promise rejects with an `AggregateError`.
For a longer session, call `await createEnvironment(options)` and put
`await env.destroy()` in a `finally` block.

Use a stopped target. Creation refuses an existing deployment state. Each
handle uses the configured target and profile namespace, including the
project's working files and provider resources. Avoid concurrent callers on
the same target. This interface does not create a separate worktree or
allocate independent ports for each call.

## Preparing a microVM for repeated trials

Use `prepareEnvironment` when multiple tasks need the same starting files
and independent guest state. It builds an offline `microvm` target, uploads
the workspace once and captures a Firecracker snapshot. Each fork starts
the entrypoint and runs readiness checks. Changes to the host checkout after
preparation require a new template.

```typescript
import { prepareEnvironment } from "@kotarcreative/biodome-core";

const template = await prepareEnvironment({ project: process.cwd(), target: "local" });
try {
  for (const suite of ["unit", "integration"]) {
    const result = await template.withEnvironment((guest) =>
      guest.exec(["npm", "run", `test:${suite}`]),
    );
    console.log(result.stdout);
  }
} finally {
  await template.destroy();
}
```

Use `await template.fork()` for manual control and `await guest.destroy()`
to release a fork. For parallel trials, wait for all forks to settle before
destroying the template. Template teardown stops remaining forks and removes
the snapshot. A failed teardown can be retried.

- Use a trusted, offline target without volumes or network rules. Install
  dependencies in the image before running offline tasks.
- The runtime is native Blood (`blood/bin/microvm` in a source checkout;
  installed npm packages require an absolute `BIODOME_MICROVM_BIN`). Prepare it
  with `make -C blood toolchain docker-image`, then `npm run microvm:build` and
  `npm run microvm:rootfs`; only locally available Docker images work because
  import never pulls. See [native setup](../packages/core/runtime/microvm/README.md).
- Set `MICROVM_HOME` to a clean, private, short directory outside the workspace,
  separate from any legacy Go runtime state, and rebuild images/templates after
  runtime or guest-asset changes. Treat snapshots as sensitive: files uploaded
  during preparation can be read by every fork. See
  [workspace exclusions](actions.md) for controlling the upload.
- Serialize builds and preparation for the same target. They share generated
  files and a build manifest. The template lives in the calling process;
  abrupt termination may require manual cleanup.

## Plan building

```typescript
import {
  buildPlan,
  buildTargetPlan,
  buildActionPlan,
  validateConfig,
  validateFeatures,
  validatePlan,
} from "@kotarcreative/biodome-core";
import type { FeatureContext, ActionContext, ActionSpec } from "@kotarcreative/biodome-core";
```

`buildPlan(rootDir)` reads the file-based environment. `buildTargetPlan(rootDir,
target)` selects a provider. `buildActionPlan(rootDir, target, action)` adds a
command from `.biodome/actions/`. Effect variants have the `Effect` suffix.
`buildTaskPlan` and `TaskSpec` remain aliases/internal terminology for existing
programmatic consumers; their shape is now command-based, not harness-based.

## Environment context

Feature and service files export a default function receiving `FeatureContext`.
See [Primitives](primitives.md) for examples.

| Method                                       | Purpose                                                 |
| -------------------------------------------- | ------------------------------------------------------- |
| `addLanguage(name, options?)`                | Language/version and package manager                    |
| `addPackage(manager, name, options?)`        | Project tooling dependency                              |
| `addTool(name, options?)`                    | System or built-in tool                                 |
| `addService(name, options?)`                 | Postgres/Redis backing service                          |
| `addProcess(spec)`                           | Managed application process                             |
| `addHook(spec)`                              | Lifecycle command, optionally with input/output/intent  |
| `addRepo(spec)`                              | Repository URL, branch, path, and credential references |
| `addEnv(key, spec)`                          | Literal configuration or runtime credential reference   |
| `addEndpoint(spec)`                          | Discoverable URL/port and metadata                      |
| `addVolume(spec)`                            | Local/cloud storage, subject to target capabilities     |
| `addProvider(spec)`                          | Optional external service metadata/MCP connection       |
| `fileExists`, `readFile`, `readJSON`, `exec` | Trusted host-side authoring helpers                     |

Provider and volume convenience methods remain available through the typed
`FeatureContext`. Agent installation, generated agent homes, LLM-provider
configuration, and the `add*Harness` APIs have been removed.

## Action context

An action file exports a function that calls `ctx.addAction(spec)` once:

```typescript
interface ActionSpec {
  command: string[];
  intent: string;
  input?: Record<string, unknown>; // JSON values, at most 64 KiB
  outputs?: string[]; // explicit workspace-relative paths
  timeout?: string; // positive integer + s/m/h; default 20m
  cleanup?: "always" | "on-success" | "never"; // default never
  requiredServices?: string[];
  requiredProcesses?: string[];
  validationCommands?: string[][];
}
```

The full type additionally supports capability, network, workspace, and resource
requirements. Unsupported requirements fail preflight rather than imply security
enforcement. See [actions](actions.md) for invocation input, output collection,
branch workflows, and current provider limitations.

## Hooks and processes

Both use `name`, argv `command`, optional `workingDir`, `environment`, and
`identity`. Processes can declare `port`/`ports`, a health check, and `bootstrap`.
Hooks require `startOn` and may declare `intent`, JSON `input`, and `outputs`.
Metadata-bearing hooks receive the same `BIODOME_ACTION_*` variables as actions.

Lifecycle points are `build.pre`, `build.post`, `start.pre`, `start.post`,
`stop.pre`, `stop.post`, `exec.pre`, and `exec.post`. A declared lifecycle point
does not make a hook a separate durable workflow.

## Credentials

```javascript
ctx.addEnv("API_TOKEN", { from: { env: "API_TOKEN" }, required: true });
ctx.addEnv("AWS_SECRET", {
  from: { secretArn: "arn:aws:secretsmanager:us-east-1:123456789012:secret:example" },
  required: true,
});
```

Host references resolve at runtime. AWS secret ARN references use native ECS
injection; local Compose resolves the variable by its declared name instead.
Repository tokens, SSH keys, endpoint/provider credentials, and volume credentials
use `{ env: "VAR" }` references rather than literal secrets. SSH keys additionally
require pinned `knownHosts`. Do not put credentials in action input or intent.
See [AWS ECS](aws-ecs.md) for account/IAM requirements and experimental status.

## Application recipes

```typescript
import { app, service, defineAppRecipe } from "@kotarcreative/biodome/app";
import { computerUse } from "@kotarcreative/biodome/recipes/computer-use";
```

App recipes expand to environment primitives; they do not run agent workflows.
See [apps](apps.md) and [browser tooling](recipes/computer-use.md).
