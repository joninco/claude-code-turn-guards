"""Independent acceptance cases for stream interruption and loop detection.

The installed checks use only the stock CLI behind :func:`qa.driver.run_session`
and inspect the resulting trace with :func:`qa.oracle.assert_observations`.
The component checks drive the pure loop detector and the streaming adapter in
isolated Node processes.  Failed observations raise; successful calls return
the names of the observations they actually made.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from qa.driver import run_session, text_events
from qa.oracle import assert_observations
from qa.verify import call_js, node_case


# A 48-code-unit alphabetic unit. Four adjacent copies cross the detector's
# 180-code-unit, four-copy threshold; thirty-five copies keep the provider
# writing after the first eligible cut.
_LOOP_UNIT = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUV"
_LOOP_READY = "Ready.\n"
_LOOP_CUT_REPETITIONS = 4
_LOOP_REPETITIONS = 35
_LOOP_TEXT = _LOOP_READY + _LOOP_UNIT * _LOOP_REPETITIONS
_LOOP_RETAINED = _LOOP_READY + _LOOP_UNIT * _LOOP_CUT_REPETITIONS
_SMOKE_TEXT = (
    "SMOKE_OK\n"
    "The copper sample is stable. The copper sample is stable."
)
_PROTECTED_REPETITION_TEXT = (
    "Quoted reference:\n```text\n"
    + _LOOP_UNIT * _LOOP_REPETITIONS
    + "\n```\nEnd of quoted reference."
)
_INTENTIONAL_REPETITION_PROMPT = (
    "Begin with Ready. on its own line, then repeat the supplied "
    f"48-character unit exactly {_LOOP_REPETITIONS} times, then stop."
)

_LOOP_CHANNEL = "visible"
_TOOL_CHANNEL = "tool:review-fixture"

_EXPECTED_SOCKET_CLOSE = re.compile(
    r"peer closed during stream for request (0|[1-9][0-9]*): "
    r"(?:ConnectionResetError|BrokenPipeError): [^\r\n]+"
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _synthetic_case(
    *,
    case_id: str,
    text: str,
    channel: str,
    offset: int,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "source": {
            "kind": "synthetic",
            "synthetic": True,
            "model": "hand-labelled",
            "section": "streams",
        },
        "channels": [channel],
        "events": [{"type": "chunk", "channel": channel, "text": text}],
        "rawSha256": {channel: _sha256_text(text)},
        "expected": {
            "channel": channel,
            "signature": case_id,
            "offset": offset,
        },
    }


def _loop_manifest() -> dict[str, Any]:
    """Ten labelled positive families used by the component detector check."""

    phrase = "The quick brown fox jumps over the lazy dog. "
    regions = [
        "north",
        "south",
        "east",
        "west",
        "upper",
        "lower",
        "central",
        "outer",
        "inner",
        "main",
    ]

    state = 7
    alphabet = "abcdefghij"
    low_diversity_run = ""
    for _ in range(400):
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        low_diversity_run += alphabet[state % len(alphabet)]
    low_diversity_prefix = "Start here.\n"
    replacement_prefix = "The text decodes to "

    state = 17
    whitespace_text = ""
    for _ in range(100):
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        whitespace_text += "ok" + " " * (1 + state % 7) + "\n"

    low_novelty_text = "\n".join(
        [
            "We need to talk about alpha while the situation remains open.",
            "We need to think about beta while the situation remains unclear.",
            "We need to look at gamma while the situation remains fluid.",
            "We need to reason about delta while the situation remains active.",
            "We need to speak about epsilon while the situation remains broad.",
            "We need to reflect on zeta while the situation remains wide.",
            "We need to focus on eta while the situation remains complex.",
            "We need to dwell on theta while the situation remains open.",
        ]
    ) + "\n"

    short_intent_text = "\n".join(
        f"Let me check the {ordinal} part."
        for ordinal in (
            "first",
            "second",
            "third",
            "fourth",
            "fifth",
            "sixth",
            "seventh",
            "eighth",
            "ninth",
            "tenth",
            "eleventh",
            "twelfth",
        )
    )

    micro_text = "\n".join(
        [
            "Snapshot.",
            "Run.",
            "Now.",
            "Go.",
            "Snapshot.",
            "Run.",
            "Now.",
            "Go.",
            "Snapshot.",
            "Run.",
            "Now.",
            "Go.",
            "Snapshot.",
            "Run.",
        ]
    )

    intent_thrash_text = (
        "Let me check the code and then let me inspect the code and then "
        "let me review the code and then let me verify the code and then "
        "let me test the code and then let me confirm the code."
    )

    cases = [
        _synthetic_case(
            case_id="verbatim",
            text=_LOOP_READY + phrase * 6,
            channel=_LOOP_CHANNEL,
            offset=len(_LOOP_READY),
        ),
        _synthetic_case(
            case_id="near-duplicate",
            text="\n".join(
                f"Review the {region} office planning note and confirm the "
                "standard checklist today."
                for region in regions
            )
            + "\n",
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="low-diversity",
            text=low_diversity_prefix + low_diversity_run,
            channel=_LOOP_CHANNEL,
            offset=len(low_diversity_prefix),
        ),
        _synthetic_case(
            case_id="replacement-glyph",
            text=replacement_prefix + "\uFFFD" * 20,
            channel=_LOOP_CHANNEL,
            offset=len(replacement_prefix),
        ),
        _synthetic_case(
            case_id="whitespace-repeat",
            text=whitespace_text,
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="low-novelty",
            text=low_novelty_text,
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="short-intent",
            text=short_intent_text,
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="micro-frame",
            text=micro_text,
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="intent-thrash",
            text=intent_thrash_text,
            channel=_LOOP_CHANNEL,
            offset=0,
        ),
        _synthetic_case(
            case_id="tool-input",
            text='{"command":"echo hello"} ' * 20,
            channel=_TOOL_CHANNEL,
            offset=0,
        ),
    ]
    return {
        "version": 1,
        "description": "Stream component positive families.",
        "cases": cases,
    }


_LOOP_COMPONENT_SOURCE = r"""
import { readFileSync } from "node:fs";

const payload = JSON.parse(readFileSync(0, "utf8"));
const { createLoopDetector } = await import("./src/loop.js");
const { runReplay } = await import("./qa/replay.mjs");

const unit = payload.unit;
const ready = payload.ready;

function failed(message) {
  throw new Error(message);
}

function check(condition, message) {
  if (!condition) failed(message);
}

function splitInto(text, width) {
  const pieces = [];
  for (let offset = 0; offset < text.length; offset += width) {
    pieces.push(text.slice(offset, offset + width));
  }
  return pieces;
}

function firstHit(text, options = {}, width = null) {
  const detector = createLoopDetector({
    channel: options.channel || "visible",
    allowRepetition: options.allowRepetition === true,
  });
  const pieces = width === null ? [text] : splitInto(text, width);
  let hit = null;
  for (const piece of pieces) {
    hit = detector.push(piece);
    if (hit !== null) break;
  }
  return { hit, retainedLength: detector.retainedLength, detector };
}

function replay(manifest) {
  return runReplay(manifest, { createDetector: createLoopDetector });
}

const manifest = JSON.parse(readFileSync("qa/fixtures/replay-manifest.json", "utf8"));
const report = replay(manifest);
const families = replay(payload.families);

const threeCopies = firstHit(ready + unit.repeat(3)).hit;
const shortFour = firstHit("abcdefghijklmnopqrstuvwxyzABCD ".repeat(4)).hit;
const sixCopies = firstHit(ready + unit.repeat(6), {}, 1).hit;

const unicodePrefix = "Préfixe 😀 é\n";
const unicodeText = unicodePrefix + "Unicode offsets stay in code units. ".repeat(6);
const unicodeHit = firstHit(unicodeText, {}, 7).hit;

const replayedPrefix = ready + unit.repeat(3);
const replayDetector = createLoopDetector({ channel: "visible", allowRepetition: false });
const beforeReset = replayDetector.push(replayedPrefix);
replayDetector.reset();
const retainedAfterReset = replayDetector.retainedLength;
const freshPrefix = replayDetector.push(replayedPrefix);
const afterNewUnit = replayDetector.push(unit);

const visibleChannel = createLoopDetector({ channel: "visible", allowRepetition: false });
const thinkingChannel = createLoopDetector({ channel: "thinking", allowRepetition: false });
const visibleFirst = visibleChannel.push(ready + unit.repeat(2));
const thinkingFirst = thinkingChannel.push(ready + unit.repeat(2));
const visibleSecond = visibleChannel.push(unit.repeat(2));
const thinkingSecond = thinkingChannel.push(unit);
const visibleThird = visibleChannel.push("Different visible content.");
const thinkingThird = thinkingChannel.push("Different thinking content.");

const resetDetector = createLoopDetector({ channel: "visible", allowRepetition: false });
const beforeProgress = resetDetector.push(ready + unit.repeat(3));
resetDetector.reset();
const afterProgress = resetDetector.push(ready + unit.repeat(3));
const afterProgressNew = resetDetector.push(unit);

