import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const htmlPath = path.resolve("web/static/index.html");
const html = fs.readFileSync(htmlPath, "utf8");
const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(match, "Expected inline <script> in web/static/index.html");
const script = match[1];

function extractFn(name) {
  const start = script.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `Missing function ${name}`);
  let depth = 0;
  let inBrace = false;
  for (let i = start; i < script.length; i++) {
    if (script[i] === "{") {
      depth++;
      inBrace = true;
    } else if (script[i] === "}") {
      depth--;
      if (inBrace && depth === 0) {
        return script.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Unclosed function ${name}`);
}

const ctx = {};
vm.createContext(ctx);
vm.runInContext(extractFn("formatQualityBadge"), ctx);

assert.deepEqual(
  JSON.parse(JSON.stringify(ctx.formatQualityBadge({
    state: "complete",
    requested_quality: "ALAC",
    actual_quality: "AAC",
    downgraded_from: "ALAC",
    request: { quality: "ALAC" },
  }))),
  { text: "AAC (from ALAC)", cls: "pill warn", downgraded: true },
);

assert.deepEqual(
  JSON.parse(JSON.stringify(ctx.formatQualityBadge({
    state: "complete",
    requested_quality: "ALAC",
    actual_quality: "AAC",
    request: { quality: "ALAC" },
  }))),
  { text: "AAC (from ALAC)", cls: "pill warn", downgraded: true },
);

assert.deepEqual(
  JSON.parse(JSON.stringify(ctx.formatQualityBadge({
    state: "complete",
    requested_quality: "ALAC",
    actual_quality: "ALAC",
    request: { quality: "ALAC" },
  }))),
  { text: "ALAC", cls: "pill", downgraded: false },
);

assert.deepEqual(
  JSON.parse(JSON.stringify(ctx.formatQualityBadge({
    state: "pending",
    request: { quality: "ATMOS" },
  }))),
  { text: "ATMOS", cls: "pill", downgraded: false },
);

assert.equal(ctx.formatQualityBadge({ state: "pending", request: {} }), null);

console.log("test_quality_downgrade_frontend.mjs: ALL PASSED");
