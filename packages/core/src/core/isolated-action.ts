import { createHash } from "node:crypto";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { Effect } from "effect";
import { RuntimeError } from "./errors.js";
import { assertProfileManifest } from "./profiles.js";
import { readBuildManifest } from "../runtime/build-manifest.js";
import { runtimeLayout } from "../runtime/layout.js";
import { readState, writeState } from "../runtime/state.js";
import type { RuntimeOperationInput, StartableDriver } from "../runtime/driver.js";
import { toRuntimeError } from "../runtime/proc.js";

export interface TaskExecutionOptions {
  /** Fresh microVM from a prebuilt image, with mandatory cleanup. */
  readonly isolated?: boolean;
}

/** Hash caller-supplied IDs so paths/socket names remain bounded and path-safe. */
export function isolatedActionIdentity(rootDir: string, target: string, runId: string) {
  const token = createHash("sha256")
    .update(rootDir)
    .update("\0")
    .update(target)
    .update("\0")
    .update(runId)
    .digest("hex")
    .slice(0, 32);
  return {
    deploymentId: `action-${token}`,
    outputDir: join(runtimeLayout(rootDir, target).host.root, "runs", token),
  };
}

/** No build/render calls or reads/writes of the target's live deployment state. */
export function startIsolatedAction(
  context: RuntimeOperationInput,
  driver: StartableDriver & { readonly id: string },
  onOwned: () => void,
) {
  return Effect.gen(function* () {
    const manifest = yield* Effect.try({
      try: () =>
        readBuildManifest(
          context.rootDir,
          context.target.name,
          context.plan.deployment!.deploymentId,
          driver.id,
        ),
      catch: toRuntimeError,
    });
    yield* assertProfileManifest(context.plan, manifest);
    // Record ownership before start, so cleanup also covers partially started VMs.
    // Refuse a reused run directory rather than adopting someone else's resources.
    yield* Effect.try({
      try: () => {
        mkdirSync(join(context.outputDir, ".."), { recursive: true, mode: 0o700 });
        mkdirSync(context.outputDir, { mode: 0o700 });
        writeState(
          context.rootDir,
          context.target.name,
          {
            driver: driver.id,
            deploymentId: context.deploymentId,
            resourceIds: { sandbox: context.deploymentId },
            createdAt: new Date().toISOString(),
            status: "provisioning",
          },
          context.outputDir,
        );
        onOwned();
      },
      catch: (error) =>
        new RuntimeError({
          message: `Cannot prepare isolated run: ${toRuntimeError(error).message}`,
        }),
    });
    const state = yield* driver.start({ ...context, buildManifest: manifest });
    yield* Effect.try({
      try: () =>
        writeState(
          context.rootDir,
          context.target.name,
          {
            ...state,
            profileFingerprint: context.plan.profile?.fingerprint,
          },
          context.outputDir,
        ),
      catch: toRuntimeError,
    });
    return {
      state: readState(
        context.rootDir,
        context.target.name,
        context.deploymentId,
        driver.id,
        context.outputDir,
      ),
      buildManifest: manifest,
    };
  });
}
