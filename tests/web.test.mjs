import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const app = readFileSync(new URL("../web/app.js", import.meta.url), "utf8");
const packageJson = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));

test("browser flow does not depend on unfinished account or usage APIs", () => {
  assert.doesNotMatch(app, /\/api\/(?:auth|usage|billing)\//);
  assert.doesNotMatch(app, /usageId/);
});

test("browser audio limit matches the 12 MiB relay limit", () => {
  assert.match(app, /audio:\s*12\s*\*\s*1024\s*\*\s*1024/);
  assert.doesNotMatch(app, /25 MB/);
});

test("SSE consumer accepts metadata and handles error and text events", () => {
  assert.match(app, /if \(event\.error\) throw new Error/);
  assert.match(app, /typeof event\.text === "string"/);
});

test("package exposes only files and workflows present in this repository", () => {
  assert.equal(packageJson.version, "2.5.0");
  assert.equal(packageJson.main, undefined);
  assert.equal(packageJson.build, undefined);
  assert.equal(packageJson.scripts.test, "node tests/run.mjs");
  assert.equal(packageJson.scripts.check, "node --check web/app.js");
});