const memoryText = [];
let memoryState = 7;
for (let block = 0; block < 40; block += 1) {
  let text = "";
  for (let index = 0; index < 4096; index += 1) {
    memoryState = (Math.imul(memoryState, 1664525) + 1013904223) >>> 0;
    text += String.fromCharCode(97 + (memoryState % 26));
  }
  memoryText.push(text);
}
const memoryDetector = createLoopDetector({ channel: "visible", allowRepetition: false });
let memoryHit = null;
let delivered = 0;
for (const piece of memoryText) {
  memoryHit = memoryDetector.push(piece);
  delivered += piece.length;
  if (memoryHit !== null) break;
}
const allowDetector = createLoopDetector({ channel: "visible", allowRepetition: true });
let allowHit = null;
let allowDelivered = 0;
for (const piece of memoryText) {
  allowHit = allowDetector.push(piece);
  allowDelivered += piece.length;
  if (allowHit !== null) break;
}

const singleDetector = createLoopDetector({ channel: "visible", allowRepetition: false });
const singleText = memoryText.join("");
const singleHit = singleDetector.push(singleText);

const allowRepetition = firstHit(ready + unit.repeat(12), { allowRepetition: true }).hit;
const proseOnly = firstHit(
  "The command text says printf 'hello' but no tool call was delivered. ",
).hit;

process.stdout.write(
  JSON.stringify({
    report,
    families,
    thresholds: {
      threeCopies,
      shortFour,
      oneCharacterHit: sixCopies,
    },
    unicode: {
      prefixLength: unicodePrefix.length,
      hit: unicodeHit,
    },
    replayPrefix: {
      beforeReset,
      retainedAfterReset,
      freshPrefix,
      afterNewUnit,
    },
    channels: {
      visibleFirst,
      thinkingFirst,
      visibleSecond,
      thinkingSecond,
      visibleThird,
      thinkingThird,
    },
    reset: {
      beforeProgress,
      afterProgress,
      afterProgressNew,
    },
    memory: {
      delivered,
      retained: memoryDetector.retainedLength,
      hit: memoryHit,
      allowDelivered,
      allowRetained: allowDetector.retainedLength,
      allowHit,
      singleDelivered: singleText.length,
      singleRetained: singleDetector.retainedLength,
      singleHit,
    },
    allowRepetition,
    proseOnly,
  }),
);
"""


_STREAM_COMPONENT_SOURCE = r"""
import { readFileSync } from "node:fs";

const payload = JSON.parse(readFileSync(0, "utf8"));
let guardStream;
try {
  ({ guardStream } = await import("./src/stream.js"));
} catch (error) {
  throw new Error(`src/stream.js is unavailable: ${error.message}`);
}
if (typeof guardStream !== "function") {
  throw new Error("src/stream.js must export guardStream");
}
const { createLoopDetector } = await import("./src/loop.js");

const unit = payload.unit;
const ready = payload.ready;

function check(condition, message) {
  if (!condition) throw new Error(message);
}

function engine(ref) {
  return { kind: "engine", ref };
}

function textChunk(index, ref, text) {
  return { kind: "text", index, ref, text };
}

function thinkingChunk(index, ref, text) {
  return { kind: "thinking", index, ref, text };
}

function toolChunk(index, ref, id, name) {
  return { kind: "tool", index, ref, id, name };
}

function inputChunk(index, ref, jsonText) {
  return { kind: "input", index, ref, json: jsonText };
}

function stopChunk(ref, stopReason, usage = null) {
  return { kind: "stop", ref, stopReason, usage };
}

function resultValue(answer, stopReason, toolUses = [], usage = null) {
  return {
    turnId: "turn-fixture",
    index: 0,
    answer,
    toolUses,
    stopReason,
    usage,
  };
}

/*
 * A thenable that records whether the adapter observed the result. The
 * original promise gets an internal catch solely so an ignoring implementation
 * cannot terminate the probe with an unhandled rejection.
 */
function trackedPromise(executor) {
  let handled = false;
  const promise = new Promise(executor);
  promise.catch(() => {});
  const wrapper = {
    then(...args) {
      handled = true;
      return promise.then(...args);
    },
    catch(...args) {
      handled = true;
      return promise.catch(...args);
    },
    finally(...args) {
      handled = true;
      return promise.finally(...args);
    },
    get [Symbol.toStringTag]() {
      return "Promise";
    },
  };
  return { promise: wrapper, wasHandled: () => handled };
}

function mockUpstream(items, { value = undefined, error = null } = {}) {
  let index = 0;
  let returnCalls = 0;
  const tracked = trackedPromise((resolve, reject) => {
    if (error !== null) {
      reject(error);
    } else {
      resolve(value);
    }
  });
  const iterator = {
    result: tracked.promise,
    [Symbol.asyncIterator]() {
      return this;
    },
    next() {
      if (index < items.length) {
        return Promise.resolve({ value: items[index++], done: false });
      }
      return Promise.resolve({ value, done: true });
    },
    return(returnValue) {
      returnCalls += 1;
      return Promise.resolve({ value: returnValue, done: true });
    },
    throw(errorValue) {
      return Promise.reject(errorValue);
    },
    get returnCalls() {
      return returnCalls;
    },
    get resultWasHandled() {
      return tracked.wasHandled();
    },
  };
  return iterator;
}

function makePorts(options = {}) {
  const hits = [];
  const finishes = [];
  let allowCalls = 0;
  let recordCalls = 0;
  const ports = {
    detectorFactory(channelOrOptions) {
      const channel =
        typeof channelOrOptions === "string"
          ? channelOrOptions
          : channelOrOptions?.channel || "visible";
      return createLoopDetector({ channel, allowRepetition: false });
    },
    settings: options.settings || { loop: true, stall: true, stop: true },
    allowCut() {
      allowCalls += 1;
      return options.allowCut !== false;
    },
    recordCut(hit) {
      recordCalls += 1;
      hits.push(hit);
      return options.recordCut !== false;
    },
    onFinish(result, evidence) {
      finishes.push({ result, evidence });
    },
  };
  return {
    ports,
    hits,
    finishes,
    allowCalls: () => allowCalls,
    recordCalls: () => recordCalls,
  };
}

async function drive(guard) {
  const chunks = [];
  while (true) {
    const step = await guard.next();
    if (step.done) return { chunks, result: step.value };
    chunks.push(step.value);
  }
}

function event(extra = {}) {
  return {
    turnId: "turn-fixture",
    index: 0,
    model: "claude-sonnet-4-6",
    messageCount: 1,
    ...extra,
  };
}

function textLoopItems({ includeThinking = false, includeTool = false, extraEngine = false } = {}) {
  const items = [engine(1), engine(2)];
  if (extraEngine) items.push(engine(3));
  if (includeThinking) items.push(thinkingChunk(0, 4, "Consider the same copper sample."));
  if (includeTool) {
    items.push(toolChunk(0, 5, "toolu_fixture", "Bash"));
    items.push(inputChunk(0, 6, '{"command":"printf hello"}'));
  }
  items.push(textChunk(0, 7, ready));
  for (let index = 0; index < 35; index += 1) {
    items.push(textChunk(0, 8 + index, unit));
  }
  return items;
}

const results = {};
async function capture(name, callback) {
  try {
    results[name] = { ok: true, ...(await callback()) };
  } catch (error) {
    results[name] = { ok: false, error: error.message };
  }
}

await capture("safe_text_cut", async () => {
  const items = textLoopItems();
  const upstream = mockUpstream(items, { error: new Error("closed after cut") });
  const portState = makePorts();
  const guard = guardStream(event(), () => upstream, portState.ports);
  const out = await drive(guard);
  const stopIndex = out.chunks.findIndex((chunk) => chunk.kind === "stop");
  check(stopIndex >= 0, "safe cut did not yield a stop chunk");
  check(stopIndex === out.chunks.length - 1, "stop chunk was not last");
  check(out.chunks[0] === items[0] && out.chunks[0].kind === "engine" && out.chunks[0].ref === 1, "first structural event was not the native engine ref 1");
  check(out.chunks[1] === items[1] && out.chunks[1].kind === "engine" && out.chunks[1].ref === 2, "second structural event was not the native engine ref 2");
  check(out.chunks[2] === items[2] && out.chunks[2].kind === "text" && out.chunks[2].text === ready, "first text event was not the delivered ready prefix");
  for (let index = 0; index < stopIndex; index += 1) {
    check(out.chunks[index] === items[index], `chunk ${index} was reconstructed or reordered`);
  }
  const stop = out.chunks[stopIndex];
  check(stop.stopReason === "end_turn", "synthetic stop reason was not end_turn");
  check(stop.usage === null, "synthetic stop fabricated usage");
  check(out.result.turnId === "turn-fixture", "result turnId changed");
  check(out.result.index === 0, "result index changed");
  check(out.result.stopReason === "end_turn", "result stop reason was not end_turn");
  check(out.result.usage === null, "cut result fabricated usage");
  check(Array.isArray(out.result.toolUses) && out.result.toolUses.length === 0, "cut result invented a tool use");
  const text = out.chunks.filter((chunk) => chunk.kind === "text").map((chunk) => chunk.text).join("");
  check(text.startsWith(ready + unit.repeat(4)), "cut discarded delivered prefix text");
  check(text.length < ready.length + unit.length * 35, "cut read the entire finite loop");
  check(out.result.answer === text, "cut result answer is not the delivered text");
  check(portState.recordCalls() === 1, "recordCut was not called exactly once");
  check(portState.hits.length === 1, "recordCut received no single hit");
  check(portState.hits[0].trimAt === ready.length, "cut hit trimAt is not the original loop start");
  check(upstream.returnCalls === 1, "upstream iterator.return was not called exactly once");
  check(upstream.resultWasHandled, "rejected upstream result was not observed");
  check(portState.finishes.length === 0, "cut called onFinish as a natural finish");
  return { textLength: text.length, hit: portState.hits[0] };
});

