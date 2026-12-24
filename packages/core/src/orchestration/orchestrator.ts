import { Effect } from "effect";
import type { Plan } from "../core/plan.js";
import { RuntimeError } from "../core/errors.js";
import type { Artifact, RuntimeDriver } from "../runtime/driver.js";
import { executeTask, type TaskResult, type TaskSnapshot } from "../core/task-runner.js";
import type { ActionExecutionMetadata } from "../core/action-result.js";
import { compileExecutionPlan, executionPlanDigest, providerProfile } from "./compiler.js";
import { validateCompatibility, type CompatibilityReport } from "./compatibility.js";
import { createRunRecord, transitionRun, type RunRecord } from "./run-record.js";
import { writeRunRecordEffect } from "./run-store.js";
import { EventStore } from "../core/events.js";
import { sourceRevision } from "./source.js";
import { emitProfileResolved } from "../core/profiles.js";
import type { TaskExecutionOptions } from "../core/isolated-action.js";

export interface OrchestrationResult extends TaskResult {
  run: RunRecord;
  compatibility: CompatibilityReport;
  executionPlanPath?: string;
  eventLogPath?: string;
}

function incompatibilityMessage(report: CompatibilityReport): string {
  return report.missing
    .map((issue) => `${issue.subject}${issue.reason ? ` (${issue.reason})` : ""}`)
    .join(", ");
}

/** Provider-neutral preflight and durable run tracking around the legacy executor. */
export function orchestrateTask(
  rootDir: string,
  plan: Plan,
  driver: RuntimeDriver,
  options: TaskExecutionOptions = {},
): Effect.Effect<OrchestrationResult, RuntimeError, EventStore> {
  return Effect.gen(function* () {
    const portablePlan = compileExecutionPlan(plan);
    const compatibility = validateCompatibility(portablePlan, providerProfile(driver));
    if (!compatibility.compatible) {
      return yield* new RuntimeError({
        message: `Target "${portablePlan.target.name}" is incompatible with task "${portablePlan.task.name}": ${incompatibilityMessage(compatibility)}`,
      });
    }

    const eventStore = yield* EventStore;
    yield* emitProfileResolved(plan);
    const source = sourceRevision(rootDir);
    yield* eventStore.emit("source.resolved", source ?? {});

    let run = createRunRecord({
      runId: eventStore.runId,
      task: portablePlan.task.name,
      target: portablePlan.target.name,
      provider: driver.id,
      planDigest: executionPlanDigest(portablePlan),
      source,
      profile: plan.profile
        ? { name: plan.profile.name, fingerprint: plan.profile.fingerprint }
        : undefined,
    });
    yield* writeRunRecordEffect(rootDir, run);

    run = transitionRun(run, "preparing");
    yield* writeRunRecordEffect(rootDir, run);
    run = {
      ...run,
      attempts: [{ number: 1, startedAt: run.startedAt ?? new Date().toISOString() }],
    };
    yield* writeRunRecordEffect(rootDir, run);

    const completeRun = (
      outcome: NonNullable<RunRecord["outcome"]>,
      details: ActionExecutionMetadata & {
        exitCode?: number;
        cleanupFailed?: boolean;
        artifacts?: readonly Artifact[];
      },
      error?: string,
    ) =>
      Effect.gen(function* () {
        run = transitionRun(run, outcome);
        run = {
          ...run,
          outcome,
          ...(outcome === "interrupted" ? { phase: "interrupted" } : {}),
          result: details.result,
          resultError: details.resultError,
          timings: details.timings,
          cleanupStatus: details.cleanupFailed
            ? "failed"
            : options.isolated ||
                portablePlan.task.cleanup === "always" ||
                (outcome === "succeeded" && portablePlan.task.cleanup === "on-success")
              ? "completed"
              : "not-requested",
          artifacts: (details.artifacts ?? []).map((artifact) => ({
            ...portablePlan.task.artifacts.find(
              (requirement) => requirement.path === artifact.path,
            ),
            path: artifact.path,
            required: true,
            sizeBytes: artifact.sizeBytes,
            uri: artifact.localPath,
          })),
          attempts: run.attempts.map((attempt) => ({
            ...attempt,
            completedAt: new Date().toISOString(),
            exitCode: details.exitCode,
            ...(error ? { error } : {}),
          })),
        };
        yield* writeRunRecordEffect(rootDir, run);
        run = transitionRun(run, "complete");
        yield* writeRunRecordEffect(rootDir, run);
        yield* eventStore.emit("action.result", {
          action: portablePlan.task.name,
          exitCode: details.exitCode,
          artifacts: [...(details.artifacts ?? [])],
          error,
          interrupted: outcome === "interrupted" || undefined,
          cleanupFailed: details.cleanupFailed,
          result: details.result,
          resultError: details.resultError,
          timings: details.timings,
        });
      });

    const observePhase = (phase: string, snapshot?: TaskSnapshot) =>
      Effect.gen(function* () {
        if (phase === "interrupted" && snapshot) {
          yield* completeRun("interrupted", snapshot, "Action interrupted");
          return;
        }
        if (phase === "ready" || phase === "executing" || phase === "collecting") {
          if (run.status !== phase) run = transitionRun(run, phase);
        }
        run = { ...run, phase };
        yield* writeRunRecordEffect(rootDir, run);
      });

    const result = yield* executeTask(
      rootDir,
      plan,
      driver,
      portablePlan,
      observePhase,
      options,
    ).pipe(
      Effect.catch((error) =>
        Effect.gen(function* () {
          const outcome =
            error.timedOut || error.message.includes("timed out") ? "timed-out" : "failed";
          yield* completeRun(outcome, error, error.message);
          return yield* Effect.fail(error);
        }),
      ),
    );

    yield* completeRun("succeeded", result);
    return { ...result, run, compatibility, eventLogPath: eventStore.path };
  });
}
