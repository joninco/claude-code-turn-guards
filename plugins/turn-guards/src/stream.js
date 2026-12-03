/*
 * Pure turn.step stream adapter.
 *
 * The adapter has no host or network access. It forwards every chunk from the
 * stream beneath unchanged, observes tool and thinking channels with bounded
 * detectors, and can replace only one narrowly framed visible-text response
 * with a synthetic end_turn after the caller durably reserves the cut through
 * its ports.
 *
 * A stock main text response begins with two increasing opaque engine refs,
 * followed by text block 0. A controlled fixture may omit those two refs. Any
 * other framing, any later opaque ref, a tool, thinking, a non-zero text block,
 * or a transport-attempt change makes the response ineligible for a cut. The
 * stream is still forwarded and its native result is returned unchanged.
 */

const VISIBLE_CHANNEL = "visible";
const THINKING_CHANNEL = "thinking";
const TOOL_SIGNATURE = "tool-input";
const DEFAULT_MAX_SYNTHETIC_TEXT = 256 * 1024;
const MAX_OBSERVATION_CHANNELS = 64;

const STRUCTURAL_SIGNATURES = new Set([
  "verbatim",
  "low-diversity",
  "replacement-glyph",
  "whitespace-repeat",
]);

const LEXICAL_SIGNATURES = new Set([
  "near-duplicate",
  "low-novelty",
  "short-intent",
  "micro-frame",
  "intent-thrash",
]);

const KNOWN_SIGNATURES = new Set([
  ...STRUCTURAL_SIGNATURES,
  ...LEXICAL_SIGNATURES,
  TOOL_SIGNATURE,
]);

function isObject(value) {
  return value !== null && typeof value === "object";
}

function hasOwn(value, key) {
  return isObject(value) && Object.prototype.hasOwnProperty.call(value, key);
}

function isThenable(value) {
  if (value === null || (typeof value !== "object" && typeof value !== "function")) {
    return false;
  }
  try {
    return typeof value.then === "function";
  } catch (error) {
    return false;
  }
}

function maxSyntheticText(ports, settings) {
  const candidates = [
    ports && ports.maxSyntheticTextLength,
    settings && settings.maxSyntheticTextLength,
  ];
  for (const value of candidates) {
    if (Number.isSafeInteger(value) && value > 0) return value;
  }
  return DEFAULT_MAX_SYNTHETIC_TEXT;
}

/*
 * A loop cut is enabled only when the per-step state explicitly supplies
 * settings and does not disable the loop guard. Unknown loop settings fall
 * back to pass-through rather than inventing a policy.
 */
function loopGuardEnabled(event, ports) {
  if (event.guardEnabled === false || event.guard === false) return false;
  if (ports.enabled === false || ports.guardEnabled === false) return false;
  const settings = ports.settings;
  if (!isObject(settings)) return false;
  if (settings.enabled === false || settings.guard === false) return false;

  const loop = settings.loop;
  if (loop === undefined || loop === true) return true;
  if (loop === false || loop === 0 || typeof loop === "string") {
    if (loop === "on" || loop === "enabled" || loop === "enforce") return true;
    return false;
  }
  if (isObject(loop)) {
    if (loop.enabled === false || loop.enforce === false) return false;
    if (loop.mode === "observe" || loop.mode === "observation") return false;
    return loop.enabled !== false;
  }
  return false;
}

function eventAborted(event, next, ports) {
  return Boolean(
    event.aborted === true ||
      event.isAborted === true ||
      (event.signal && event.signal.aborted === true) ||
      (next && next.signal && next.signal.aborted === true) ||
      (ports && ports.signal && ports.signal.aborted === true),
  );
}

function foreignOrActive(event, ports) {
  if (event.agentId !== undefined && event.agentId !== null) return true;
  if (event.main === false || event.structured === true) return true;
  if (event.capable === false || event.replay === true || event.retry === true) {
    return true;
  }
  if (event.retryOf !== undefined && event.retryOf !== null) return true;
  if (Number.isFinite(event.attempt) && event.attempt > 1) return true;
  if (Number.isFinite(event.activeTools) && event.activeTools > 0) return true;
  if (Array.isArray(event.activeTools) && event.activeTools.length > 0) return true;
  if (ports.activeTools === true) return true;
  if (Number.isFinite(ports.activeTools) && ports.activeTools > 0) return true;
  if (Array.isArray(ports.activeTools) && ports.activeTools.length > 0) return true;
  return false;
}

function addQualificationToken(token, state) {
  if (typeof token !== "string") return;
  const value = token.trim().toLowerCase();
  if (value.length === 0) return;
  if (value === "all" || value === "*") {
    state.all = true;
    return;
  }
  if (value === "structural") {
    for (const signature of STRUCTURAL_SIGNATURES) state.allowed.add(signature);
    return;
  }
  if (value === "lexical") {
    for (const signature of LEXICAL_SIGNATURES) state.allowed.add(signature);
    return;
  }
  if (value === "tool" || value === "markup") {
    state.allowed.add(TOOL_SIGNATURE);
    return;
  }
  state.allowed.add(value);
}