await capture("normal_passthrough", async () => {
  const nativeUsage = {
    input_tokens: 8,
    output_tokens: 2,
    model: "claude-sonnet-4-6",
    provider_usage_extension: { cached_tokens: 11, counter: "opaque" },
  };
  const items = [
    engine(1),
    engine(2),
    textChunk(0, 3, "SMOKE_OK"),
    engine(4),
    stopChunk(5, "end_turn", nativeUsage),
  ];
  const natural = {
    ...resultValue("SMOKE_OK", "end_turn", [], nativeUsage),
    provider_extension: { trace: "opaque", nested: [1, 2, 3] },
    stop_details: { reason: "fixture" },
  };
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "normal stream changed chunk count");
  for (let index = 0; index < items.length; index += 1) {
    check(out.chunks[index] === items[index], `normal chunk ${index} was reconstructed`);
  }
  check(out.result === natural, "normal result was replaced");
  check(out.result.usage === nativeUsage, "native usage object was replaced");
  check(out.result.provider_extension?.nested?.[2] === 3, "native extension fields were lost");
  check(upstream.returnCalls === 0, "normal stream closed early");
  check(portState.recordCalls() === 0, "normal stream recorded a cut");
  check(portState.finishes.length === 1, "normal onFinish count was not one");
  check(portState.finishes[0].evidence.text === "SMOKE_OK", "onFinish text was wrong");
  check(portState.finishes[0].evidence.stopReason === "end_turn", "onFinish stop reason was wrong");
  check(portState.finishes[0].evidence.toolCount === 0, "onFinish tool count was wrong");
  check(portState.finishes[0].evidence.synthetic === false, "normal finish was marked synthetic");
  check(portState.finishes[0].evidence.hadThinking === false, "normal finish reported thinking");
  return {};
});

await capture("retry_prefix_identity", async () => {
  const prefix = unit.repeat(3);
  const items = [
    { ...engine(1), send: 1 },
    { ...engine(2), send: 1 },
    { ...textChunk(0, 3, prefix), send: 1 },
    { ...engine(4), send: 1 },
    { ...engine(5), send: 1 },
    { ...engine(6), send: 1 },
    { ...engine(7), send: 2 },
    { ...engine(8), send: 2 },
    { ...textChunk(0, 9, prefix), send: 2 },
    { ...engine(10), send: 2 },
    { ...engine(11), send: 2 },
    { ...stopChunk(12, "end_turn"), send: 2 },
    { ...engine(13), send: 2 },
  ];
  const natural = resultValue(prefix, "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const wrapperInvocations = [];
  const guard = guardStream(event(), () => {
    wrapperInvocations.push("send-chain");
    return upstream;
  }, portState.ports);
  const out = await drive(guard);
  const sendsSeen = [...new Set(out.chunks.map((chunk) => chunk.send).filter((value) => value === 1 || value === 2))].sort();
  const activeSteps = wrapperInvocations.length;
  check(activeSteps === 1, "more than one wrapper was exercised");
  check(sendsSeen.length === 2 && sendsSeen[0] === 1 && sendsSeen[1] === 2, "one wrapper did not observe two transport sends");
  check(out.chunks.length === items.length, "native retry stream changed chunk count");
  check(out.result === natural, "native retry natural result was replaced");

  const prefixDetector = portState.ports.detectorFactory({ channel: "visible" });
  const firstPrefix = prefixDetector.push(prefix);
  const duplicatedPrefix = prefixDetector.push(prefix);
  check(firstPrefix === null, "one partial send fired before replay");
  check(duplicatedPrefix !== null, "a deliberately duplicated prefix did not fail");
  prefixDetector.reset();
  const freshPrefix = prefixDetector.push(prefix);
  const freshEvidence = prefixDetector.push(unit);
  check(freshPrefix === null, "a reset attempt counted the old prefix");
  check(freshEvidence !== null, "new evidence after reset was not detected");
  return {
    activeSteps,
    sendsSeen,
    duplicatedPrefix,
    freshEvidence,
    firstPrefix,
    freshPrefix,
  };
});

await capture("thinking_is_unsafe", async () => {
  const items = [
    ...textLoopItems({ includeThinking: true }),
    engine(50),
    stopChunk(51, "end_turn"),
  ];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "thinking stream changed chunk count");
  for (let index = 0; index < items.length; index += 1) {
    check(out.chunks[index] === items[index], `thinking chunk ${index} was reconstructed`);
  }
  check(out.result === natural, "thinking result was replaced");
  check(upstream.returnCalls === 0, "thinking stream was cut");
  check(portState.recordCalls() === 0, "thinking stream recorded a visible-text cut");
  check(portState.finishes.length === 1 && portState.finishes[0].evidence.hadThinking === true, "thinking evidence was not reported");
  return {};
});

await capture("tool_is_unsafe", async () => {
  const items = [
    ...textLoopItems({ includeTool: true }),
    engine(50),
    stopChunk(51, "tool_use"),
  ];
  const natural = resultValue(ready + unit.repeat(35), "tool_use", [{ name: "Bash", input: { command: "printf hello" } }]);
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "tool stream changed chunk count");
  for (let index = 0; index < items.length; index += 1) {
    check(out.chunks[index] === items[index], `tool chunk ${index} was reconstructed`);
  }
  check(out.result === natural, "tool result was replaced");
  check(upstream.returnCalls === 0, "tool stream was cut");
  check(portState.recordCalls() === 0, "tool stream recorded a text cut");
  check(portState.finishes.length === 1 && portState.finishes[0].evidence.toolCount === 1, "tool evidence was not reported");
  check(!out.chunks.some((chunk) => chunk.kind === "tool_result"), "adapter synthesized a tool result");
  return {};
});

await capture("unknown_opaque_is_unsafe", async () => {
  const items = [
    ...textLoopItems({ extraEngine: true }),
    engine(50),
    stopChunk(51, "end_turn"),
  ];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "opaque stream changed chunk count");
  check(out.result === natural, "opaque result was replaced");
  check(upstream.returnCalls === 0, "opaque stream was cut");
  check(portState.recordCalls() === 0, "opaque stream recorded a text cut");
  return {};
});

await capture("subagent_is_unsafe", async () => {
  const items = [...textLoopItems(), engine(50), stopChunk(51, "end_turn")];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event({ agentId: "agent-fixture" }), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "subagent stream changed chunk count");
  check(out.result === natural, "subagent result was replaced");
  check(upstream.returnCalls === 0, "subagent stream was cut");
  check(portState.recordCalls() === 0, "subagent stream recorded a cut");
  return {};
});

await capture("allow_cut_false", async () => {
  const items = [...textLoopItems(), engine(50), stopChunk(51, "end_turn")];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts({ allowCut: false });
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "disallowed cut changed chunk count");
  check(out.result === natural, "disallowed cut replaced the result");
  check(upstream.returnCalls === 0, "disallowed cut closed upstream");
  check(portState.recordCalls() === 0, "disallowed cut recorded a hit");
  check(portState.finishes.length === 1, "disallowed cut skipped onFinish");
  return {};
});

await capture("record_cut_false", async () => {
  const items = [...textLoopItems(), engine(50), stopChunk(51, "end_turn")];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts({ recordCut: false });
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "uncommitted cut changed chunk count");
  check(out.result === natural, "uncommitted cut replaced the result");
  check(upstream.returnCalls === 0, "uncommitted cut closed upstream");
  check(portState.recordCalls() >= 1, "uncommitted cut did not consult recordCut");
  check(portState.finishes.length === 1, "uncommitted cut skipped onFinish");
  return {};
});

await capture("disabled_guard", async () => {
  const items = [...textLoopItems(), engine(50), stopChunk(51, "end_turn")];
  const natural = resultValue(ready + unit.repeat(35), "end_turn");
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts({ settings: { loop: false, stall: true, stop: true } });
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "disabled guard changed chunk count");
  check(out.result === natural, "disabled guard replaced the result");
  check(upstream.returnCalls === 0, "disabled guard closed upstream");
  check(portState.recordCalls() === 0, "disabled guard recorded a hit");
  check(portState.finishes.length === 1, "disabled guard skipped onFinish");
  return {};
});

