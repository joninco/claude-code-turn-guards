/*
 * Detector replay instrument.
 *
 * The manifest is a versioned JSON description of labelled channel events. A
 * case owns one or more channels; each channel is fed to one detector instance
 * created with `createLoopDetector({channel, allowRepetition: false})`. Chunk
 * text is hashed as UTF-8 so a changed byte, a changed channel, or a missing
 * channel is visible before a detector runs. `expected` is either null for an
 * abstention or the hand-labelled signature, channel, and original UTF-16
 * offset of the first hit.
 *
 * This module does not import the detector at module load. The CLI imports
 * `../src/loop.js` only when this file is the process entry point; tests and
 * callers inject a factory into the exported functions.
 */

import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const SIGNATURE_IDS = new Set([
  "verbatim",
  "near-duplicate",
  "low-diversity",
  "replacement-glyph",
  "whitespace-repeat",
  "low-novelty",
  "short-intent",
  "micro-frame",
  "intent-thrash",
  "tool-input",
]);

export const PARTITION_MODES = Object.freeze(["single", "one-byte", "seven-byte"]);

export class ReplayError extends Error {
  constructor(message) {
    super(message);
    this.name = "ReplayError";
  }
}

function fail(message) {
  throw new ReplayError(message);
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isNonEmptyString(value) {
  return typeof value === "string" && value.length > 0;
}

function isHexDigest(value) {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

function isHighSurrogate(code) {
  return code >= 0xd800 && code <= 0xdbff;
}

function isLowSurrogate(code) {
  return code >= 0xdc00 && code <= 0xdfff;
}

/*
 * Channel text is a sequence of UTF-16 code units. A surrogate pair may
 * straddle two typed chunks in the same channel, but it must not straddle a
 * channel or progress boundary. Reject unpaired code units instead of letting
 * TextEncoder replace them with U+FFFD.
 */
function assertWellFormedUtf16(text, label) {
  for (let offset = 0; offset < text.length; offset += 1) {
    const code = text.charCodeAt(offset);
    if (isHighSurrogate(code)) {
      if (offset + 1 >= text.length || !isLowSurrogate(text.charCodeAt(offset + 1))) {
        fail(`${label}: unpaired high surrogate at UTF-16 offset ${offset}`);
      }
      offset += 1;
    } else if (isLowSurrogate(code)) {
      fail(`${label}: unpaired low surrogate at UTF-16 offset ${offset}`);
    }
  }
}

function sha256(text) {
  return createHash("sha256").update(Buffer.from(text, "utf8")).digest("hex");
}

function sorted(values) {
  return [...values].sort();
}

function formatHit(hit) {
  if (hit === null) return "null";
  return `${hit.signature}@${hit.channel}:${hit.trimAt}`;
}

function formatExpected(expected) {
  if (expected === null) return "null";
  return `${expected.signature}@${expected.channel}:${expected.offset}`;
}

function sameHit(left, right) {
  if (left === null || right === null) return left === right;
  return (
    left.channel === right.channel &&
    left.signature === right.signature &&
    left.trimAt === right.trimAt
  );
}

/**
 * Validate a v1 manifest and return prepared case contexts. Throws ReplayError
 * for a duplicate id, an invalid or missing expected label, a missing or wrong
 * raw hash, an out-of-range offset, or an unstructured event.
 */
export function validateManifest(manifest) {
  if (!isObject(manifest)) fail("manifest must be an object");
  if (manifest.version !== 1) fail("manifest version must be 1");
  if (!Array.isArray(manifest.cases) || manifest.cases.length === 0) {
    fail("manifest must contain at least one case");
  }

  const ids = new Set();
  return manifest.cases.map((caseDef, caseIndex) => {
    const where = `cases[${caseIndex}]`;
    if (!isObject(caseDef)) fail(`${where}: case must be an object`);

    const id = caseDef.id;
    if (!isNonEmptyString(id)) fail(`${where}: id must be a non-empty string`);
    if (ids.has(id)) fail(`${where}: duplicate id ${JSON.stringify(id)}`);
    ids.add(id);
    const label = `${where} (${id})`;

    const channels = caseDef.channels;
    if (!Array.isArray(channels) || channels.length === 0) {
      fail(`${label}: channels must be a non-empty array`);
    }
    const channelSet = new Set();
    for (const channel of channels) {
      if (!isNonEmptyString(channel)) {
        fail(`${label}: every channel must be a non-empty string`);
      }
      if (channelSet.has(channel)) fail(`${label}: duplicate channel ${JSON.stringify(channel)}`);
      channelSet.add(channel);
    }

    const source = caseDef.source;
    if (!isObject(source)) fail(`${label}: source must be an object`);
    if (source.kind !== "synthetic" && source.kind !== "captured") {
      fail(`${label}: source.kind must be "synthetic" or "captured"`);
    }
    const expectedSynthetic = source.kind === "synthetic";
    if (typeof source.synthetic !== "boolean" || source.synthetic !== expectedSynthetic) {
      fail(`${label}: source.synthetic must agree with source.kind`);
    }
    if (!isNonEmptyString(source.model)) fail(`${label}: source.model must be a non-empty string`);
    if (source.section !== undefined && !isNonEmptyString(source.section)) {
      fail(`${label}: source.section must be a non-empty string when present`);
    }

    const events = caseDef.events;
    if (!Array.isArray(events) || events.length === 0) {
      fail(`${label}: events must be a non-empty array`);
    }
    const channelText = new Map(channels.map((channel) => [channel, ""]));
    const segmentText = new Map(channels.map((channel) => [channel, ""]));
    events.forEach((event, eventIndex) => {
      const eventLabel = `${label} events[${eventIndex}]`;
      if (!isObject(event)) fail(`${eventLabel}: event must be an object`);
      if (event.type === "chunk") {
        if (!isNonEmptyString(event.channel) || !channelText.has(event.channel)) {
          fail(`${eventLabel}: chunk channel must be one of ${channels.join(", ")}`);
        }
        if (!isNonEmptyString(event.text)) {
          fail(`${eventLabel}: chunk text must be a non-empty string`);
        }
        channelText.set(event.channel, channelText.get(event.channel) + event.text);
        segmentText.set(event.channel, segmentText.get(event.channel) + event.text);
      } else if (event.type === "progress") {
        if (!isNonEmptyString(event.reason)) {
          fail(`${eventLabel}: progress reason must be a non-empty string`);
        }
        for (const [channel, text] of segmentText) {
          assertWellFormedUtf16(text, `${label} channel ${channel} before progress`);
          segmentText.set(channel, "");
        }
      } else {
        fail(`${eventLabel}: unknown event type ${JSON.stringify(event.type)}`);
      }
    });
    for (const [channel, text] of segmentText) {
      assertWellFormedUtf16(text, `${label} channel ${channel}`);
    }
    for (const [channel, text] of channelText) {
      if (text.length === 0) fail(`${label}: channel ${channel} has no chunk text`);
    }

    const hashes = caseDef.rawSha256;
    if (!isObject(hashes)) {
      fail(`${label}: rawSha256 must be an object keyed by channel`);
    }
    if (JSON.stringify(sorted(Object.keys(hashes))) !== JSON.stringify(sorted(channels))) {
      fail(`${label}: rawSha256 keys must exactly match channels`);
    }
    for (const channel of channels) {
      if (!isHexDigest(hashes[channel])) {
        fail(`${label}: rawSha256.${channel} must be 64 lowercase hex characters`);
      }
      const actual = sha256(channelText.get(channel));
      if (actual !== hashes[channel]) {
        fail(`${label}: rawSha256.${channel} does not match the UTF-8 channel bytes`);
      }
    }

    if (!Object.prototype.hasOwnProperty.call(caseDef, "expected")) {
      fail(`${label}: expected is required; use null for an abstention`);
    }
    let expected = null;
    if (caseDef.expected !== null) {
      const value = caseDef.expected;
      if (!isObject(value)) fail(`${label}: expected must be null or an object`);
      if (!isNonEmptyString(value.channel) || !channelText.has(value.channel)) {
        fail(`${label}: expected.channel must name a declared channel`);
      }
      if (!SIGNATURE_IDS.has(value.signature)) {
        fail(`${label}: expected.signature is not a detector signature id`);
      }
      if (!Number.isInteger(value.offset) || value.offset < 0) {
        fail(`${label}: expected.offset must be a non-negative integer`);
      }
      if (value.offset >= channelText.get(value.channel).length) {
        fail(`${label}: expected.offset is outside channel ${value.channel}`);
      }
      expected = {
        channel: value.channel,
        signature: value.signature,
        offset: value.offset,
      };
    }

    return {
      id,
      channels: [...channels],
      events,
      channelText,
      expected,
      source: { kind: source.kind, model: source.model },
    };
  });
}

function splitUtf8(text, mode) {
  const bytes = new TextEncoder().encode(text);
  const width = mode === "one-byte" ? 1 : mode === "seven-byte" ? 7 : bytes.length;
  if (width === 0) return [];
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const pieces = [];
  for (let offset = 0; offset < bytes.length; offset += width) {
    const piece = decoder.decode(bytes.subarray(offset, offset + width), { stream: true });
    if (piece.length > 0) pieces.push(piece);
  }
  const tail = decoder.decode();
  if (tail.length > 0) pieces.push(tail);
  return pieces;
}

function normalizeHit(channel, rawHit) {
  if (!isObject(rawHit)) fail(`detector returned a non-object hit for ${channel}`);
  if (!SIGNATURE_IDS.has(rawHit.signature)) {
    fail(`detector returned unknown signature ${JSON.stringify(rawHit.signature)} for ${channel}`);
  }
  if (!Number.isInteger(rawHit.trimAt) || rawHit.trimAt < 0) {
    fail(`detector returned an invalid trimAt for ${channel}`);
  }
  if (rawHit.unit !== undefined && typeof rawHit.unit !== "string") {
    fail(`detector returned a non-string unit for ${channel}`);
  }
  const hit = { channel, signature: rawHit.signature, trimAt: rawHit.trimAt };
  if (rawHit.unit !== undefined) hit.unit = rawHit.unit;
  return hit;
}

function replayCase(context, createDetector, mode) {
  const detectors = new Map();
  for (const channel of context.channels) {
    const detector = createDetector({ channel, allowRepetition: false });
    if (!detector || typeof detector.push !== "function" || typeof detector.reset !== "function") {
      fail(`detector for ${channel} must expose push() and reset()`);
    }
    if (typeof detector.retainedLength !== "number") {
      fail(`detector for ${channel} must expose a numeric retainedLength`);
    }
    detectors.set(channel, detector);
  }

  // Hold a trailing high surrogate in its channel until the next same-channel
  // chunk supplies the low surrogate. It never waits across a progress reset.
  const pendingHigh = new Map(context.channels.map((channel) => [channel, ""]));

  for (const event of context.events) {
    if (event.type === "progress") {
      for (const [channel, held] of pendingHigh) {
        if (held !== "") {
          fail(`unpaired high surrogate in channel ${channel} at progress boundary`);
        }
      }
      for (const detector of detectors.values()) detector.reset();
      continue;
    }

    const channel = event.channel;
    let text = event.text;
    const held = pendingHigh.get(channel);
    if (held !== "") {
      if (text.length === 0 || !isLowSurrogate(text.charCodeAt(0))) {
        fail(`unpaired high surrogate in channel ${channel} before the next chunk`);
      }
      text = held + text;
      pendingHigh.set(channel, "");
    } else if (text.length > 0 && isLowSurrogate(text.charCodeAt(0))) {
      fail(`unpaired low surrogate at the start of channel ${channel}`);
    }

    if (text.length > 0 && isHighSurrogate(text.charCodeAt(text.length - 1))) {
      pendingHigh.set(channel, text[text.length - 1]);
      text = text.slice(0, -1);
    }
    if (text.length === 0) continue;

    assertWellFormedUtf16(text, `channel ${channel}`);
    const detector = detectors.get(channel);
    for (const delta of splitUtf8(text, mode)) {
      const rawHit = detector.push(delta);
      if (rawHit !== null && rawHit !== undefined) {
        return normalizeHit(channel, rawHit);
      }
    }
  }

  for (const [channel, held] of pendingHigh) {
    if (held !== "") fail(`unpaired high surrogate in channel ${channel} at end of case`);
  }
  return null;
}

/**
 * Replay every case under each requested delivery partition. A case passes only
 * when all partitions report the same first hit and that hit matches the label.
 * Returns a report with counts, per-source/model counts, per-case details, and
 * flat error strings. It does not throw for a detector mismatch or a false fire.
 */
export function runReplay(manifest, options = {}) {
  const { createDetector, partitions = PARTITION_MODES } = options;
  if (typeof createDetector !== "function") {
    fail("runReplay requires a createDetector function");
  }
  if (
    !Array.isArray(partitions) ||
    partitions.length === 0 ||
    partitions.some((mode) => !PARTITION_MODES.includes(mode))
  ) {
    fail(`partitions must be a non-empty subset of ${PARTITION_MODES.join(", ")}`);
  }

  const contexts = validateManifest(manifest);
  const bySourceModel = new Map();
  const results = [];
  const errors = [];
  let positives = 0;
  let negatives = 0;
  let detected = 0;
  let missed = 0;
  let falseFires = 0;

  for (const context of contexts) {
    const key = `${context.source.kind}/${context.source.model}`;
    if (!bySourceModel.has(key)) {
      bySourceModel.set(key, {
        source: context.source.kind,
        model: context.source.model,
        positives: 0,
        detected: 0,
        missed: 0,
        negatives: 0,
        falseFires: 0,
      });
    }
    const bucket = bySourceModel.get(key);

    const actualByPartition = {};
    const caseErrors = [];
    for (const mode of partitions) {
      try {
        actualByPartition[mode] = replayCase(context, createDetector, mode);
      } catch (error) {
        actualByPartition[mode] = null;
        caseErrors.push(`${mode}: ${error.message}`);
      }
    }

    const baseline = actualByPartition[partitions[0]];
    let partitionMismatch = false;
    for (const mode of partitions.slice(1)) {
      if (!sameHit(baseline, actualByPartition[mode])) {
        partitionMismatch = true;
        caseErrors.push(
          `partition mismatch: ${partitions[0]}=${formatHit(baseline)} ${mode}=${formatHit(actualByPartition[mode])}`,
        );
      }
    }

    if (context.expected === null) {
      negatives += 1;
      bucket.negatives += 1;
      const fired = partitions
        .map((mode) => actualByPartition[mode])
        .find((hit) => hit !== null);
      if (fired) {
        falseFires += 1;
        bucket.falseFires += 1;
        caseErrors.push(`spurious hit: ${formatHit(fired)}`);
      }
    } else {
      positives += 1;
      bucket.positives += 1;
      const actual = baseline;
      if (actual === null) {
        missed += 1;
        bucket.missed += 1;
        caseErrors.push(`missed expected ${formatExpected(context.expected)}`);
      } else {
        if (actual.channel !== context.expected.channel) {
          caseErrors.push(`wrong channel: expected ${context.expected.channel}, got ${actual.channel}`);
        }
        if (actual.signature !== context.expected.signature) {
          caseErrors.push(
            `wrong signature: expected ${context.expected.signature}, got ${actual.signature}`,
          );
        }
        if (actual.trimAt !== context.expected.offset) {
          caseErrors.push(
            `wrong offset: expected ${context.expected.offset}, got ${actual.trimAt}`,
          );
        }
        const matchesLabel =
          actual.channel === context.expected.channel &&
          actual.signature === context.expected.signature &&
          actual.trimAt === context.expected.offset;
        if (matchesLabel && !partitionMismatch) {
          detected += 1;
          bucket.detected += 1;
        } else {
          missed += 1;
          bucket.missed += 1;
        }
      }
    }

    if (caseErrors.length > 0) {
      errors.push(...caseErrors.map((error) => `${context.id}: ${error}`));
    }
    results.push({
      id: context.id,
      expected: context.expected,
      actualByPartition,
      partitionMismatch,
      errors: caseErrors,
    });
  }

  return {
    ok: errors.length === 0,
    summary: {
      cases: contexts.length,
      positives,
      detected,
      missed,
      negatives,
      falseFires,
      bySourceModel: [...bySourceModel.values()],
    },
    results,
    errors,
  };
}

function parseManifestArg(argv) {
  let manifestPath = null;
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === "--manifest") {
      if (index + 1 >= argv.length) fail("--manifest requires a path");
      manifestPath = argv[(index += 1)];
    } else if (argument.startsWith("--manifest=")) {
      manifestPath = argument.slice("--manifest=".length);
    } else {
      fail(`unknown argument ${JSON.stringify(argument)}`);
    }
  }
  if (!isNonEmptyString(manifestPath)) {
    fail("usage: node qa/replay.mjs --manifest <path>");
  }
  return manifestPath;
}

