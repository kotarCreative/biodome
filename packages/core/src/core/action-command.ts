import type { Task } from "./plan.js";
import { taskArtifactPaths } from "./plan.js";
import { posix } from "node:path";

/** Keep caller-supplied metadata as argv data, not interpolated shell source. */
export function actionCommand(task: Task, runId?: string): string[] {
  return [
    "env",
    `BIODOME_ACTION_NAME=${task.name}`,
    `BIODOME_ACTION_INTENT=${task.intent}`,
    `BIODOME_ACTION_INPUT=${JSON.stringify(task.input)}`,
    `BIODOME_ACTION_OUTPUTS=${JSON.stringify(taskArtifactPaths(task))}`,
    ...(runId === undefined ? [] : [`BIODOME_RUN_ID=${runId}`, "BIODOME_WORKSPACE=/workspace"]),
    ...(task.result ? [`BIODOME_ACTION_RESULT=${posix.join("/workspace", task.result)}`] : []),
    ...task.command,
  ];
}