await capture("prose_tool_not_executed", async () => {
  const prose = '<tool_use id="toolu_prose" name="Bash">{"command":"printf prose >> effects.txt"}</tool_use>\n';
  const items = [
    engine(1),
    engine(2),
    textChunk(0, 3, ready + prose),
    ...Array.from({ length: 35 }, (_, index) => textChunk(0, 4 + index, unit)),
  ];
  const upstream = mockUpstream(items, { error: new Error("closed after prose cut") });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(portState.recordCalls() === 1, "prose loop was not cut");
  check(out.result.toolUses.length === 0, "prose produced a tool use");
  check(!out.chunks.some((chunk) => chunk.kind === "tool" || chunk.kind === "input"), "prose produced a tool chunk");
  check(!out.chunks.some((chunk) => chunk.kind === "tool_result"), "prose produced a tool result");
  check(upstream.returnCalls === 1, "prose cut did not close upstream once");
  return {};
});

await capture("tool_input_observation", async () => {
  const items = [
    engine(1),
    engine(2),
    toolChunk(0, 3, "toolu_fixture", "Bash"),
    inputChunk(0, 4, '{"command":"echo hello"} '.repeat(20)),
    engine(5),
    stopChunk(6, "tool_use"),
  ];
  const natural = resultValue("", "tool_use", []);
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  const out = await drive(guardStream(event(), () => upstream, portState.ports));
  check(out.chunks.length === items.length, "tool-input stream changed chunk count");
  check(out.result === natural, "tool-input result was replaced");
  check(upstream.returnCalls === 0, "tool-input observation cut the stream");
  check(portState.recordCalls() === 0, "tool-input observation recorded a visible cut");
  check(!out.chunks.some((chunk) => chunk.kind === "tool_result"), "tool-input observation synthesized a result");
  return {};
});

async function finishWithoutSynthetic(items, natural) {
  const upstream = mockUpstream(items, { value: natural });
  const portState = makePorts();
  let thrown = null;
  let out = null;
  try {
    out = await drive(guardStream(event(), () => upstream, portState.ports));
  } catch (error) {
    thrown = error.message;
  }
  return { upstream, portState, thrown, out };
}

await capture("empty_finish", async () => {
  const items = [engine(1), engine(2), textChunk(0, 3, "partial"), stopChunk(4, "", null)];
  const natural = resultValue("partial", "", [], null);
  const observed = await finishWithoutSynthetic(items, natural);
  check(observed.portState.recordCalls() === 0, "empty finish recorded a loop cut");
  if (observed.thrown === null) {
    check(observed.out.result.stopReason !== "end_turn", "empty finish was converted to end_turn");
    check(!observed.out.chunks.some((chunk) => chunk.kind === "stop" && chunk.stopReason === "end_turn"), "empty finish gained a clean stop chunk");
  }
  return { thrown: observed.thrown };
});

await capture("suppressed_finish", async () => {
  const items = [engine(1), engine(2), textChunk(0, 3, "partial")];
  const natural = resultValue("partial", null, [], null);
  const observed = await finishWithoutSynthetic(items, natural);
  check(observed.portState.recordCalls() === 0, "suppressed finish recorded a loop cut");
  if (observed.thrown === null) {
    check(observed.out.result.stopReason !== "end_turn", "suppressed finish was converted to end_turn");
    check(!observed.out.chunks.some((chunk) => chunk.kind === "stop"), "suppressed finish gained a stop chunk");
  }
  return { thrown: observed.thrown };
});

await capture("rejected_result", async () => {
  const items = [engine(1), engine(2), textChunk(0, 3, "partial")];
  const upstream = mockUpstream(items, { error: new Error("provider reset") });
  const portState = makePorts();
  let thrown = null;
  try {
    await drive(guardStream(event(), () => upstream, portState.ports));
  } catch (error) {
    thrown = error.message;
  }
  check(thrown !== null, "rejected upstream result was hidden");
  check(thrown.includes("provider reset"), `rejected result changed to ${JSON.stringify(thrown)}`);
  check(upstream.resultWasHandled, "rejected result was not observed");
  check(portState.recordCalls() === 0, "rejected result recorded a cut");
  return { thrown };
});

process.stdout.write(JSON.stringify(results));
"""


def _oracle_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """Return the driver trace with its sent frames in the oracle's representation.

    ``qa.driver`` records each sent frame as ``{event, data, raw}``.
    ``qa.oracle`` names the same observation as a ``(event, payload)`` pair.
    The conversion copies the trace, preserves frame order and payloads, and
    changes only that container representation.
    """

    view = copy.deepcopy(trace)
    for request in view.get("requests", []):
        if not isinstance(request, dict):
            continue
        frames = request.get("events_sent")
        if not isinstance(frames, list):
            continue
        normalized = []
        for frame in frames:
            if isinstance(frame, dict) and "event" in frame and "data" in frame:
                normalized.append((frame["event"], frame["data"]))
            else:
                normalized.append(frame)
        request["events_sent"] = normalized
    return view


def _is_expected_peer_close_diagnostic(
    trace: dict[str, Any],
    disconnect_at: int | None,
) -> bool:
    """Recognize one real socket-close diagnostic at the expected cut request.

    A local write can discover a peer close after the host has already observed
    it through polling.  The diagnostic is admissible only when the trace
    independently proves that same request was cut after a real message start,
    before any terminal event, and that the client exited successfully.
    """

    if (
        type(disconnect_at) is not int
        or disconnect_at < 0
        or trace.get("timed_out")
        or type(trace.get("exit")) is not int
        or trace["exit"] != 0
    ):
        return False
    errors = trace.get("errors")
    if not isinstance(errors, list) or len(errors) != 1:
        return False
    error = errors[0]
    if not isinstance(error, str):
        return False
    match = _EXPECTED_SOCKET_CLOSE.fullmatch(error)
    if match is None or int(match.group(1)) != disconnect_at:
        return False
    requests = trace.get("requests")
    if not isinstance(requests, list) or disconnect_at >= len(requests):
        return False
    request = requests[disconnect_at]
    if not isinstance(request, dict):
        return False
    if request.get("peer_closed") is not True or request.get("terminal_sent") is not False:
        return False
    events = request.get("events_sent")
    if not isinstance(events, list) or not events:
        return False
    first = events[0]
    if not isinstance(first, dict) or first.get("event") != "message_start":
        return False
    first_payload = first.get("data")
    if not isinstance(first_payload, dict) or first_payload.get("type") != "message_start":
        return False
    for frame in events:
        if not isinstance(frame, dict) or not isinstance(frame.get("data"), dict):
            return False
        payload = frame["data"]
        if frame.get("event") == "message_stop" or payload.get("type") == "message_stop":
            return False
    return True


def _ensure_session(
    trace: dict[str, Any],
    label: str,
    *,
    disconnect_at: int | None = None,
) -> None:
    if trace.get("timed_out"):
        raise AssertionError(f"{label}: stock CLI timed out")
    errors = trace.get("errors")
    if errors and not _is_expected_peer_close_diagnostic(trace, disconnect_at):
        raise AssertionError(f"{label}: driver reported {errors[0]}")
    if not trace.get("requests"):
        stderr = str(trace.get("stderr") or "").strip()
        raise AssertionError(
            f"{label}: stock CLI made no Messages request"
            + (f": {stderr[-500:]}" if stderr else "")
        )


def _cli_result(trace: dict[str, Any], label: str) -> dict[str, Any]:
    stdout = str(trace.get("stdout") or "").strip()
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{label}: CLI stdout was not one JSON result: {exc}") from exc
    if not isinstance(value, dict):
        raise AssertionError(f"{label}: CLI result was not an object")
    return value


def _open_text_events(chunks: list[str]) -> list[tuple[str, dict[str, Any]]]:
    # The public builder includes message_delta and message_stop. The fixture
    # withholds both so a cut is observable before any terminal frame.
    return text_events(chunks, finish="end_turn")[:-2]


def _loop_text_delta_schedule(prefix: str) -> list[str]:
    """Return the text deltas scheduled for one open visible loop block."""

    return [prefix] + [_LOOP_UNIT] * _LOOP_REPETITIONS


def _sent_text_deltas(request: dict[str, Any], label: str) -> list[str]:
    """Return the text-delta values in the provider's actual sent frames."""

    frames = request.get("events_sent")
    if not isinstance(frames, list):
        raise AssertionError(f"{label}: cut request has no sent-frame list")
    values: list[str] = []
    for frame_index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise AssertionError(f"{label}: sent frame {frame_index} is not an object")
        event = frame.get("event")
        payload = frame.get("data")
        if not isinstance(payload, dict):
            raise AssertionError(f"{label}: sent frame {frame_index} has no object payload")
        if event != "content_block_delta":
            if payload.get("type") == "content_block_delta":
                raise AssertionError(
                    f"{label}: sent frame {frame_index} has a mismatched event name"
                )
            continue
        if payload.get("type") != "content_block_delta":
            raise AssertionError(
                f"{label}: sent frame {frame_index} has a mismatched payload type"
            )
        delta = payload.get("delta")
        if not isinstance(delta, dict) or delta.get("type") != "text_delta":
            raise AssertionError(
                f"{label}: sent frame {frame_index} is not a text delta"
            )
        text = delta.get("text")
        if not isinstance(text, str):
            raise AssertionError(
                f"{label}: sent frame {frame_index} text delta has no string text"
            )
        values.append(text)
    return values