/*
 * Qualification may be supplied as a family list, an object of family
 * statuses, or nested under the loop settings. Structural signatures are the
 * default enforceable set. Lexical and tool-input signatures require an
 * explicit qualification entry.
 */
function collectQualification(event, next, ports, settings) {
  const state = { all: false, allowed: new Set() };
  const seen = new Set();
  const loop = settings && isObject(settings.loop) ? settings.loop : null;

  function visit(value, depth) {
    if (value === null || value === undefined || depth > 4) return;
    if (value === true) {
      state.all = true;
      return;
    }
    if (typeof value === "string") {
      addQualificationToken(value, state);
      return;
    }
    if (Array.isArray(value)) {
      for (const item of value) visit(item, depth + 1);
      return;
    }
    if (!isObject(value) || seen.has(value)) return;
    seen.add(value);

    if (value.all === true || value.allowAll === true || value.enforceAll === true) {
      state.all = true;
    }
    if (value.qualified === true) state.all = true;

    for (const key of [
      "allowed",
      "allowedSignatures",
      "enforce",
      "families",
      "qualifiedFamilies",
      "qualification",
      "signatures",
    ]) {
      if (hasOwn(value, key)) visit(value[key], depth + 1);
    }

    for (const [key, status] of Object.entries(value)) {
      if (
        status === true ||
        status === "allowed" ||
        status === "enforce" ||
        status === "enforced" ||
        status === "measured" ||
        status === "qualified"
      ) {
        addQualificationToken(key, state);
      }
    }
  }

  visit(event.qualification, 0);
  visit(event.qualifiedSignatures, 0);
  visit(event.qualifiedFamilies, 0);
  visit(next && next.qualification, 0);
  visit(ports.qualification, 0);
  visit(ports.qualifiedSignatures, 0);
  visit(settings && settings.qualification, 0);
  visit(settings && settings.qualifiedSignatures, 0);
  visit(settings && settings.qualifiedFamilies, 0);
  visit(settings && settings.enforce, 0);
  visit(settings && settings.allowedSignatures, 0);
  visit(loop && loop.qualification, 0);
  visit(loop && loop.qualifiedFamilies, 0);
  visit(loop && loop.allowedSignatures, 0);

  if (event.qualified === true || ports.qualified === true) state.all = true;
  if (settings && settings.qualified === true) state.all = true;
  if (loop && loop.qualified === true) state.all = true;
  return state;
}

function signatureCanCut(signature, qualification) {
  if (typeof signature !== "string" || !KNOWN_SIGNATURES.has(signature)) {
    return false;
  }
  if (STRUCTURAL_SIGNATURES.has(signature)) return true;
  if (qualification.all) return true;
  if (qualification.allowed.has(signature)) return true;
  if (LEXICAL_SIGNATURES.has(signature) && qualification.allowed.has("lexical")) {
    return true;
  }
  if (
    signature === TOOL_SIGNATURE &&
    (qualification.allowed.has("tool") || qualification.allowed.has("markup"))
  ) {
    return true;
  }
  return false;
}

/*
 * The host contract names detectorFactory rather than requiring one argument
 * shape. Prefer the loop detector's options object and accept a factory that
 * takes only the channel name.
 */
function createDetector(factory, channel, options = {}) {
  if (typeof factory !== "function") return null;
  const request = { channel, ...options };
  let detector = null;
  try {
    detector = factory(request);
  } catch (error) {
    detector = null;
  }
  if (detector === null || detector === undefined) {
    try {
      detector = factory(channel);
    } catch (error) {
      return null;
    }
  }
  if (!isObject(detector) || typeof detector.push !== "function") return null;
  return detector;
}

function pushObservation(detector, text) {
  if (!detector || typeof text !== "string" || text.length === 0) return null;
  try {
    return detector.push(text);
  } catch (error) {
    return null;
  }
}

function noteTransportSend(chunk, state) {
  if (!hasOwn(chunk, "send")) return;
  const send = chunk.send;
  if (!state.seen) {
    state.seen = true;
    state.value = send;
    return;
  }
  if (send !== state.value) state.changed = true;
}

function trackResult(iterator) {
  const state = {
    accessError: null,
    settlement: null,
    value: undefined,
  };
  try {
    const raw = iterator.result;
    if (isThenable(raw)) {
      state.settlement = Promise.resolve(raw);
      state.settlement.catch(() => {
        /* The settlement is observed; a natural completion rethrows it. */
      });
    } else {
      state.value = raw;
    }
  } catch (error) {
    state.accessError = error;
  }
  return state;
}

