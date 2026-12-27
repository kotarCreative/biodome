import { join } from "node:path";
import { ensureGitignoreEntries, readDotenv } from "@kotarcreative/biodome-core/operations";

/**
 * Load `.biodome/.env` into `process.env` so biodome commands can resolve
 * target option references without requiring the user to source the file first.
 * Existing environment values take precedence.
 */
export function loadBiodomeEnv(rootDir: string = process.cwd()): void {
  const path = join(rootDir, ".biodome", ".env");
  const file = readDotenv(path);
  for (const entry of file.entries) {
    if (process.env[entry.key] === undefined) {
      process.env[entry.key] = entry.value;
    }
  }
}

export interface CliEnvironmentOptions {
  /** Keep read-only commands from creating or extending `.gitignore`. */
  readonly updateGitignore?: boolean;
}

export function initializeCliEnvironment(
  rootDir: string = process.cwd(),
  options: CliEnvironmentOptions = {},
): void {
  if (options.updateGitignore !== false) ensureGitignoreEntries(rootDir, [".env"]);
  loadBiodomeEnv(rootDir);
}

export function invocationCommand(argv: readonly string[]): string | undefined {
  for (let index = 0; index < argv.length; index++) {
    const argument = argv[index];
    if (argument === "--profile") {
      index += 1;
      continue;
    }
    if (argument === "--no-events" || argument.startsWith("-")) continue;
    return argument;
  }
  return undefined;
}

/** Commands that must not create project files before parsing arguments. */
export function isReadOnlyInvocation(argv: readonly string[]): boolean {
  const command = invocationCommand(argv);
  return command === "doctor" || command === "gc";
}