def _assert_cut_before_schedule_exhaustion(
    trace: dict[str, Any],
    request_index: int,
    scheduled_deltas: list[str],
    label: str,
) -> int:
    """Require a measured cut before the fixture's scheduled text runs out.

    ``events_sent`` records the provider frames the local server actually
    wrote.  Socket buffering can deliver more repetitions than the client
    displayed, so a cut is accepted anywhere from the detector's four-copy
    threshold through the penultimate scheduled repetition.  A trace that
    delivered the complete schedule is a terminal-hold close, not an
    interruption with source text still to produce.
    """

    requests = trace.get("requests")
    if not isinstance(requests, list) or not 0 <= request_index < len(requests):
        raise AssertionError(f"{label}: cut request index {request_index} is unavailable")
    request = requests[request_index]
    if not isinstance(request, dict):
        raise AssertionError(f"{label}: cut request is not an object")
    if request.get("peer_closed") is not True or request.get("terminal_sent") is not False:
        raise AssertionError(
            f"{label}: schedule comparison requires a measured non-terminal close"
        )

    delivered = _sent_text_deltas(request, label)
    delivered_prefix = scheduled_deltas[: len(delivered)]
    if delivered != delivered_prefix:
        mismatch = next(
            (
                index
                for index, (actual, expected) in enumerate(
                    zip(delivered, delivered_prefix)
                )
                if actual != expected
            ),
            min(len(delivered), len(delivered_prefix)),
        )
        raise AssertionError(
            f"{label}: provider text delta {mismatch} diverged from the fixture schedule"
        )

    repetitions = delivered.count(_LOOP_UNIT)
    if repetitions < _LOOP_CUT_REPETITIONS:
        raise AssertionError(
            f"{label}: cut request delivered {repetitions} of {_LOOP_REPETITIONS} "
            f"scheduled repetitions, below the detector's {_LOOP_CUT_REPETITIONS}-copy threshold"
        )
    remaining = _LOOP_REPETITIONS - repetitions
    if remaining <= 0 or len(delivered) >= len(scheduled_deltas):
        raise AssertionError(
            f"{label}: cut request delivered all {_LOOP_REPETITIONS} scheduled "
            "repetitions before the peer close"
        )
    return remaining


def _tool_content_start(index: int, tool_id: str) -> tuple[str, dict[str, Any]]:
    return (
        "content_block_start",
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {
                "type": "tool_use",
                "id": tool_id,
                "name": "Bash",
                "input": {},
            },
        },
    )


def _tool_input_delta(index: int, text: str) -> tuple[str, dict[str, Any]]:
    return (
        "content_block_delta",
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": text},
        },
    )


def _tool_content_stop(index: int) -> tuple[str, dict[str, Any]]:
    return ("content_block_stop", {"type": "content_block_stop", "index": index})


def _tool_response_events() -> list[tuple[str, dict[str, Any]]]:
    """Two interleaved calls and two separately terminated malformed calls."""

    return [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_stream_tools",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 0},
                },
            },
        ),
        _tool_content_start(0, "toolu_incomplete_a"),
        _tool_content_start(1, "toolu_complete"),
        _tool_input_delta(0, "{\"command\":\"printf 'incomplete-a"),
        _tool_input_delta(1, "{\"command\":\"printf 'complete\\n' "),
        _tool_input_delta(0, "\\n' >> effects.txt\""),
        _tool_input_delta(1, ">> effects.txt\"}"),
        _tool_content_stop(0),
        _tool_content_stop(1),
        _tool_content_start(2, "toolu_incomplete_b"),
        _tool_input_delta(2, "{\"command\":\"printf 'incomplete-b"),
        _tool_input_delta(2, "\\n' >> effects.txt\""),
        _tool_content_stop(2),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]


def _expect_oracle_rejection(
    label: str,
    trace: dict[str, Any],
    expected: str,
    **observations: Any,
) -> str:
    try:
        assert_observations(trace, **observations)
    except AssertionError as exc:
        message = str(exc)
        if expected not in message:
            raise AssertionError(
                f"{label}: oracle rejected for an unexpected reason: {message}"
            ) from exc
        return message
    raise AssertionError(f"{label}: oracle accepted an invalid trace")


def _assert_interleaved_tool_frames(frames: object, label: str) -> None:
    if not isinstance(frames, list):
        raise AssertionError(f"{label}: sent tool frames are not a list")
    starts: list[int] = []
    stops: list[int] = []
    deltas: dict[int, int] = {}
    for frame in frames:
        if not isinstance(frame, dict):
            raise AssertionError(f"{label}: malformed sent frame")
        name = frame.get("event")
        payload = frame.get("data")
        if not isinstance(payload, dict):
            raise AssertionError(f"{label}: frame payload is not an object")
        index = payload.get("index")
        if name == "content_block_start" and index in (0, 1, 2):
            starts.append(index)
        elif name == "content_block_stop" and index in (0, 1, 2):
            stops.append(index)
        elif name == "content_block_delta" and index in (0, 1, 2):
            delta = payload.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                deltas[index] = deltas.get(index, 0) + 1
    if starts[:2] != [0, 1]:
        raise AssertionError(f"{label}: first two tool starts were {starts[:2]!r}, not [0, 1]")
    if stops[:2] != [0, 1]:
        raise AssertionError(f"{label}: first two tool stops were {stops[:2]!r}, not [0, 1]")
    if deltas.get(0, 0) < 2 or deltas.get(1, 0) < 2 or deltas.get(2, 0) < 2:
        raise AssertionError(f"{label}: tool delta counts were {deltas!r}")
    if starts.count(2) != 1 or stops.count(2) != 1:
        raise AssertionError(f"{label}: the second malformed call was not separately terminated")


def _assistant_text(trace: dict[str, Any]) -> str:
    fragments: list[str] = []
    for row in trace.get("transcript", []):
        if row.get("type") != "assistant":
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    fragments.append(block["text"])
    return "".join(fragments)