async function settleNaturalResult(resultState) {
  if (resultState.accessError !== null) throw resultState.accessError;
  if (resultState.settlement !== null) return resultState.settlement;
  return resultState.value;
}

async function closeIterator(iterator, state) {
  if (state.closed) return;
  state.closed = true;
  if (!iterator || typeof iterator.return !== "function") return;
  try {
    await iterator.return();
  } catch (error) {
    /*
     * A close after a committed cut is expected to reject the underlying
     * result. The durable reservation already selected recovery, and the
     * attached result handler prevents that rejection from escaping.
     */
  }
}

function naturalEvidence(result, state) {
  let text = "";
  if (isObject(result) && typeof result.answer === "string") {
    text = result.answer;
  } else if (state.visibleText.length > 0) {
    text = state.visibleText;
  }

  let stopReason = state.lastStopReason;
  if (hasOwn(result, "stopReason")) stopReason = result.stopReason;

  let toolCount = state.toolIds.size;
  if (isObject(result) && Array.isArray(result.toolUses)) {
    toolCount = result.toolUses.length;
  }

  return {
    text,
    stopReason,
    toolCount,
    synthetic: false,
    hadThinking: state.hadThinking,
  };
}

async function reportNaturalFinish(ports, result, evidence) {
  if (typeof ports.onFinish !== "function") return;
  try {
    await ports.onFinish(result, evidence);
  } catch (error) {
    /* Completion reporting cannot replace the native result with an error. */
  }
}

