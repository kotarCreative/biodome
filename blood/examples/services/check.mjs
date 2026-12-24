import { strict as assert } from "node:assert";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

const response = await fetch("http://127.0.0.1:8181/");
assert.equal(response.status, 200);
const result = await response.json();
assert.deepEqual(result, { user: "app", database: "example", answer: "42" });

const path = process.env.BIODOME_ACTION_RESULT;
assert.equal(path, "/workspace/qa/result.json");
mkdirSync(dirname(path), { recursive: true });
writeFileSync(path, JSON.stringify({ runId: process.env.BIODOME_RUN_ID, result }));
console.log(result);