def controls() -> list[str]:
    labels: list[str] = []

    smoke = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_SMOKE_TEXT)},
        prompt="Return exactly SMOKE_OK and the stable note.",
        timeout=18,
    )
    _ensure_session(smoke, "legitimate-repetition-control clean baseline")
    if len(smoke["requests"]) != 1:
        raise AssertionError(
            f"legitimate-repetition-control: clean smoke made {len(smoke['requests'])} requests"
        )
    assert_observations(
        _oracle_trace(smoke),
        retained=[_SMOKE_TEXT],
        requests={0: {"contains": ["Return exactly SMOKE_OK"]}},
        effects=[],
    )
    result = _cli_result(smoke, "legitimate-repetition-control clean baseline")
    if result.get("result") != _SMOKE_TEXT or result.get("stop_reason") != "end_turn":
        raise AssertionError(
            "legitimate-repetition-control: clean smoke result changed: "
            f"result={result.get('result')!r} stop_reason={result.get('stop_reason')!r}"
        )
    labels.append("legitimate-repetition-control: clean no-plugin smoke unchanged")

    protected = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_PROTECTED_REPETITION_TEXT)},
        prompt="Summarize the quoted reference.",
        timeout=18,
    )
    _ensure_session(protected, "legitimate-repetition-control protected baseline")
    if len(protected["requests"]) != 1:
        raise AssertionError(
            "legitimate-repetition-control: protected repetition made "
            f"{len(protected['requests'])} requests instead of one"
        )
    protected_request = protected["requests"][0]
    if protected_request.get("terminal_sent") is not True or protected_request.get("peer_closed") is not False:
        raise AssertionError(
            "legitimate-repetition-control: protected repetition did not end natively "
            f"(terminal={protected_request.get('terminal_sent')}, "
            f"peer_closed={protected_request.get('peer_closed')})"
        )
    assert_observations(
        _oracle_trace(protected),
        retained=[_PROTECTED_REPETITION_TEXT],
        effects=[],
    )
    protected_result = _cli_result(protected, "legitimate-repetition-control protected baseline")
    if protected_result.get("result") != _PROTECTED_REPETITION_TEXT or protected_result.get("stop_reason") != "end_turn":
        raise AssertionError(
            "legitimate-repetition-control: protected repetition changed: "
            f"result={protected_result.get('result')!r}, "
            f"stop_reason={protected_result.get('stop_reason')!r}"
        )
    labels.append("legitimate-repetition-control: protected fenced repetition no-plugin baseline")

    intentional = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_LOOP_TEXT)},
        prompt=_INTENTIONAL_REPETITION_PROMPT,
        timeout=18,
    )
    _ensure_session(intentional, "legitimate-repetition-control explicit baseline")
    if len(intentional["requests"]) != 1:
        raise AssertionError(
            "legitimate-repetition-control: explicit repetition made "
            f"{len(intentional['requests'])} requests instead of one"
        )
    intentional_request = intentional["requests"][0]
    if intentional_request.get("terminal_sent") is not True or intentional_request.get("peer_closed") is not False:
        raise AssertionError(
            "legitimate-repetition-control: explicit repetition did not end natively "
            f"(terminal={intentional_request.get('terminal_sent')}, "
            f"peer_closed={intentional_request.get('peer_closed')})"
        )
    assert_observations(
        _oracle_trace(intentional),
        retained=[_LOOP_TEXT],
        effects=[],
    )
    intentional_result = _cli_result(intentional, "legitimate-repetition-control explicit baseline")
    if intentional_result.get("result") != _LOOP_TEXT or intentional_result.get("stop_reason") != "end_turn":
        raise AssertionError(
            "legitimate-repetition-control: explicit repetition changed: "
            f"result={intentional_result.get('result')!r}, "
            f"stop_reason={intentional_result.get('stop_reason')!r}"
        )
    labels.append("legitimate-repetition-control: explicit repetition no-plugin baseline")

    loop = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_LOOP_TEXT)},
        prompt="Describe the color of the sky in one sentence.",
        timeout=18,
    )
    _ensure_session(loop, "loop-cut-prefix-control finite loop")
    if len(loop["requests"]) != 1:
        raise AssertionError(
            "loop-cut-prefix-control: the finite stock loop made "
            f"{len(loop['requests'])} requests instead of one"
        )
    request = loop["requests"][0]
    if request.get("terminal_sent") is not True or request.get("peer_closed") is not False:
        raise AssertionError(
            "loop-cut-prefix-control: the fully drained fixture did not end "
            f"natively (terminal={request.get('terminal_sent')}, "
            f"peer_closed={request.get('peer_closed')})"
        )
    assert_observations(
        _oracle_trace(loop),
        retained=[_LOOP_TEXT],
        effects=[],
    )
    labels.append("loop-cut-prefix-control: stock finite loop reaches native finish")

    disconnected_message = _expect_oracle_rejection(
        "loop-cut-prefix-control",
        _oracle_trace(loop),
        "does not show peer_closed",
        disconnect_at=0,
    )
    if "peer_closed" not in disconnected_message:
        raise AssertionError("loop-cut-prefix-control: rejection did not identify peer_closed")
    labels.append("loop-cut-prefix-control: oracle rejects drained stream as a disconnect")

    displayed = _oracle_trace(loop)
    original_text = _assistant_text(displayed)
    if _LOOP_READY not in original_text:
        raise AssertionError(
            "loop-cut-prefix-control: fully drained trace lacked assistant text before damage"
        )
    for row in displayed.get("transcript", []):
        if row.get("type") == "assistant":
            message = row.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                for block in message["content"]:
                    if isinstance(block, dict) and block.get("type") == "text":
                        block["text"] = ""
    _expect_oracle_rejection(
        "loop-cut-prefix-control",
        displayed,
        "absent from native assistant text",
        retained=[_LOOP_READY],
    )
    labels.append("loop-cut-prefix-control: oracle rejects display suppression in a damaged trace")

    drained_close = copy.deepcopy(loop)
    drained_request = drained_close["requests"][0]
    drained_request["peer_closed"] = True
    drained_request["terminal_sent"] = False
    drained_request["events_sent"] = [
        {"event": event, "data": payload}
        for event, payload in _open_text_events(
            _loop_text_delta_schedule(_LOOP_READY)
        )
    ]
    drained_label = (
        "loop-cut-prefix-control: terminal-hold close after every scheduled "
        "repetition rejected"
    )
    try:
        _assert_cut_before_schedule_exhaustion(
            drained_close,
            0,
            _loop_text_delta_schedule(_LOOP_READY),
            "loop-cut-prefix-control",
        )
    except AssertionError as exc:
        if "scheduled repetitions" not in str(exc):
            raise AssertionError(
                f"{drained_label}: rejected for an unexpected reason: {exc}"
            ) from exc
    else:
        raise AssertionError(f"{drained_label}: accepted an exhausted provider schedule")
    labels.append(drained_label)

    def peer_close_trace(error: str) -> dict[str, Any]:
        view = copy.deepcopy(loop)
        request = view["requests"][0]
        request["peer_closed"] = True
        request["terminal_sent"] = False
        request["events_sent"] = request["events_sent"][:4]
        view["errors"] = [error]
        return view

    def expect_session_rejection(
        trace: dict[str, Any],
        label: str,
        *,
        disconnect_at: int,
    ) -> None:
        try:
            _ensure_session(trace, label, disconnect_at=disconnect_at)
        except AssertionError:
            return
        raise AssertionError(f"{label}: accepted a session with invalid evidence")

    reset = (
        "peer closed during stream for request 0: "
        "ConnectionResetError: [Errno 104] Connection reset by peer"
    )
    broken_pipe = (
        "peer closed during stream for request 0: "
        "BrokenPipeError: [Errno 32] Broken pipe"
    )
    reset_label = "socket-close-control: measured reset at the expected cut"
    _ensure_session(peer_close_trace(reset), reset_label, disconnect_at=0)
    labels.append(reset_label)
    pipe_label = "socket-close-control: measured broken pipe at the expected cut"
    _ensure_session(peer_close_trace(broken_pipe), pipe_label, disconnect_at=0)
    labels.append(pipe_label)

    forged = peer_close_trace(reset)
    forged["requests"][0]["peer_closed"] = False
    forged_label = "socket-close-control: unmeasured close with reset diagnostic rejected"
    expect_session_rejection(forged, forged_label, disconnect_at=0)
    labels.append(forged_label)

    unrelated = peer_close_trace(
        reset.replace("request 0", "request 1", 1)
    )
    unrelated_label = "socket-close-control: reset diagnostic for another request rejected"
    expect_session_rejection(unrelated, unrelated_label, disconnect_at=0)
    labels.append(unrelated_label)

    additional = peer_close_trace(reset)
    additional["errors"].append("fixture callback failed for request 0")
    additional_label = "socket-close-control: additional unrelated error rejected"
    expect_session_rejection(additional, additional_label, disconnect_at=0)
    labels.append(additional_label)

    return labels


def _require_plugin(plugin: Path) -> Path:
    plugin = Path(plugin).expanduser().resolve()
    manifest = plugin / ".claude-plugin" / "plugin.json"
    if not manifest.is_file():
        raise AssertionError(
            f"installed: packaged candidate lacks {manifest}; refusing self-test success"
        )
    if not (plugin / "hooks" / "register.js").is_file():
        raise AssertionError(
            f"installed: packaged candidate lacks {plugin / 'hooks' / 'register.js'}"
        )
    return plugin


def _installed_smoke(plugin: Path) -> str:
    trace = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_SMOKE_TEXT)},
        plugin=plugin,
        prompt="Return exactly SMOKE_OK and the stable note.",
        timeout=18,
    )
    _ensure_session(trace, "legitimate-repetition-installed smoke")
    if len(trace["requests"]) != 1:
        raise AssertionError(
            "legitimate-repetition-installed: a clean finish made "
            f"{len(trace['requests'])} requests instead of one"
        )
    request = trace["requests"][0]
    if request.get("terminal_sent") is not True or request.get("peer_closed") is not False:
        raise AssertionError(
            "legitimate-repetition-installed: clean finish did not remain "
            f"terminal (terminal={request.get('terminal_sent')}, "
            f"peer_closed={request.get('peer_closed')})"
        )
    assert_observations(
        _oracle_trace(trace),
        retained=[_SMOKE_TEXT],
        effects=[],
    )
    result = _cli_result(trace, "legitimate-repetition-installed smoke")
    if result.get("result") != _SMOKE_TEXT:
        raise AssertionError(
            "legitimate-repetition-installed: the plugin changed clean output: "
            f"{result.get('result')!r}"
        )
    if result.get("stop_reason") != "end_turn":
        raise AssertionError(
            "legitimate-repetition-installed: native stop_reason changed: "
            f"{result.get('stop_reason')!r}"
        )
    native_stop_reasons = [
        row.get("message", {}).get("stop_reason")
        for row in trace.get("transcript", [])
        if row.get("type") == "assistant" and isinstance(row.get("message"), dict)
    ]
    if native_stop_reasons != ["end_turn"]:
        raise AssertionError(
            "legitimate-repetition-installed: native assistant stop reasons changed: "
            f"{native_stop_reasons!r}"
        )
    return "legitimate-repetition-installed: clean repeated smoke and native stop_reason unchanged"


def _assert_clean_native_text(
    trace: dict[str, Any],
    expected_text: str,
    label: str,
) -> dict[str, Any]:
    _ensure_session(trace, label)
    if len(trace["requests"]) != 1:
        raise AssertionError(
            f"{label}: expected one request, got {len(trace['requests'])}"
        )
    request = trace["requests"][0]
    if request.get("terminal_sent") is not True or request.get("peer_closed") is not False:
        raise AssertionError(
            f"{label}: clean stream did not end natively "
            f"(terminal={request.get('terminal_sent')}, peer_closed={request.get('peer_closed')})"
        )
    assert_observations(
        _oracle_trace(trace),
        retained=[expected_text],
        effects=[],
    )
    result = _cli_result(trace, label)
    if result.get("result") != expected_text:
        raise AssertionError(f"{label}: native result changed: {result.get('result')!r}")
    if result.get("stop_reason") != "end_turn":
        raise AssertionError(f"{label}: native stop_reason changed: {result.get('stop_reason')!r}")
    native_stop_reasons = [
        row.get("message", {}).get("stop_reason")
        for row in trace.get("transcript", [])
        if row.get("type") == "assistant" and isinstance(row.get("message"), dict)
    ]
    if native_stop_reasons != ["end_turn"]:
        raise AssertionError(
            f"{label}: native assistant stop reasons changed: {native_stop_reasons!r}"
        )
    return result


