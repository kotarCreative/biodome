#!/usr/bin/env node
import { createProgram } from "./program.js";
import { initializeCliEnvironment, invocationCommand, isReadOnlyInvocation } from "./load-env.js";

// Cross-project cleanup must never take Docker or filesystem settings from a checkout.
const args = process.argv.slice(2);
if (invocationCommand(args) !== "gc") {
  initializeCliEnvironment(process.cwd(), { updateGitignore: !isReadOnlyInvocation(args) });
}
createProgram().parse();
