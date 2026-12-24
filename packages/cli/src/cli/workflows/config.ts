import { Effect } from "effect";
import { buildPlanEffect, validateFeaturesEffect, validatePlan } from "@kotarcreative/biodome-core";
import {
  EventStore,
  RuntimeError,
  preflightTargetCompatibility,
  providerProfile,
  supportsTargetValidation,
} from "@kotarcreative/biodome-core/operations";
import { createTargetOperation } from "../target-operation.js";
import type { TargetOperationDependencies } from "../target-operation.js";
import { operationInput } from "../target-operation.js";

export function configValidateWorkflow(rootDir: string) {
  return Effect.gen(function* () {
    yield* validateFeaturesEffect(rootDir);
    const plan = yield* buildPlanEffect(rootDir, { dryRun: true });
    yield* validatePlan(plan);
    const store = yield* EventStore;
    yield* store.emit("config.validated", { project: plan.project, valid: true });
    return { message: "Configuration is valid" };
  });
}

export function targetValidateWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    const { plan, driver } = operation;
    yield* validatePlan(plan);
    if (supportsTargetValidation(driver)) {
      yield* driver.validateTarget(operationInput(operation));
    }
    const compatibility = preflightTargetCompatibility(plan, providerProfile(driver));
    if (!compatibility.compatible) {
      const details = compatibility.missing
        .map((issue) => `${issue.subject}${issue.reason ? ` (${issue.reason})` : ""}`)
        .join(", ");
      return yield* new RuntimeError({
        message: `Target "${targetName}" is incompatible with provider "${driver.id}": ${details}`,
      });
    }
    const deployment = plan.deployment!;
    return {
      driver: deployment.target.driver,
      deploymentId: deployment.deploymentId,
      compatibility,
    };
  });
}