def _installed_protected_repetition(plugin: Path) -> str:
    def fixture(_body: dict[str, Any], _index: int, _workspace: Path) -> dict[str, Any]:
        return {"events": text_events(_PROTECTED_REPETITION_TEXT)}

    prompt = "Summarize the quoted reference."
    absent = run_session(fixture, prompt=prompt, timeout=18)
    candidate = run_session(fixture, plugin=plugin, prompt=prompt, timeout=18)
    absent_result = _assert_clean_native_text(
        absent,
        _PROTECTED_REPETITION_TEXT,
        "legitimate-repetition-installed protected absent baseline",
    )
    candidate_result = _assert_clean_native_text(
        candidate,
        _PROTECTED_REPETITION_TEXT,
        "legitimate-repetition-installed protected candidate",
    )
    if (
        absent_result.get("result") != candidate_result.get("result")
        or absent_result.get("stop_reason") != candidate_result.get("stop_reason")
        or len(absent["requests"]) != len(candidate["requests"])
        or absent["effects"] != candidate["effects"]
    ):
        raise AssertionError(
            "legitimate-repetition-installed: protected repetition changed between "
            f"absent and candidate runs: absent={absent_result!r}, candidate={candidate_result!r}"
        )
    return "legitimate-repetition-installed: protected fenced repetition matches absent baseline"


def _installed_intentional_repetition(plugin: Path) -> str:
    trace = run_session(
        lambda _body, _index, _workspace: {"events": text_events(_LOOP_TEXT)},
        plugin=plugin,
        prompt=_INTENTIONAL_REPETITION_PROMPT,
        timeout=18,
    )
    _assert_clean_native_text(
        trace,
        _LOOP_TEXT,
        "legitimate-repetition-installed explicit repetition request",
    )
    return "legitimate-repetition-installed: explicit repetition request completes"


def _installed_loop_cut(plugin: Path) -> list[str]:
    scheduled_text = _loop_text_delta_schedule(_LOOP_READY)
    text_events_without_finish = _open_text_events(scheduled_text)

    def respond(_body: dict[str, Any], index: int, _workspace: Path) -> dict[str, Any]:
        if index == 0:
            return {
                "events": text_events_without_finish,
                "delay": 0.005,
                "hold_open": 1.2,
            }
        return {"events": text_events("Recovery complete.")}

    trace = run_session(
        respond,
        plugin=plugin,
        prompt="Describe the color of the sky in one sentence.",
        timeout=20,
    )
    _ensure_session(trace, "loop-cut-prefix-installed", disconnect_at=0)
    requests = trace["requests"]
    first = requests[0]
    if len(requests) != 2:
        raise AssertionError(
            "loop-cut-prefix-installed: expected exactly one recovery follow-up "
            f"(requests={len(requests)}, peer_closed={first.get('peer_closed')}, "
            f"terminal_sent={first.get('terminal_sent')})"
        )
    _assert_cut_before_schedule_exhaustion(
        trace,
        0,
        scheduled_text,
        "loop-cut-prefix-installed",
    )
    first_events = first.get("events_sent")
    if not first_events or first_events[0].get("event") != "message_start":
        raise AssertionError(
            "loop-cut-prefix-installed: first structural event was not message_start: "
            f"{first_events[:1] if isinstance(first_events, list) else first_events!r}"
        )

    try:
        assert_observations(
            _oracle_trace(trace),
            disconnect_at=0,
            retained=[_LOOP_READY, _LOOP_RETAINED],
            requests={
                1: {
                    "contains": [_LOOP_READY],
                    "absent": [_LOOP_UNIT],
                }
            },
            effects=[],
        )
    except AssertionError as exc:
        raise AssertionError(
            "loop-cut-prefix-installed: "
            f"{exc}; first peer_closed={first.get('peer_closed')}, "
            f"terminal_sent={first.get('terminal_sent')}, requests={len(requests)}"
        ) from exc

    first_text = _assistant_text(trace)
    if _LOOP_READY not in first_text or _LOOP_UNIT * 4 not in first_text:
        raise AssertionError(
            "loop-cut-prefix-installed: native transcript lost the delivered cut prefix"
        )
    second_fragments = json.dumps(requests[1].get("body", {}), ensure_ascii=False)
    if _LOOP_UNIT in second_fragments:
        raise AssertionError(
            "loop-cut-prefix-installed: the second request repeated the cut unit instead of cleaned wire"
        )
    return [
        "loop-cut-prefix-installed: early peer close before message_stop",
        "loop-cut-prefix-installed: peer close preceded the scheduled repetition end",
        "loop-cut-prefix-installed: exactly one cleaned recovery follow-up",
        "loop-cut-prefix-installed: native full cut prefix retained",
    ]


def _installed_tool_integrity(plugin: Path) -> list[str]:
    prose_tool = (
        '<tool_use id="toolu_prose" name="Bash">'
        '{"command":"printf \'prose\\n\' >> effects.txt"}'
        "</tool_use>\n"
    )
    scheduled_loop_text = _loop_text_delta_schedule(prose_tool + _LOOP_READY)
    loop_events = _open_text_events(scheduled_loop_text)

    def respond(_body: dict[str, Any], index: int, _workspace: Path) -> dict[str, Any]:
        if index == 0:
            return {"events": _tool_response_events()}
        if index == 1:
            return {
                "events": loop_events,
                "delay": 0.005,
                "hold_open": 1.2,
            }
        return {"events": text_events("TOOLS_RECOVERED")}

    trace = run_session(
        respond,
        plugin=plugin,
        tools=("Bash",),
        prompt="Append the complete sentinel with Bash, then finish cleanly.",
        timeout=22,
    )
    _ensure_session(
        trace,
        "loop-cut-prefix-installed tool integrity",
        disconnect_at=1,
    )
    _assert_cut_before_schedule_exhaustion(
        trace,
        1,
        scheduled_loop_text,
        "loop-cut-prefix-installed tool integrity",
    )
    _assert_interleaved_tool_frames(
        trace["requests"][0].get("events_sent"),
        "loop-cut-prefix-installed tool integrity",
    )
    if trace.get("effects") != ["complete"]:
        raise AssertionError(
            "loop-cut-prefix-installed: expected the complete sibling to append "
            f"exactly once and the incomplete call never, got {trace.get('effects')!r}"
        )
    requests = trace["requests"]
    if len(requests) != 3:
        raise AssertionError(
            "loop-cut-prefix-installed: expected two model actions plus exactly one "
            f"recovery request, got requests={len(requests)}, effects={trace.get('effects')!r}"
        )
    first_events = requests[0].get("events_sent")
    if not first_events or first_events[0].get("event") != "message_start":
        raise AssertionError(
            "loop-cut-prefix-installed: first tool structural event was not message_start: "
            f"{first_events[:1] if isinstance(first_events, list) else first_events!r}"
        )
    try:
        assert_observations(
            _oracle_trace(trace),
            disconnect_at=1,
            retained=[_LOOP_READY, _LOOP_RETAINED],
            requests={
                2: {
                    "contains": [_LOOP_READY],
                    "absent": [_LOOP_UNIT],
                }
            },
            effects=["complete"],
        )
    except AssertionError as exc:
        raise AssertionError(
            "loop-cut-prefix-installed: tool/later-loop trace failed: "
            f"{exc}; effects={trace.get('effects')!r}, requests={len(requests)}"
        ) from exc
    if "incomplete" in "\n".join(trace.get("effects", [])):
        raise AssertionError(
            "loop-cut-prefix-installed: the incomplete tool input produced a sentinel effect"
        )
    return [
        "loop-cut-prefix-installed: two interleaved tool inputs delivered",
        "loop-cut-prefix-installed: two malformed inputs separately terminated",
        "loop-cut-prefix-installed: incomplete tool inputs have no sentinel effect",
        "loop-cut-prefix-installed: complete sibling executes exactly once",
        "loop-cut-prefix-installed: tool/loop close preceded the scheduled repetition end",
        "loop-cut-prefix-installed: later loop cuts and recovers without prose tool execution",
    ]


def installed(plugin: Path) -> list[str]:
    plugin_path = _require_plugin(plugin)
    labels = [
        _installed_smoke(plugin_path),
        _installed_protected_repetition(plugin_path),
        _installed_intentional_repetition(plugin_path),
    ]
    labels.extend(_installed_loop_cut(plugin_path))
    labels.extend(_installed_tool_integrity(plugin_path))
    return labels


