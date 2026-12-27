#!/usr/bin/env node
import { createProgram } from "./program.js";
import { initializeCliEnvironment, isReadOnlyInvocation } from "./load-env.js";

initializeCliEnvironment(process.cwd(), {
  updateGitignore: !isReadOnlyInvocation(process.argv.slice(2)),
});
createProgram().parse();
