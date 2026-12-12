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

const helperSource = [
  "const $ = () => null;",
  "var bulkSelectedItems = new Map();",
  "var bulkOrderedEntries = [];",
  "var lastBulkIndex = null;",
  extractFn("normalizeCatalogUrl"),
  extractFn("classifyTrackTitleJS"),
  extractFn("bulkItemKey"),
  extractFn("isWatchableBulkItem"),
  extractFn("syncBulkCardVisuals"),
  extractFn("updateBulkActionBar"),
  extractFn("toggleBulkSelection"),
].join("\n");

const ctx = {};
vm.createContext(ctx);
vm.runInContext(helperSource, ctx);

// 1. Version classification accuracy
assert.equal(ctx.classifyTrackTitleJS("Song (Instrumental)").is_instrumental, true);
assert.equal(ctx.classifyTrackTitleJS("Song - Inst.").is_instrumental, true);
assert.equal(ctx.classifyTrackTitleJS("Song [Off Vocal]").is_instrumental, true);
assert.equal(ctx.classifyTrackTitleJS("The Instrument").is_instrumental, false);

assert.equal(ctx.classifyTrackTitleJS("Opening (TV Size)").is_tv_version, true);
assert.equal(ctx.classifyTrackTitleJS("Ending [TVサイズ]").is_tv_version, true);
assert.equal(ctx.classifyTrackTitleJS("MTV Unplugged").is_tv_version, false);
assert.equal(ctx.classifyTrackTitleJS("TV Party").is_tv_version, false);

// 2. Watchable check & bulk key
const song = { id: "1", type: "songs", appleMusicUrl: "https://music.apple.com/us/song/a/1" };
const album = { id: "2", type: "albums", appleMusicUrl: "https://music.apple.com/us/album/b/2" };
const playlist = { id: "pl.3", type: "playlists", appleMusicUrl: "https://music.apple.com/us/playlist/c/pl.3" };
assert.equal(ctx.isWatchableBulkItem(song), false);
assert.equal(ctx.isWatchableBulkItem(album), true);
assert.equal(ctx.isWatchableBulkItem(playlist), true);

// 3. Shift-click range selection
vm.runInContext(
  `bulkOrderedEntries = [
    { item: { id: "1", type: "songs", appleMusicUrl: "https://music.apple.com/us/song/1" } },
    { item: { id: "2", type: "albums", appleMusicUrl: "https://music.apple.com/us/album/2" } },
    { item: { id: "3", type: "playlists", appleMusicUrl: "https://music.apple.com/us/playlist/pl.3" } },
    { item: { id: "4", type: "songs", appleMusicUrl: "https://music.apple.com/us/song/4" } },
  ];`,
  ctx
);
ctx.toggleBulkSelection(0, true, false);
assert.equal(ctx.bulkSelectedItems.size, 1);
ctx.toggleBulkSelection(2, true, true);
assert.equal(ctx.bulkSelectedItems.size, 3);
assert.ok(ctx.bulkSelectedItems.has("https://music.apple.com/us/album/2"));
assert.ok(ctx.bulkSelectedItems.has("https://music.apple.com/us/playlist/pl.3"));
assert.equal(ctx.bulkSelectedItems.has("https://music.apple.com/us/song/4"), false);

console.log("test_bulk_and_filters_frontend.mjs: ALL PASSED");
