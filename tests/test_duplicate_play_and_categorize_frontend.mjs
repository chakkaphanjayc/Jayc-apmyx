import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const html = fs.readFileSync(path.resolve("web/static/index.html"), "utf8");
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

function makeFakeElement(tag) {
  const classes = new Set();
  return {
    tagName: tag,
    textContent: "",
    src: "",
    paused: true,
    disabled: false,
    checked: false,
    type: "",
    style: {},
    dataset: {},
    children: [],
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, force) => (force ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    },
    setAttribute: () => {},
    removeAttribute: (k) => {
      if (k === "src") {
        // handled by caller
      }
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = [...nodes];
    },
    play: async function () {
      this.paused = false;
    },
    pause: function () {
      this.paused = true;
    },
    load: function () {},
  };
}

const elements = {
  "library-audio": makeFakeElement("audio"),
  "library-player-bar": makeFakeElement("div"),
  "library-player-error": makeFakeElement("div"),
  "library-now-playing": makeFakeElement("div"),
  "library-now-playing-meta": makeFakeElement("div"),
  "cat-summary": makeFakeElement("div"),
  "cat-preview-list": makeFakeElement("div"),
  "cat-apply-btn": makeFakeElement("button"),
};

const helperSource = [
  "const $ = (id) => globalThis.__elements[id] || null;",
  "const document = { querySelectorAll: () => [] };",
  "function el(tag, text, cls) { const node = globalThis.__makeFakeElement(tag); if (text !== undefined) node.textContent = text; if (cls) node.className = cls; return node; }",
  "function formatBytes(n) { return `${n} B`; }",
  "var currentPlayingPath = null, playingTranscodeFallback = false, playingTrackInfo = null;",
  "var categorizePlan = null, catSelectedPaths = new Set();",
  extractFn("buildLibraryAudioUrl"),
  extractFn("formatAudioMeta"),
  extractFn("syncPlaybackButtons"),
  extractFn("stopLibraryPlayback"),
  extractFn("playLibraryTrack"),
  extractFn("formatCategorizeSummary"),
  extractFn("updateCatApplyState"),
  extractFn("renderCategorizePreview"),
].join("\n");

const ctx = {
  __elements: elements,
  __makeFakeElement: makeFakeElement,
  Set,
  encodeURIComponent,
  Math,
};
vm.createContext(ctx);
vm.runInContext(helperSource, ctx);

// 1. Audio URL encoding & transcode query param
assert.equal(
  ctx.buildLibraryAudioUrl("Artist/Album/01 Track & More.m4a", false),
  "/api/library/audio?path=Artist%2FAlbum%2F01%20Track%20%26%20More.m4a"
);
assert.equal(
  ctx.buildLibraryAudioUrl("Artist/Album/01 Track & More.m4a", true),
  "/api/library/audio?path=Artist%2FAlbum%2F01%20Track%20%26%20More.m4a&transcode=1"
);

// 2. Playback state & stopLibraryPlayback
ctx.playLibraryTrack({
  rel_path: "Artist/Album/song.m4a",
  title: "Song",
  artist: "Artist",
  codec: "ALAC",
  size_bytes: 1024,
});
assert.equal(ctx.currentPlayingPath, "Artist/Album/song.m4a");
assert.equal(elements["library-audio"].src, "/api/library/audio?path=Artist%2FAlbum%2Fsong.m4a");
assert.equal(elements["library-player-bar"].classList.contains("hidden"), false);

ctx.stopLibraryPlayback(true);
assert.equal(ctx.currentPlayingPath, null);
assert.equal(elements["library-player-bar"].classList.contains("hidden"), true);

// 3. Categorize summary & preview rendering
assert.equal(
  ctx.formatCategorizeSummary({ move_count: 3, unchanged_count: 2, conflict_count: 1 }),
  "3 to move · 2 already organized · 1 conflict"
);

ctx.catSelectedPaths.add("a.m4a");
ctx.renderCategorizePreview({
  summary: { move_count: 1, unchanged_count: 1, conflict_count: 1 },
  items: [
    { from: "a.m4a", to: "Artist/Album/a.m4a", status: "move", sidecars: [{ from: "a.lrc", to: "Artist/Album/a.lrc" }] },
    { from: "Artist/Album/b.m4a", to: "Artist/Album/b.m4a", status: "unchanged", reason: "Already in target folder." },
    { from: "c.m4a", to: "Artist/Album/c.m4a", status: "conflict", reason: "Destination file already exists." },
  ],
});
assert.equal(elements["cat-summary"].textContent, "1 to move · 1 already organized · 1 conflict");
assert.equal(elements["cat-preview-list"].children.length, 3);
assert.equal(elements["cat-apply-btn"].disabled, false);

console.log("test_duplicate_play_and_categorize_frontend.mjs: ALL PASSED");
