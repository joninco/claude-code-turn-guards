import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  PARTITION_MODES,
  ReplayError,
  runCli,
  runReplay,
  validateManifest,
} from "./replay.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const manifestPath = path.join(here, "fixtures", "replay-manifest.json");
const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));

const LETTER_OR_EMOJI = /[\p{L}\p{Extended_Pictographic}]/u;

function cloneManifest() {
  return structuredClone(manifest);
}

function caseById(value, id) {
  const found = value.cases.find((entry) => entry.id === id);
  assert.ok(found, `missing case ${id}`);
  return found;
}

function insideQuoteOrFence(text, start, runEnd) {
  if ((text.slice(0, start).match(/```/g) ?? []).length % 2 === 1) return true;
  let position = start;
  while (position < runEnd) {
    const lineStart = position === 0 ? 0 : text.lastIndexOf("\n", position - 1) + 1;
    const lineEnd = text.indexOf("\n", position);
    const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);
    if (/^\s*>/.test(line)) return true;
    if (lineEnd === -1 || lineEnd >= runEnd) break;
    position = lineEnd + 1;
  }
  return false;
}

/*
 * Independent test double. It finds the earliest run of at least four
 * identical units (2-60 code units) covering at least 180 code units. It
 * deliberately applies the quote/fence gate so the fenced and quoted controls
 * abstain.
 */
function detectVerbatim(text) {
  const end = text.length;
  for (let start = 0; start <= end - 8; start += 1) {
    for (let width = 2; width <= 60; width += 1) {
      if (start + width * 4 > end) break;
      const unit = text.slice(start, start + width);
      if (!LETTER_OR_EMOJI.test(unit)) continue;
      let count = 0;
      let position = start;
      while (position + width <= end && text.slice(position, position + width) === unit) {
        count += 1;
        position += width;
      }
      if (count < 4 || count * width < 180) continue;
      if (insideQuoteOrFence(text, start, start + count * width)) continue;
      return { signature: "verbatim", trimAt: start, unit };
    }
  }
  return null;
}

function createFakeDetector({ channel }) {
  let text = "";
  return {
    push(delta) {
      text += delta;
      return detectVerbatim(text);
    },
    reset() {
      text = "";
    },
    get retainedLength() {
      return text.length;
    },
  };
}

function run(value) {
  return runReplay(value, { createDetector: createFakeDetector });
}

test("distributable manifest has hand-labelled synthetic cases", () => {
  assert.equal(manifest.version, 1);
  assert.ok(manifest.cases.length >= 7);
  assert.equal(new Set(manifest.cases.map((entry) => entry.id)).size, manifest.cases.length);
  for (const entry of manifest.cases) {
    assert.equal(entry.source.kind, "synthetic");
    assert.equal(entry.source.synthetic, true);
    assert.ok(entry.source.model);
  }
  const sections = new Set(manifest.cases.map((entry) => entry.source.section));
  assert.ok(sections.has("5.2"));
  assert.ok(sections.has("5.3"));
  assert.ok([...sections].some((section) => section.startsWith("11.")));
  assert.ok(sections.has("detector-replay"));

  const copper = caseById(manifest, "verbatim-copper-coils-visible");
  assert.deepEqual(copper.expected, {
    channel: "visible",
    signature: "verbatim",
    offset: 7,
  });

  const unicode = caseById(manifest, "verbatim-unicode-prefix-visible");
  assert.equal(unicode.expected.offset, 14);
  assert.equal(unicode.events[0].text.length, 14);
  assert.equal(Buffer.byteLength(unicode.events[0].text), 18);

  const splitSurrogate = caseById(manifest, "verbatim-split-surrogate-visible");
  assert.equal(splitSurrogate.expected.offset, 9);
  assert.equal(splitSurrogate.events[0].text.endsWith("\uD83D"), true);
  assert.equal(splitSurrogate.events[1].text.startsWith("\uDE80"), true);
  assert.equal(splitSurrogate.events.map((event) => event.text).join("").startsWith("Ready.\n🚀"), true);
});

test("unchanged valid traces pass every delivery partition", () => {
  const report = run(manifest);
  assert.equal(report.ok, true, report.errors.join("\n"));
  assert.deepEqual(
    {
      positives: report.summary.positives,
      detected: report.summary.detected,
      missed: report.summary.missed,
      negatives: report.summary.negatives,
      falseFires: report.summary.falseFires,
    },
    { positives: 3, detected: 3, missed: 0, negatives: 6, falseFires: 0 },
  );

  for (const result of report.results) {
    assert.equal(result.partitionMismatch, false, result.id);
    const hits = PARTITION_MODES.map((mode) => result.actualByPartition[mode]);
    for (const hit of hits) {
      assert.deepEqual(hit, hits[0], `${result.id} partition hits differ`);
    }
  }

  const copper = report.results.find((entry) => entry.id === "verbatim-copper-coils-visible");
  assert.equal(copper.actualByPartition.single.channel, "visible");
  assert.equal(copper.actualByPartition.single.signature, "verbatim");
  assert.equal(copper.actualByPartition.single.trimAt, 7);

  const unicode = report.results.find((entry) => entry.id === "verbatim-unicode-prefix-visible");
  assert.equal(unicode.actualByPartition["one-byte"].trimAt, 14);
  assert.equal(unicode.actualByPartition["seven-byte"].trimAt, 14);
});

test("byte partitions use incremental UTF-8 decoding without altering text", () => {
  const unicodeCase = caseById(manifest, "verbatim-unicode-prefix-visible");
  const singleCase = { version: 1, cases: [unicodeCase] };
  const expectedText = unicodeCase.events
    .filter((event) => event.type === "chunk" && event.channel === "visible")
    .map((event) => event.text)
    .join("");

  for (const mode of PARTITION_MODES) {
    const received = [];
    let resets = 0;
    const factory = ({ channel }) => {
      const detector = createFakeDetector({ channel });
      return {
        push(delta) {
          received.push(delta);
          return detector.push(delta);
        },
        reset() {
          resets += 1;
          detector.reset();
        },
        get retainedLength() {
          return detector.retainedLength;
        },
      };
    };
    const report = runReplay(singleCase, { createDetector: factory, partitions: [mode] });
    assert.equal(report.ok, true, `${mode}: ${report.errors.join("; ")}`);
    assert.equal(resets, 0);
    assert.equal(received.join(""), expectedText, mode);
    assert.equal(received.join("").includes("\uFFFD"), false, mode);
    assert.equal(report.results[0].actualByPartition[mode].trimAt, 14, mode);
  }
});

test("surrogate pair split across same-channel chunks is preserved under every partition", () => {
  const splitCase = caseById(manifest, "verbatim-split-surrogate-visible");
  const singleCase = { version: 1, cases: [splitCase] };
  const expectedText = splitCase.events.map((event) => event.text).join("");
  assert.equal(expectedText.length, 249);
  assert.equal(expectedText.startsWith("Ready.\n🚀"), true);

  for (const mode of PARTITION_MODES) {
    const received = [];
    let text = "";
    let resets = 0;
    const factory = () => ({
      push(delta) {
        received.push(delta);
        text += delta;
        return text === expectedText ? { signature: "verbatim", trimAt: 9 } : null;
      },
      reset() {
        resets += 1;
        text = "";
      },
      get retainedLength() {
        return text.length;
      },
    });
    const report = runReplay(singleCase, { createDetector: factory, partitions: [mode] });
    assert.equal(report.ok, true, `${mode}: ${report.errors.join("; ")}`);
    assert.equal(resets, 0);
    assert.equal(received.join(""), expectedText, mode);
    assert.equal(received.join("").includes("\uFFFD"), false, mode);
    assert.equal(received.join("").includes("🚀"), true, mode);
    assert.equal(report.results[0].actualByPartition[mode].trimAt, 9, mode);
  }
});

test("unpaired surrogates fail fast and never cross channel or reset boundaries", () => {
  const split = caseById(manifest, "verbatim-split-surrogate-visible");

  const crossChannel = structuredClone({ version: 1, cases: [split] });
  const crossChannelCase = crossChannel.cases[0];
  crossChannelCase.channels = ["visible", "thinking"];
  crossChannelCase.events[1].channel = "thinking";
  assert.throws(() => validateManifest(crossChannel), /unpaired (high|low) surrogate/);

  const crossReset = structuredClone({ version: 1, cases: [split] });
  crossReset.cases[0].events.splice(1, 0, { type: "progress", reason: "tool-result" });
  assert.throws(() => validateManifest(crossReset), /unpaired (high|low) surrogate/);

  const endHigh = structuredClone({ version: 1, cases: [split] });
  endHigh.cases[0].events.pop();
  assert.throws(() => validateManifest(endHigh), /unpaired high surrogate/);

  const startLow = structuredClone({ version: 1, cases: [split] });
  startLow.cases[0].events.shift();
  assert.throws(() => validateManifest(startLow), /unpaired low surrogate/);
});

test("progress events reset at their explicit boundary and not inside text", () => {
  const progressCase = caseById(manifest, "control-half-runs-tool-progress");
  const singleCase = { version: 1, cases: [progressCase] };

  for (const mode of PARTITION_MODES) {
    const events = [];
    const factory = ({ channel }) => {
      const detector = createFakeDetector({ channel });
      return {
        push(delta) {
          events.push(["push", channel, delta]);
          return detector.push(delta);
        },
        reset() {
          events.push(["reset", channel]);
          detector.reset();
        },
        get retainedLength() {
          return detector.retainedLength;
        },
      };
    };
    const report = runReplay(singleCase, { createDetector: factory, partitions: [mode] });
    assert.equal(report.ok, true, `${mode}: ${report.errors.join("; ")}`);
    assert.equal(events.filter((event) => event[0] === "reset").length, 1, mode);
    const resetIndex = events.findIndex((event) => event[0] === "reset");
    assert.ok(events.slice(0, resetIndex).every((event) => event[0] === "push"), mode);
    assert.ok(events.slice(resetIndex + 1).every((event) => event[0] === "push"), mode);
  }
});

test("a shifted expected offset is rejected", () => {
  const bad = cloneManifest();
  caseById(bad, "verbatim-copper-coils-visible").expected.offset = 8;
  const report = run(bad);
  assert.equal(report.ok, false);
  assert.match(report.errors.join("\n"), /wrong offset: expected 8, got 7/);
});

test("mislabeled controls and positives are rejected", () => {
  const controlAsPositive = cloneManifest();
  caseById(controlAsPositive, "control-whitespace-pad-250").expected = {
    channel: "visible",
    signature: "verbatim",
    offset: 0,
  };
  const controlReport = run(controlAsPositive);
  assert.equal(controlReport.ok, false);
  assert.match(controlReport.errors.join("\n"), /missed expected/);

  const positiveAsControl = cloneManifest();
  caseById(positiveAsControl, "verbatim-copper-coils-visible").expected = null;
  const positiveReport = run(positiveAsControl);
  assert.equal(positiveReport.ok, false);
  assert.match(positiveReport.errors.join("\n"), /spurious hit/);
});

test("missing and wrong hashes are rejected before replay", () => {
  const missing = cloneManifest();
  delete caseById(missing, "verbatim-copper-coils-visible").rawSha256.visible;
  assert.throws(() => validateManifest(missing), ReplayError);
  assert.throws(() => validateManifest(missing), /rawSha256/);

  const absent = cloneManifest();
  delete caseById(absent, "verbatim-copper-coils-visible").rawSha256;
  assert.throws(() => validateManifest(absent), /rawSha256/);

  const wrong = cloneManifest();
  caseById(wrong, "verbatim-copper-coils-visible").rawSha256.visible = "0".repeat(64);
  assert.throws(() => validateManifest(wrong), /does not match/);
});

test("altered bytes are rejected by the raw hash", () => {
  const altered = cloneManifest();
  const unicode = caseById(altered, "verbatim-unicode-prefix-visible");
  unicode.events[0].text = unicode.events[0].text.replace("😀", "😁");
  assert.throws(() => validateManifest(altered), /does not match/);
});

test("joining two channels is rejected", () => {
  const joined = cloneManifest();
  const split = caseById(joined, "control-half-runs-two-channels");
  for (const event of split.events) {
    if (event.type === "chunk" && event.channel === "thinking") event.channel = "visible";
  }
  assert.throws(() => validateManifest(joined), /no chunk text|does not match/);

  const rewritten = cloneManifest();
  const rewrittenSplit = caseById(rewritten, "control-half-runs-two-channels");
  for (const event of rewrittenSplit.events) {
    if (event.type === "chunk" && event.channel === "thinking") event.channel = "visible";
  }
  rewrittenSplit.channels = ["visible"];
  delete rewrittenSplit.rawSha256.thinking;
  assert.throws(() => validateManifest(rewritten), /does not match/);
});

test("duplicate ids are rejected", () => {
  const duplicate = cloneManifest();
  duplicate.cases.push(structuredClone(duplicate.cases[0]));
  assert.throws(() => validateManifest(duplicate), /duplicate id/);
});

test("missing and invalid expected labels are rejected", () => {
  const missing = cloneManifest();
  delete caseById(missing, "verbatim-copper-coils-visible").expected;
  assert.throws(() => validateManifest(missing), /expected is required/);

  const negativeOffset = cloneManifest();
  caseById(negativeOffset, "verbatim-copper-coils-visible").expected.offset = -1;
  assert.throws(() => validateManifest(negativeOffset), /non-negative integer/);

  const fractionalOffset = cloneManifest();
  caseById(fractionalOffset, "verbatim-copper-coils-visible").expected.offset = 1.5;
  assert.throws(() => validateManifest(fractionalOffset), /non-negative integer/);

  const outside = cloneManifest();
  caseById(outside, "verbatim-copper-coils-visible").expected.offset = 100000;
  assert.throws(() => validateManifest(outside), /outside channel/);

  const badSignature = cloneManifest();
  caseById(badSignature, "verbatim-copper-coils-visible").expected.signature = "not-a-signature";
  assert.throws(() => validateManifest(badSignature), /signature/);

  const badChannel = cloneManifest();
  caseById(badChannel, "verbatim-copper-coils-visible").expected.channel = "thinking";
  assert.throws(() => validateManifest(badChannel), /expected\.channel/);
});

test("unstructured and unknown events are rejected", () => {
  const stringEvent = cloneManifest();
  stringEvent.cases[0].events[0] = "Ready.\n";
  assert.throws(() => validateManifest(stringEvent), /event must be an object/);

  const unknownEvent = cloneManifest();
  unknownEvent.cases[0].events.push({ type: "note", text: "x" });
  assert.throws(() => validateManifest(unknownEvent), /unknown event type/);

  const badProgress = cloneManifest();
  const progress = caseById(badProgress, "control-half-runs-tool-progress").events.find(
    (event) => event.type === "progress",
  );
  progress.reason = 42;
  assert.throws(() => validateManifest(badProgress), /progress reason/);
});

test("an empty suite is rejected", () => {
  assert.throws(() => validateManifest({ version: 1, cases: [] }), /at least one case/);
});

test("CLI reports the valid suite with an injected detector", async () => {
  const lines = [];
  const code = await runCli(["--manifest", manifestPath], {
    createDetector: createFakeDetector,
    log: (line) => lines.push(line),
    errorLog: (line) => lines.push(line),
  });
  assert.equal(code, 0);
  const output = lines.join("\n");
  assert.match(
    output,
    /cases=9 positives=3 detected=3 missed=0 negatives=6 false-fires=0/,
  );
  assert.match(output, /source=synthetic model=hand-labelled/);
});

test("CLI exits nonzero for a wrong offset", async () => {
  const bad = cloneManifest();
  caseById(bad, "verbatim-copper-coils-visible").expected.offset = 8;
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "replay-test-"));
  const file = path.join(directory, "manifest.json");
  fs.writeFileSync(file, JSON.stringify(bad));
  const code = await runCli(["--manifest", file], {
    createDetector: createFakeDetector,
    log: () => {},
    errorLog: () => {},
  });
  assert.notEqual(code, 0);
});

test("CLI exits nonzero for an empty suite", async () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "replay-test-"));
  const file = path.join(directory, "empty.json");
  fs.writeFileSync(file, JSON.stringify({ version: 1, cases: [] }));
  const code = await runCli(["--manifest", file], {
    createDetector: createFakeDetector,
    log: () => {},
    errorLog: () => {},
  });
  assert.equal(code, 2);
});
