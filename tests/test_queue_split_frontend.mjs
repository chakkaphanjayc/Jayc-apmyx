import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const htmlPath = path.resolve("web/static/index.html");
const html = fs.readFileSync(htmlPath, "utf8");
const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(match, "Expected inline <script> in web/static/index.html");
const script = match[1];

// Extract pure helper functions from the inline script without requiring a browser DOM.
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

const helperSource = [
  extractFn("isRetryWaiting"),
  extractFn("isDownloadingJob"),
  extractFn("isQueuedJob"),
  extractFn("partitionQueueJobs"),
  extractFn("formatBytes"),
  extractFn("formatSpeed"),
  extractFn("formatDownloadingDetail"),
].join("\n");

const ctx = {};
vm.createContext(ctx);
vm.runInContext(helperSource, ctx);

const jobs = [
  { id: 1, state: "running", attempts: 1, progress: { phase: "downloading", name: "Track A", track_num: 1, total_tracks: 10, percent: 42, downloaded_bytes: 5 * 1024 * 1024, total_bytes: 12 * 1024 * 1024, speed_bps: 2.5 * 1024 * 1024, connections: 4 } },
  { id: 2, state: "pending", attempts: 0 },
  { id: 3, state: "pending", attempts: 1 }, // retry_waiting legacy representation
  { id: 4, state: "retry_waiting", attempts: 2 },
  { id: 5, state: "complete", attempts: 1 },
  { id: 6, state: "failed", attempts: 3 },
  { id: 7, state: "skipped", attempts: 1 },
  { id: 8, state: "cancelled", attempts: 0 },
];

const parts = ctx.partitionQueueJobs(jobs);
assert.deepEqual([...parts.downloading].map((j) => j.id), [1]);
assert.deepEqual([...parts.queued].map((j) => j.id), [2]);
assert.deepEqual([...parts.waiting].map((j) => j.id), [3, 4]);
assert.deepEqual([...parts.complete].map((j) => j.id), [5]);
assert.deepEqual([...parts.errors].map((j) => j.id), [6, 7, 8]);

const detail = ctx.formatDownloadingDetail(jobs[0]);
assert.match(detail, /Downloading/);
assert.match(detail, /Track A/);
assert.match(detail, /1\/10/);
assert.match(detail, /42%/);
assert.match(detail, /5\.0 MB \/ 12\.0 MB/);
assert.match(detail, /2\.5 MB\/s/);
assert.match(detail, /4x/);

// Verify Live Queue performance & status guards in web/static/index.html
assert.match(script, /jobsRefreshInFlight/);
assert.match(script, /compact:"1"/);
assert.match(script, /loading="lazy"/);
assert.match(script, /document\.visibilityState!=="hidden"/);
assert.match(script, /lastWrapperAuthPollAt/);
assert.match(html, /id="queue-status-banner"/);

console.log("test_queue_split_frontend.mjs: ALL PASSED");