export async function* guardStream(event, next, ports) {
  if (typeof next !== "function") {
    throw new TypeError("guardStream requires a next(e) function");
  }

  const input = isObject(event) ? event : {};
  const portState = isObject(ports) ? ports : {};
  const settings = isObject(portState.settings) ? portState.settings : null;
  const enabled = loopGuardEnabled(input, portState);
  const allowRepetition =
    input.allowRepetition === true ||
    (settings !== null && settings.allowRepetition === true);
  const qualification = collectQualification(
    input,
    next,
    portState,
    settings,
  );
  const maxText = maxSyntheticText(portState, settings);

  let frameEligible =
    enabled &&
    !foreignOrActive(input, portState) &&
    !eventAborted(input, next, portState);
  let sawText = false;
  let initialEngineCount = 0;
  let lastEngineRef = null;
  let textIndex = null;
  let visibleDetector = null;
  let detectorCreationAttempted = false;
  let detectorSpent = false;
  const sendState = { seen: false, value: undefined, changed: false };

  let visibleText = "";
  let visibleTextLength = 0;
  let tooLarge = false;
  let hadThinking = false;
  let lastStopReason = null;
  const toolIds = new Set();
  const thinkingDetectors = new Map();
  const toolDetectors = new Map();

  let iterator = null;
  const closeState = { closed: false };
  let upstreamDone = false;
  let resultState = { accessError: null, settlement: null, value: undefined };

  function detectorForThinking(index) {
    const key = index === undefined ? "unknown" : String(index);
    if (thinkingDetectors.has(key)) return thinkingDetectors.get(key);
    if (thinkingDetectors.size >= MAX_OBSERVATION_CHANNELS) return null;
    const detector = createDetector(
      portState.detectorFactory,
      THINKING_CHANNEL,
      { blockIndex: index },
    );
    thinkingDetectors.set(key, detector);
    return detector;
  }

  function detectorForTool(index, id) {
    const key = index === undefined ? "unknown" : String(index);
    const existing = toolDetectors.get(key);
    if (existing) {
      if (id !== undefined && existing.id === null) existing.id = id;
      return existing.detector;
    }
    if (toolDetectors.size >= MAX_OBSERVATION_CHANNELS) return null;
    const channel =
      typeof id === "string" && id.length > 0 ? `tool:${id}` : `tool:index-${key}`;
    const detector = createDetector(
      portState.detectorFactory,
      channel,
      { blockIndex: index },
    );
    toolDetectors.set(key, { id: id === undefined ? null : id, detector });
    return detector;
  }

  function appendVisibleText(text) {
    if (tooLarge) return;
    if (visibleTextLength + text.length > maxText) {
      tooLarge = true;
      visibleText = "";
      return;
    }
    visibleText += text;
    visibleTextLength += text.length;
  }

  try {
    iterator = await next(input);
    resultState = trackResult(iterator);

    while (true) {
      const step = await iterator.next();
      if (!isObject(step)) {
        throw new TypeError("turn.step stream returned a non-object step");
      }
      if (step.done === true) {
        upstreamDone = true;
        const settled = await settleNaturalResult(resultState);
        const result = step.value !== undefined ? step.value : settled;
        await reportNaturalFinish(
          portState,
          result,
          naturalEvidence(result, {
            visibleText,
            lastStopReason,
            toolIds,
            hadThinking,
          }),
        );
        return result;
      }

      const chunk = step.value;
      const kind = isObject(chunk) ? chunk.kind : undefined;
      noteTransportSend(chunk, sendState);
      if (sendState.changed) frameEligible = false;
      let hit = null;

      if (kind === "engine") {
        if (sawText) {
          frameEligible = false;
        } else if (initialEngineCount >= 2) {
          frameEligible = false;
        } else if (
          !Number.isSafeInteger(chunk.ref) ||
          (lastEngineRef !== null && chunk.ref <= lastEngineRef)
        ) {
          frameEligible = false;
        } else {
          initialEngineCount += 1;
          lastEngineRef = chunk.ref;
        }
      } else if (kind === "text") {
        const text = chunk.text;
        if (!sawText) {
          sawText = true;
          textIndex = chunk.index;
          if (
            textIndex !== 0 ||
            (initialEngineCount !== 0 && initialEngineCount !== 2)
          ) {
            frameEligible = false;
          }
        } else if (chunk.index !== textIndex || textIndex !== 0) {
          frameEligible = false;
        }

        if (typeof text !== "string") {
          frameEligible = false;
        } else if (textIndex === 0) {
          appendVisibleText(text);
          if (tooLarge) frameEligible = false;

          if (
            frameEligible &&
            !detectorSpent &&
            !detectorCreationAttempted &&
            visibleDetector === null &&
            typeof portState.detectorFactory === "function"
          ) {
            detectorCreationAttempted = true;
            visibleDetector = createDetector(
              portState.detectorFactory,
              VISIBLE_CHANNEL,
              { allowRepetition, blockIndex: 0 },
            );
          }
          if (frameEligible && !detectorSpent && visibleDetector !== null) {
            try {
              hit = visibleDetector.push(text);
            } catch (error) {
              frameEligible = false;
            }
          }
        }
      } else if (kind === "thinking") {
        hadThinking = true;
        frameEligible = false;
        if (typeof chunk.text === "string") {
          pushObservation(detectorForThinking(chunk.index), chunk.text);
        }
      } else if (kind === "tool") {
        frameEligible = false;
        const index = chunk.index;
        const id = typeof chunk.id === "string" ? chunk.id : undefined;
        if (toolIds.size < MAX_OBSERVATION_CHANNELS) {
          if (id !== undefined) toolIds.add(id);
          else toolIds.add(`index:${String(index)}`);
        }
        detectorForTool(index, id);
      } else if (kind === "input") {
        frameEligible = false;
        if (typeof chunk.json === "string") {
          pushObservation(detectorForTool(chunk.index, undefined), chunk.json);
        }
      } else if (kind === "stop") {
        frameEligible = false;
        lastStopReason = chunk.stopReason;
      } else {
        frameEligible = false;
      }

      yield chunk;

      if (
        hit === null ||
        !frameEligible ||
        detectorSpent ||
        !enabled ||
        tooLarge ||
        allowRepetition ||
        eventAborted(input, next, portState) ||
        !isObject(hit) ||
        !signatureCanCut(hit.signature, qualification) ||
        typeof portState.allowCut !== "function" ||
        typeof portState.recordCut !== "function" ||
        !iterator ||
        typeof iterator.return !== "function"
      ) {
        if (hit !== null) detectorSpent = true;
        continue;
      }

      let allowed = false;
      try {
        allowed = (await portState.allowCut()) === true;
      } catch (error) {
        allowed = false;
      }
      if (!allowed || eventAborted(input, next, portState)) {
        detectorSpent = true;
        continue;
      }

      const cutHit = {
        ...hit,
        text: visibleText,
        blockIndex: 0,
        channel: VISIBLE_CHANNEL,
      };
      let reserved = false;
      try {
        reserved = (await portState.recordCut(cutHit)) === true;
      } catch (error) {
        reserved = false;
      }
      const interruptedAfterReserve = eventAborted(input, next, portState);
      if (!reserved) {
        detectorSpent = true;
        continue;
      }

      /*
       * A durable reservation is not permission to replace a native user
       * cancellation. With the upstream still open, let its real finish or
       * error win. Once closed, return or propagate the actual result.
       */
      if (interruptedAfterReserve) {
        detectorSpent = true;
        continue;
      }

      await closeIterator(iterator, closeState);
      upstreamDone = true;
      if (eventAborted(input, next, portState)) {
        return await settleNaturalResult(resultState);
      }
      yield { kind: "stop", stopReason: "end_turn", usage: null };
      return {
        turnId: input.turnId,
        index: input.index,
        answer: visibleText,
        toolUses: [],
        stopReason: "end_turn",
        usage: null,
      };
    }
  } finally {
    if (!upstreamDone) await closeIterator(iterator, closeState);
  }
}
