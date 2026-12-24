import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

const source = (path: string) => fileURLToPath(new URL(path, import.meta.url));

export default defineConfig({
  resolve: {
    alias: [
      {
        find: "@kotarcreative/biodome-core/recipes/computer-use",
        replacement: source("../core/src/recipes/computer-use.ts"),
      },
      { find: "@kotarcreative/biodome-core/app", replacement: source("../core/src/apps/index.ts") },
      {
        find: "@kotarcreative/biodome-core/operations",
        replacement: source("../core/src/operations.ts"),
      },
      { find: "@kotarcreative/biodome-core", replacement: source("../core/src/index.ts") },
    ],
  },
  test: {
    globals: true,
    environment: "node",
    include: ["src/**/*.{test,spec}.ts"],
    passWithNoTests: true,
  },
});
