import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

const source = (path: string) => fileURLToPath(new URL(path, import.meta.url));

export default defineConfig({
  resolve: {
    alias: [
      {
        find: "@kotarcreative/biodome-core/recipes/computer-use",
        replacement: source("./src/recipes/computer-use.ts"),
      },
      { find: "@kotarcreative/biodome-core/app", replacement: source("./src/apps/index.ts") },
      { find: "@kotarcreative/biodome-core/operations", replacement: source("./src/operations.ts") },
      { find: "@kotarcreative/biodome-core", replacement: source("./src/index.ts") },
    ],
  },
  test: {
    globals: true,
    environment: "node",
    // CLI fixtures and npm pack rebuild the same dist/ tree. Running files in
    // parallel lets one fixture import another fixture's half-written build.
    fileParallelism: false,
    include: [
      "src/tests/integration/**/*.{test,spec}.ts",
      "src/tests/package/**/*.{test,spec}.ts",
    ],
  },
});
