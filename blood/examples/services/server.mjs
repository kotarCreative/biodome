import { execFileSync } from "node:child_process";
import { createServer } from "node:http";
import { strict as assert } from "node:assert";

// Startup deliberately has no retries: both services must already be ready.
const query = (text) =>
  execFileSync("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", "-c", text], {
    encoding: "utf8",
    timeout: 5000,
  }).trim();
const redis = (...args) =>
  execFileSync("redis-cli", ["-u", process.env.REDIS_URL, "--raw", ...args], {
    encoding: "utf8",
    timeout: 5000,
  }).trim();

query("CREATE TABLE IF NOT EXISTS example (id integer PRIMARY KEY)");
query("INSERT INTO example VALUES (42) ON CONFLICT DO NOTHING");
assert.equal(redis("SET", "answer", query("SELECT id FROM example WHERE id = 42")), "OK");

createServer((_, res) => {
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify({
    user: query("SELECT current_user"),
    database: query("SELECT current_database()"),
    answer: redis("GET", "answer"),
  }));
}).listen(8181, "0.0.0.0");
