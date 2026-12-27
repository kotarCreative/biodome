/**
 * Advanced operation surface used by the Biodome CLI.
 *
 * This facade exposes the lower-level runtime, event, orchestration, and
 * configuration helpers that are intentionally kept out of the main library
 * entry point. All exports are explicit so the surface stays curated.
 */

export { PlanError, RuntimeError, isSandboxError, sandboxErrorMessage } from "./core/errors.js";
export type { SandboxError } from "./core/errors.js";
export { collectGarbage } from "./gc/index.js";
export type { CollectionOptions } from "./gc/index.js";
export type { GcItem, GcResult } from "./gc/types.js";

export {
  DEFAULT_EVENT_QUERY_LIMIT,
  EventStore,
  FileEventStoreLive,
  MAX_EVENT_QUERY_LIMIT,
  NoOpEventStoreLive,
  eventLogPath,
  formatEvent,
  readEventFile,
} from "./core/events.js";
export type { EventQuery, SandboxEvent } from "./core/events.js";

export { ProfileSelection, profileTargetName, validateProfileName } from "./core/profiles.js";

export { readDotenv, mergeDotenv, writeDotenv } from "./core/dotenv.js";
export { ensureGitignoreEntries } from "./core/gitignore.js";
export {
  collectEnvReferencesFromOptions,
  collectTargetEnvReferences,
} from "./core/env-collector.js";
export type { EnvVariableReference, TargetEnvProfile } from "./core/env-collector.js";
export { formatAgentsMd, formatInfo } from "./core/info.js";
export { TaskContextImpl } from "./core/task-context.js";
export { CommandOutput } from "./core/command-output.js";
export { provideTelemetry } from "./core/telemetry.js";
export { NodeRuntime } from "./core/runtime-node.js";
export { VERSION } from "./core/version.js";
export type { SandboxRuntime } from "./core/runtime.js";

export { supportsAvailability, supportsTargetValidation } from "./runtime/driver.js";
export type { RuntimeDriver } from "./runtime/driver.js";
export { runtimeLayout } from "./runtime/layout.js";
export type { RuntimeLayout } from "./runtime/layout.js";
export { getDriver } from "./runtime/registry.js";
export {
  buildWorkflow,
  createTargetOperation,
  downWorkflow,
  execWorkflow,
  liveTargetOperationDependencies,
  logsWorkflow,
  operationInput,
  psWorkflow,
  restartWorkflow,
  shellWorkflow,
  statusWorkflow,
  upWorkflow,
} from "./environment.js";
export type { TargetOperation, TargetOperationDependencies } from "./environment.js";

export { compileExecutionPlan, providerProfile } from "./orchestration/compiler.js";
export {
  preflightTargetCompatibility,
  validateCompatibility,
} from "./orchestration/compatibility.js";
export { formatCompatibilityReport } from "./orchestration/format.js";
export { orchestrateTask } from "./orchestration/orchestrator.js";
export { readRunRecordEffect } from "./orchestration/run-store.js";

export { addAppPackageEffect, removeAppPackageEffect } from "./apps/package-manager.js";
export { appInspection, formatAppInspection, formatAppList } from "./apps/format.js";