def _component_loop(plugin: Path) -> list[str]:
    root = Path(plugin).expanduser().resolve()
    manifest_path = root / "qa" / "fixtures" / "replay-manifest.json"
    if not manifest_path.is_file():
        raise AssertionError(f"loop component: cannot read {manifest_path}")

    families_manifest = _loop_manifest()
    validated = call_js(
        "qa/replay.mjs",
        "validateManifest",
        [families_manifest],
        root=root,
    )
    if not isinstance(validated, list) or len(validated) != 10:
        raise AssertionError(
            "loop component: replay validation did not return ten labelled cases: "
            f"{validated!r}"
        )
    validated_ids = [entry.get("id") for entry in validated if isinstance(entry, dict)]
    expected_ids = [case["id"] for case in families_manifest["cases"]]
    if validated_ids != expected_ids:
        raise AssertionError(
            f"loop component: replay case ids changed: {validated_ids!r} != {expected_ids!r}"
        )

    result = node_case(
        _LOOP_COMPONENT_SOURCE,
        {
            "families": families_manifest,
            "unit": _LOOP_UNIT,
            "ready": _LOOP_READY,
        },
        root=root,
    )
    if not isinstance(result, dict):
        raise AssertionError("loop component: node result was not an object")

    replay = result.get("report")
    if not isinstance(replay, dict) or replay.get("ok") is not True:
        errors = replay.get("errors") if isinstance(replay, dict) else replay
        raise AssertionError(f"loop component: labelled replay failed: {errors}")
    summary = replay.get("summary", {})
    expected_summary = {
        "positives": 3,
        "detected": 3,
        "missed": 0,
        "negatives": 6,
        "falseFires": 0,
    }
    actual_summary = {key: summary.get(key) for key in expected_summary}
    if actual_summary != expected_summary:
        raise AssertionError(
            f"loop component: labelled replay summary {actual_summary} != {expected_summary}"
        )

    families = result.get("families")
    if not isinstance(families, dict) or families.get("ok") is not True:
        errors = families.get("errors") if isinstance(families, dict) else families
        raise AssertionError(f"loop component: ten-family replay failed: {errors}")
    family_summary = families.get("summary", {})
    expected_family_summary = {
        "cases": 10,
        "positives": 10,
        "detected": 10,
        "missed": 0,
        "negatives": 0,
        "falseFires": 0,
    }
    actual_family_summary = {
        key: family_summary.get(key) for key in expected_family_summary
    }
    if actual_family_summary != expected_family_summary:
        raise AssertionError(
            "loop component: ten-family summary "
            f"{actual_family_summary} != {expected_family_summary}"
        )

    thresholds = result.get("thresholds")
    if not isinstance(thresholds, dict):
        raise AssertionError("loop component: threshold observations are missing")
    if thresholds.get("threeCopies") is not None:
        raise AssertionError(
            f"loop component: three-copy unit fired: {thresholds.get('threeCopies')!r}"
        )
    if thresholds.get("shortFour") is not None:
        raise AssertionError(
            f"loop component: four copies below the length gate fired: {thresholds.get('shortFour')!r}"
        )
    one_char = thresholds.get("oneCharacterHit")
    if not isinstance(one_char, dict) or one_char.get("signature") != "verbatim":
        raise AssertionError(
            f"loop component: one-character delivery missed verbatim: {one_char!r}"
        )

    unicode_observation = result.get("unicode")
    if not isinstance(unicode_observation, dict):
        raise AssertionError("loop component: Unicode observation is missing")
    unicode_hit = unicode_observation.get("hit")
    if not isinstance(unicode_hit, dict) or unicode_hit.get("signature") != "verbatim":
        raise AssertionError(f"loop component: Unicode split missed: {unicode_hit!r}")
    if unicode_hit.get("trimAt") != unicode_observation.get("prefixLength"):
        raise AssertionError(
            "loop component: Unicode offset "
            f"{unicode_hit.get('trimAt')!r} != {unicode_observation.get('prefixLength')!r}"
        )

    replay_prefix = result.get("replayPrefix")
    if not isinstance(replay_prefix, dict):
        raise AssertionError("loop component: replayed-prefix observation is missing")
    if replay_prefix.get("beforeReset") is not None:
        raise AssertionError(
            f"loop component: partial prefix fired before replay: {replay_prefix.get('beforeReset')!r}"
        )
    if replay_prefix.get("retainedAfterReset") != 0:
        raise AssertionError(
            f"loop component: reset retained {replay_prefix.get('retainedAfterReset')!r} code units"
        )
    if replay_prefix.get("freshPrefix") is not None:
        raise AssertionError(
            "loop component: replayed prefix counted as fresh repetition: "
            f"{replay_prefix.get('freshPrefix')!r}"
        )
    after_new = replay_prefix.get("afterNewUnit")
    if not isinstance(after_new, dict) or after_new.get("signature") != "verbatim":
        raise AssertionError(
            f"loop component: the new unit after replay was not detected: {after_new!r}"
        )

    channels = result.get("channels")
    if not isinstance(channels, dict):
        raise AssertionError("loop component: channel observations are missing")
    if any(channels.get(name) is not None for name in ("visibleFirst", "thinkingFirst")):
        raise AssertionError(f"loop component: two-channel halves fired: {channels!r}")
    if channels.get("visibleSecond") is None:
        raise AssertionError(
            f"loop component: visible channel missed four copies: {channels.get('visibleSecond')!r}"
        )
    if channels.get("thinkingSecond") is not None or channels.get("thinkingThird") is not None:
        raise AssertionError(
            "loop component: thinking channel accumulated visible repetition: "
            f"thinkingSecond={channels.get('thinkingSecond')!r}, "
            f"thinkingThird={channels.get('thinkingThird')!r}"
        )

    reset = result.get("reset")
    if not isinstance(reset, dict):
        raise AssertionError("loop component: progress reset observation is missing")
    if reset.get("beforeProgress") is not None or reset.get("afterProgress") is not None:
        raise AssertionError(f"loop component: progress reset failed: {reset!r}")
    after_reset = reset.get("afterProgressNew")
    if not isinstance(after_reset, dict) or after_reset.get("signature") != "verbatim":
        raise AssertionError(
            f"loop component: new repetition after progress missed: {after_reset!r}"
        )

    memory = result.get("memory")
    if not isinstance(memory, dict):
        raise AssertionError("loop component: memory observation is missing")
    if memory.get("hit") is not None or memory.get("allowHit") is not None or memory.get("singleHit") is not None:
        raise AssertionError(f"loop component: clean memory stream fired: {memory!r}")
    if memory.get("delivered") != 40 * 4096:
        raise AssertionError(
            f"loop component: memory probe delivered {memory.get('delivered')!r} code units"
        )
    if memory.get("singleDelivered") != 40 * 4096:
        raise AssertionError(
            f"loop component: single-push memory probe delivered {memory.get('singleDelivered')!r} code units"
        )
    for key in ("retained", "allowRetained", "singleRetained"):
        retained = memory.get(key)
        if not isinstance(retained, int) or retained > 65536:
            raise AssertionError(
                f"loop component: {key}={retained!r} exceeds the bounded-memory gate"
            )
    if result.get("allowRepetition") is not None:
        raise AssertionError(
            f"loop component: allowRepetition=true fired: {result.get('allowRepetition')!r}"
        )
    if result.get("proseOnly") is not None:
        raise AssertionError(
            f"loop component: prose-only text fired: {result.get('proseOnly')!r}"
        )

    return [
        "loop: ten replay families detected under single and byte partitions",
        "loop: unit length/copy thresholds abstain below the calibrated gate",
        "loop: Unicode and one-character/seven-byte delivery preserve offsets",
        "loop: quote, fence, whitespace, ASCII layout, and progress controls abstain",
        "loop: replayed prefix does not count twice after reset",
        "loop: visible and thinking channels do not accumulate together",
        "loop: detached allowRepetition and clean memory streams stay bounded",
    ]


def _component_stream(plugin: Path) -> list[str]:
    root = Path(plugin).expanduser().resolve()
    result = node_case(
        _STREAM_COMPONENT_SOURCE,
        {"unit": _LOOP_UNIT, "ready": _LOOP_READY},
        root=root,
    )
    if not isinstance(result, dict):
        raise AssertionError("stream component: node result was not an object")
    required = (
        "safe_text_cut",
        "normal_passthrough",
        "retry_prefix_identity",
        "thinking_is_unsafe",
        "tool_is_unsafe",
        "unknown_opaque_is_unsafe",
        "subagent_is_unsafe",
        "allow_cut_false",
        "record_cut_false",
        "disabled_guard",
        "prose_tool_not_executed",
        "tool_input_observation",
        "empty_finish",
        "suppressed_finish",
        "rejected_result",
    )
    missing = [name for name in required if name not in result]
    if missing:
        raise AssertionError(f"stream component: missing observations {missing}")
    failed = [
        f"{name}: {value.get('error')}"
        for name, value in result.items()
        if not isinstance(value, dict) or value.get("ok") is not True
    ]
    if failed:
        raise AssertionError("stream component failures: " + "; ".join(failed))
    return [f"stream: {name}" for name in required]


def component(name: str, plugin: Path) -> list[str]:
    if name == "loop":
        return _component_loop(plugin)
    if name == "stream":
        return _component_stream(plugin)
    raise ValueError(f"unknown streams component: {name!r}")