function printReport(report, log) {
  const summary = report.summary;
  log(
    `cases=${summary.cases} positives=${summary.positives} detected=${summary.detected} ` +
      `missed=${summary.missed} negatives=${summary.negatives} false-fires=${summary.falseFires}`,
  );
  for (const bucket of summary.bySourceModel) {
    log(
      `source=${bucket.source} model=${bucket.model} positives=${bucket.positives} ` +
        `detected=${bucket.detected} missed=${bucket.missed} negatives=${bucket.negatives} ` +
        `false-fires=${bucket.falseFires}`,
    );
  }
  for (const error of report.errors) log(`FAIL ${error}`);
}

/**
 * CLI body with an injected detector factory. The process entry point loads
 * `../src/loop.js` and passes its `createLoopDetector` here.
 */
export async function runCli(argv, options = {}) {
  const { createDetector, log = console.log, errorLog = console.error } = options;
  if (typeof createDetector !== "function") {
    fail("runCli requires a createDetector function");
  }
  let manifestPath;
  try {
    manifestPath = parseManifestArg(argv);
  } catch (error) {
    errorLog(`replay: ${error.message}`);
    return 2;
  }
  let manifest;
  try {
    manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  } catch (error) {
    errorLog(`replay: cannot load manifest ${manifestPath}: ${error.message}`);
    return 2;
  }
  let report;
  try {
    report = runReplay(manifest, { createDetector });
  } catch (error) {
    errorLog(`replay: ${error.message}`);
    return 2;
  }
  printReport(report, log);
  return report.ok ? 0 : 1;
}

async function main(argv) {
  let createDetector;
  try {
    ({ createLoopDetector: createDetector } = await import(new URL("../src/loop.js", import.meta.url)));
  } catch (error) {
    console.error(`replay: cannot load ../src/loop.js: ${error.message}`);
    return 2;
  }
  if (typeof createDetector !== "function") {
    console.error("replay: ../src/loop.js must export createLoopDetector");
    return 2;
  }
  return runCli(argv, { createDetector });
}

const invokedAsCli =
  process.argv[1] !== undefined && import.meta.url === pathToFileURL(process.argv[1]).href;

if (invokedAsCli) {
  try {
    process.exitCode = await main(process.argv.slice(2));
  } catch (error) {
    console.error(`replay: ${error.message}`);
    process.exitCode = 2;
  }
}
