/*
 * Pure stall classifier for one completed assistant text step.
 *
 * The classifier reads the provider stop reason, the text that was visible to
 * the user, and evidence about the step. It returns either null or a candidate
 * {signature, trimAt, definite, steer}. A candidate is input to policy; this
 * module never calls a host, emits a tool, or changes a transcript.
 *
 * trimAt is a UTF-16 offset into the original text. Detection uses a
 * length-preserving view of the text so supported Unicode separators do not
 * move that offset. The input object is never mutated.
 */

const NEUTRAL_STEER =
  "Your previous response was flagged as possibly ending prematurely. If it was actually complete, no further action is needed - do not redo it. If it was incomplete, continue from where it stopped.";

const EATEN_CALL_STEER =
  "Your response contains a complete tool call written as text. No tool was executed. Re-emit the intended call as an actual tool call using the normal tool-calling format; do not repeat it as markup.";

const SPACE = /\s/;
const TRAILING_PUNCTUATION = new Set([":", ";", ",", "-"]);

/*
 * Map the supported fullwidth and compatibility separators to their ASCII
 * form one UTF-16 code unit at a time: fullwidth colon, semicolon, comma,
 * solidus, angle brackets, low line, and hyphen-minus; U+2215 and U+2044
 * slashes; and the U+2010..U+2015 dash range. Copying one code unit per input
 * code unit keeps every index, including surrogate pairs, valid for the
 * original string.
 */
const SEPARATORS = Object.freeze({
  "\uFF1A": ":",
  "\uFF1B": ";",
  "\uFF0C": ",",
  "\uFF0F": "/",
  "\u2215": "/",
  "\u2044": "/",
  "\uFF1C": "<",
  "\uFF1E": ">",
  "\uFF3F": "_",
  "\uFF0D": "-",
  "\u2010": "-",
  "\u2011": "-",
  "\u2012": "-",
  "\u2013": "-",
  "\u2014": "-",
  "\u2015": "-",
});

function normalizeSeparators(text) {
  const pieces = [];
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    pieces.push(SEPARATORS[char] || char);
  }
  return pieces.join("");
}

const TAG_SOURCE = "<(\\/?)([A-Za-z][A-Za-z0-9:_-]*)(?:\\s[^<>]*?)?\\s*>";
const TRAILING_TAG_RE = /<(\/?)([A-Za-z][A-Za-z0-9:_-]*)(?:\s[^<>]*?)?\s*>$/;

function callName(name) {
  return name.toLowerCase().replace(/[-:]/g, "_");
}

function markerName(name) {
  return name.toLowerCase().replace(/-/g, "_");
}

const CLOSER_NAMES = new Set([
  "tool_call",
  "tool_calls",
  "function_call",
  "function_calls",
  "antml_function_calls",
  "invoke",
  "antml_invoke",
]);

const OUTER_CALL_NAMES = new Set(["tool_calls", "function_calls", "antml_function_calls"]);
const INNER_CALL_NAMES = new Set(["tool_call", "function_call", "invoke", "antml_invoke"]);

const MARKER_NAMES = new Set([
  "system_reminder",
  "user_prompt_submit_hook",
  "total_tokens",
  "pasted_content",
]);

const ACTION_VERB_RE =
  /^(?:check|read|inspect|examine|review|look|open|run|execute|test|verify|validate|search|find|locate|list|enumerate|create|write|edit|update|modify|change|fix|repair|analyze|analyse|compare|compile|build|install|remove|delete|move|copy|apply|patch|add|make|do|query|fetch|get|load|call|invoke|use|try|start|begin|proceed|continue|handle|investigate|trace|debug|gather|collect|generate|render|format|parse|scan|see|set)\b/i;

const INTENT_LEAD_RE =
  /^(?:let me|let['\u2019]s|i['\u2019]ll|i will|i['\u2019]m going to|i am going to|i need to|i should|i['\u2019]m now|i am now|we['\u2019]ll|we will|we need to|we should)\b/i;

/*
 * A final sentence that asks the user for something is a legitimate wait, not
 * a premature stop. The patterns are request shapes, not model-specific prose.
 */
const FIRST_PERSON_INPUT_NEED_RE = new RegExp(
  "\\b(?:i|we)\\s+need\\s+(?:your|you|(?:the|a|an)\\s+)?(?:more\\s+)?(?:confirmation|approval|permission|authorization|input|decision|response|credentials?|access|token|path|file|branch|name|value|url|log|details?|information|clarification|help|output|result)\\b",
);

/*
 * Explicit requests and questions are genuine waits. A first-person or
 * assistant-subject prerequisite statement describes the step's own next
 * action, so the prerequisite patterns below are skipped for that subject.
 */
const EXPLICIT_WAIT_PATTERNS = [
  /\blet me know\b/,
  /\bwaiting\s+(?:for\s+)?(?:the\s+)?(?:your|you|user|input|confirmation|approval|permission|response|decision)\b/,
  /\bwait\s+for\s+(?:your|you)\b/,
  /\bawait(?:ing)?\s+(?:your|you|the\s+user|user|input|confirmation|approval|permission|response|decision)\b/,
  /\b(?:waiting|pending|blocked)\s+(?:on|by|for)\s+(?:the\s+)?(?:your|you|user|input|confirmation|approval|permission|decision)\b/,
  /\b(?:blocked|waiting|pending)\s+until\s+(?:you|your)\b/,
  /\b(?:pending|blocked)\s+(?:approval|confirmation|input|decision|permission|authorization|response)\b/,
  /\bdepends?\s+on\s+(?:your|you|the\s+user|user)\b/,
  /\bpending\s+(?:your|you)\b/,
  /\bneed\s+(?:your|you\s+to)\b/,
  /\brequires?\s+(?:your|you\s+to)\b/,
  FIRST_PERSON_INPUT_NEED_RE,
  /^you\s+(?:need|must|should|have\s+to|will\s+need)\b/,
  /^you['\u2019]ll\s+(?:need|have\s+to)\b/,
  /^you\s+are\s+required\s+to\b/,
  /^(?:the\s+)?users?\s+(?:needs?|must|should|has\s+to|have\s+to|will\s+need|is\s+required\s+to|are\s+required\s+to)\b/,
  /^(?:may|can|could|should|shall)\s+i\b/,
  /^(?:is|are|was|were)\s+(?:it|this|that|the|your|you|there|we|they|i)\b/,
  /^(?:do|does|did)\s+(?:you|we|they|it|this|that|the|i)\b/,
  /^(?:can|could|would|will|should|shall|may|might)\s+(?:you|we|i|it|this|that|the|there)\b/,
  /^(?:have|has)\s+(?:you|we|they|it|this|that|the|i)\b/,
  /^(?:can|could|would|will)\s+you\s+(?:respond|reply|answer|confirm|approve|provide|supply|share|send|give|tell|choose|select|specify|clarify|review|check|install|run|execute)\b/,
  /^(?:do|would)\s+you\s+(?:want|prefer|need)\b/,
  /^would\s+you\s+like\b/,
  /^which\s+(?:option|one|approach|path|choice)\b/,
  /\bif\s+you\s+(?:could|would|can|might)\b/,
  /^(?:if|when)\s+you(?:'re|\s+are|\s+want|\s+would|\s+have|\s+can|\s+get|\s+approve|\s+confirm|\s+prefer|\s+need|\s+require)\b/,
  /^once\s+you\b/,
  /^(?:are|you)\s+ready\b/,
  /^(?:ready|(?:this|it|that|the\s+\S+)\s+(?:is|are)|i\s+am|we\s+are)\s+ready\s+for\s+(?:your|you)\b/,
  /^your\s+(?:call|choice|decision)\b/,
  /\b(?:it['\u2019]s|that['\u2019]s|this\s+is)\s+your\s+(?:call|choice|decision)\b/,
  /\byour\s+(?:response|reply|answer|confirmation|approval|input|decision)\s+(?:should|must|needs?\s+to)\b/,
  /\b(?:cannot|can't|couldn't|unable\s+to)\b[^.!?\n]{0,40}\bwithout\s+(?:your|you)\b/,
  /^without\s+(?:your|you)\b/,
  /\bknow\s+whether\s+you\b/,
];

const PREREQUISITE_WAIT_PATTERNS = [
  /\b(?:requires?|required|needs?|needed)\b[^.!?\n]{0,80}\b(?:your|you|confirmation|approval|permission|authorization|input|decision|credentials?|access|first|installed|available|running|before)\b/,
  /\b(?:confirmation|approval|permission|authorization|input|decision|response)\b[^.!?\n]{0,40}\b(?:before|required|needed|to proceed|to continue)\b/,
  /\bbefore\s+(?:i|we)\s+(?:can\s+|could\s+|may\s+)?(?:proceed|continue)\b/,
  /\b(?:must|has\s+to|needs?\s+to)\s+be\s+(?:installed|available|running|configured|present|set|provided|created)\b/,
  /\b(?:required|needed|necessary)\b[^.!?\n]{0,40}\b(?:before|first|to\s+continue|to\s+proceed)\b/,
  /\b(?:prerequisites?|requirements?)\b/,
  /\b(?:is|are)\s+(?:required|needed|necessary)\b/,
  /\brequires?\b[^.!?\n]{0,40}\b(?:a|an|the)?\s*(?:token|path|file|name|value|input|approval|confirmation|permission|access|credentials?|dependency|package|module|environment|variable)\b/,
];

const INFORMATION_REQUEST_VERBS = /^(?:respond|reply|answer|provide|supply|share|send|give|tell|specify|clarify|choose|select|name|state|describe|explain|list|summarize|include|enter|type|paste|upload|attach|return|confirm|approve|decide|report|indicate)\b/;
const PREREQUISITE_REQUEST_VERBS = /^(?:install|configure|download|clone|set\s+up|ensure|make\s+sure|verify|validate)\b/;
const GENERIC_REQUEST_VERBS = /^(?:run|execute|check|inspect|review|open|read|write|edit|apply|use|call|invoke|start|stop|restart|test|build|compile|fix|modify|change|move|copy|patch|scan|trace|debug|gather|collect|generate|render|format|parse|load|fetch|query|get|find|locate|search|examine|analyze|analyse|compare|look|create|add|remove|delete|update|upgrade|enable|disable|export|set)\b/;
const PLEASE_REQUEST_VERBS = /^(?:respond|reply|answer|provide|supply|share|send|give|tell|specify|clarify|choose|select|name|state|describe|explain|list|summarize|include|enter|type|paste|upload|attach|return|confirm|approve|decide|report|indicate|install|configure|download|clone|set\s+up|ensure|make\s+sure|verify|validate)\b/;
const PREREQUISITE_CUE_RE = /\b(?:before|first|to\s+(?:continue|proceed))\b/;
const QUESTION_REQUEST_RE = /^(?:what|which|who|whom|whose|where|when|why|how)\b/;
const SELF_ACTION_RE = /^(?:(?:the\s+)?(?:assistant|agent|model|system)|this\s+(?:assistant|agent|model|system)|i|we|let\s+me|let['\u2019]s)\b/i;

function isObject(value) {
  return value !== null && typeof value === "object";
}

function lastNonWhitespace(text) {
  let index = text.length - 1;
  while (index >= 0 && SPACE.test(text[index])) index -= 1;
  return index;
}

function isCovered(index, ranges) {
  for (const [start, end] of ranges) {
    if (index >= start && index < end) return true;
  }
  return false;
}

function fenceOpening(line) {
  const match = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  if (!match) return null;
  const marker = match[1];
  if (marker[0] === "`" && match[2].includes("`")) return null;
  return {char: marker[0], length: marker.length};
}

function closesFence(line, fence) {
  const match = /^ {0,3}(`{3,}|~{3,})\s*$/.exec(line);
  return (
    match !== null &&
    match[1][0] === fence.char &&
    match[1].length >= fence.length
  );
}

/*
 * Return ranges whose text is a quotation, fenced block, indented code, or
 * inline code span. A leaked tag inside one of these ranges is explained by the
 * surrounding presentation and must not be treated as a stranded call.
 */
function protectionRanges(text) {
  const ranges = [];
  let openFence = null;
  let position = 0;

  while (position < text.length) {
    let lineEnd = text.indexOf("\n", position);
    if (lineEnd < 0) lineEnd = text.length;
    let contentEnd = lineEnd;
    if (contentEnd > position && text[contentEnd - 1] === "\r") contentEnd -= 1;
    const line = text.slice(position, contentEnd);

    if (openFence) {
      if (closesFence(line, openFence)) {
        ranges.push([openFence.start, lineEnd]);
        openFence = null;
      }
    } else {
      const fence = fenceOpening(line);
      if (fence) {
        openFence = {start: position, char: fence.char, length: fence.length};
      } else if (/^ {0,3}>/.test(line)) {
        ranges.push([position, lineEnd]);
      } else if (/^(?: {4,}|\t)/.test(line)) {
        ranges.push([position, lineEnd]);
      }
    }

    position = lineEnd + 1;
  }

  if (openFence) ranges.push([openFence.start, text.length]);

  let index = 0;
  while (index < text.length) {
    if (text[index] !== "`" || isCovered(index, ranges)) {
      index += 1;
      continue;
    }
    let run = 1;
    while (text[index + run] === "`") run += 1;

    let cursor = index + run;
    let close = -1;
    while (cursor < text.length) {
      if (text[cursor] === "`" && !isCovered(cursor, ranges)) {
        let closeRun = 1;
        while (text[cursor + closeRun] === "`") closeRun += 1;
        if (closeRun === run) {
          close = cursor + closeRun;
          break;
        }
        cursor += closeRun;
      } else {
        cursor += 1;
      }
    }

    if (close >= 0) {
      ranges.push([index, close]);
      index = close;
    } else {
      ranges.push([index, text.length]);
      index = text.length;
    }
  }

  return ranges;
}

function tagEndingAt(text, end) {
  const slice = text.slice(0, end);
  const match = TRAILING_TAG_RE.exec(slice);
  if (!match) return null;
  return {
    start: match.index,
    end,
    closing: match[1] === "/",
    name: match[2].toLowerCase(),
  };
}

/*
 * A balanced opening tag whose matching close is the final non-whitespace tag
 * of the text. This distinguishes a complete leaked call from a lone closer.
 */
function matchingCloseEndsText(text, opening, name, closeEnd) {
  const tagRe = new RegExp(TAG_SOURCE, "g");
  tagRe.lastIndex = opening;
  let depth = 0;
  let match;
  while ((match = tagRe.exec(text)) !== null) {
    if (callName(match[2]) !== name) {
      if (tagRe.lastIndex > closeEnd) break;
      continue;
    }
    if (match[1] === "/") {
      depth -= 1;
      if (depth === 0) return tagRe.lastIndex === closeEnd;
    } else {
      depth += 1;
    }
    if (tagRe.lastIndex > closeEnd) break;
  }
  return false;
}

function findCompleteCall(text, closeEnd, ranges) {
  const candidates = [];
  const tagRe = new RegExp(TAG_SOURCE, "g");
  let match;
  while ((match = tagRe.exec(text)) !== null) {
    if (match.index >= closeEnd) break;
    if (match[1] === "/") continue;
    const name = callName(match[2]);
    if (!OUTER_CALL_NAMES.has(name) && !INNER_CALL_NAMES.has(name)) continue;
    if (isCovered(match.index, ranges)) continue;
    if (!matchingCloseEndsText(text, match.index, name, closeEnd)) continue;
    candidates.push({start: match.index, outer: OUTER_CALL_NAMES.has(name)});
  }

  let chosen = null;
  for (const candidate of candidates) {
    if (candidate.outer) chosen = candidate;
  }
  if (chosen) return chosen.start;
  for (const candidate of candidates) chosen = candidate;
  return chosen === null ? -1 : chosen.start;
}

function findCloserChain(text, closeEnd, ranges) {
  let cursor = closeEnd;
  let firstStart = -1;
  while (cursor > 0) {
    const tag = tagEndingAt(text, cursor);
    if (tag === null || !tag.closing || !CLOSER_NAMES.has(callName(tag.name))) break;
    if (isCovered(tag.start, ranges)) return -1;
    firstStart = tag.start;
    cursor = tag.start;
    while (cursor > 0 && SPACE.test(text[cursor - 1])) cursor -= 1;
  }
  return firstStart;
}

function findMarkerEcho(text, ranges) {
  let lineStart = 0;
  while (lineStart < text.length) {
    let lineEnd = text.indexOf("\n", lineStart);
    if (lineEnd < 0) lineEnd = text.length;
    let contentEnd = lineEnd;
    if (contentEnd > lineStart && text[contentEnd - 1] === "\r") contentEnd -= 1;
    const line = text.slice(lineStart, contentEnd);
    const leading = /^[^\S\r\n]*/.exec(line)[0].length;
    const standalone = line.slice(leading).trimEnd();
    const match = /^<\/?([A-Za-z][A-Za-z0-9:_-]*)(?:\s[^<>]*?)?\s*\/?>$/.exec(standalone);
    if (match && MARKER_NAMES.has(markerName(match[1]))) {
      const markerStart = lineStart + leading;
      if (!isCovered(markerStart, ranges)) return markerStart;
    }
    lineStart = lineEnd + 1;
  }
  return -1;
}

function finalSentence(text) {
  let start = 0;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (char === "\n" || char === "\r") {
      if (index + 1 < text.length) start = index + 1;
    } else if (
      (char === "." || char === "!" || char === "?") &&
      (index + 1 === text.length || SPACE.test(text[index + 1]))
    ) {
      if (index + 1 < text.length) start = index + 1;
    }
  }
  const raw = text.slice(start);
  const value = raw.trimStart();
  return {text: value, start: start + (raw.length - value.length)};
}

function requestSentence(sentence) {
  let value = sentence.trim();
  value = value.replace(/^(?:[-*+]\s+|\d+[.)]\s+)/, "");
  value = value.replace(/^[*_~]+/, "");
  value = value.replace(/^(?:next|then|now|first|second|third|finally|so|okay|ok|also)[,:]?\s+/i, "");
  value = value.replace(/^(?:if\s+(?:possible|needed|convenient)|as\s+needed)[,:]?\s+/i, "");
  value = value.replace(/^(?:before|prior\s+to)\s+(?:(?:i|we)\s+can\s+)?(?:continue|continuing|proceed|proceeding)[,:]?\s+/i, "");
  value = value.replace(/^(?:to|in\s+order\s+to)\s+(?:continue|proceed)[,:]?\s+/i, "");
  return value;
}

function isImperativeRequest(value) {
  const please = /^(?:(?:please|kindly)\s*[,:]?\s*)+/i.exec(value);
  if (please) {
    const request = value.slice(please[0].length);
    if (PLEASE_REQUEST_VERBS.test(request)) return true;
    return GENERIC_REQUEST_VERBS.test(request) && PREREQUISITE_CUE_RE.test(request);
  }
  if (INFORMATION_REQUEST_VERBS.test(value)) return true;
  if (PREREQUISITE_REQUEST_VERBS.test(value)) return true;
  return GENERIC_REQUEST_VERBS.test(value) && PREREQUISITE_CUE_RE.test(value);
}

function looksLikeWait(sentence) {
  if (sentence.length === 0) return false;
  if (/\?\s*["'\u2019\u201d)]*\s*$/.test(sentence)) return true;

  const request = requestSentence(sentence);
  if (request.length === 0) return false;
  const lower = request.toLowerCase();

  if (isImperativeRequest(lower)) return true;
  if (QUESTION_REQUEST_RE.test(lower)) return true;
  for (const pattern of EXPLICIT_WAIT_PATTERNS) {
    if (pattern.test(lower)) return true;
  }
  if (SELF_ACTION_RE.test(lower)) return false;
  for (const pattern of PREREQUISITE_WAIT_PATTERNS) {
    if (pattern.test(lower)) return true;
  }
  return false;
}

function looksLikeIntent(sentence) {
  let value = sentence.trim();
  value = value.replace(/^(?:[-*+]\s+|\d+[.)]\s+)/, "");
  value = value.replace(/^[*_~]+/, "");
  value = value.replace(/^(?:next|then|now|first|second|third|finally|so|okay|ok)[,:]?\s+/i, "");
  if (!INTENT_LEAD_RE.test(value)) return false;
  let rest = value.replace(INTENT_LEAD_RE, "").trimStart();
  rest = rest.replace(/^(?:now|then|just|first|quickly)\s+/i, "");
  return ACTION_VERB_RE.test(rest);
}

function result(signature, trimAt, definite, steer) {
  return {signature, trimAt, definite, steer};
}

/**
 * Classify one completed assistant text step.
 *
 * @param {object} input
 * @param {string} [input.text] Visible text from the step.
 * @param {string} [input.stopReason] Provider stop reason; only end_turn is eligible.
 * @param {number} [input.toolCount] Number of actually delivered tool calls.
 * @param {boolean} [input.aborted] The step was cancelled.
 * @param {boolean} [input.error] A provider error or refusal ended the step.
 * @param {boolean} [input.summary] The text is a compaction summary.
 * @param {boolean} [input.afterCompact] The step continues after compaction.
 * @param {boolean} [input.neutralFollowup] The step follows a neutral correction.
 * @param {boolean} [input.structured] A structured-output contract owns the text.
 * @param {boolean} [input.synthetic] The text was generated or supplied synthetically.
 * @param {boolean} [input.waiting] The host observed an explicit wait.
 * @returns {null|{signature:string,trimAt:number|null,definite:boolean,steer:string}}
 */
export function classifyStall(input = {}) {
  if (!isObject(input)) return null;
  if (input.stopReason !== "end_turn") return null;

  // These conditions either end the step for a non-stall reason or make the
  // final text a contract-owned value rather than an incomplete response.
  if (
    input.aborted ||
    input.error ||
    input.summary ||
    input.synthetic ||
    input.structured ||
    input.waiting
  ) {
    return null;
  }

  const rawText = input.text;
  if (rawText !== undefined && rawText !== null && typeof rawText !== "string") return null;
  const original = typeof rawText === "string" ? rawText : "";
  const text = normalizeSeparators(original);

  let toolCount = 0;
  let toolStateUnknown = false;
  if (input.toolCount !== undefined && input.toolCount !== null) {
    if (typeof input.toolCount === "number" && Number.isFinite(input.toolCount)) {
      toolCount = input.toolCount;
    } else {
      toolStateUnknown = true;
    }
  }
  const hasTool = toolCount > 0;
  const neutralFollowup = Boolean(input.neutralFollowup);
  const afterCompact = Boolean(input.afterCompact);
  const meaningfulEnd = lastNonWhitespace(text);

  if (meaningfulEnd < 0) {
    if (neutralFollowup || afterCompact || hasTool || toolStateUnknown) return null;
    return result("silent", null, false, NEUTRAL_STEER);
  }

  const ranges = protectionRanges(text);
  const closeEnd = meaningfulEnd + 1;

  const callStart = findCompleteCall(text, closeEnd, ranges);
  if (callStart >= 0) {
    return result("eaten-call", callStart, true, EATEN_CALL_STEER);
  }

  const closerStart = findCloserChain(text, closeEnd, ranges);
  if (closerStart >= 0) {
    return result("stray-closer", closerStart, true, NEUTRAL_STEER);
  }

  const markerStart = findMarkerEcho(text, ranges);
  if (markerStart >= 0) {
    return result("marker-echo", markerStart, true, NEUTRAL_STEER);
  }

  const sentence = finalSentence(text.slice(0, closeEnd));
  if (looksLikeWait(sentence.text)) return null;

  if (TRAILING_PUNCTUATION.has(text[meaningfulEnd]) && !isCovered(meaningfulEnd, ranges)) {
    if (afterCompact) return null;
    return result("colon", meaningfulEnd, false, NEUTRAL_STEER);
  }

  if (sentence.text.length > 0 && !hasTool && !afterCompact && !toolStateUnknown) {
    if (!isCovered(sentence.start, ranges) && looksLikeIntent(sentence.text)) {
      return result("intent", null, false, NEUTRAL_STEER);
    }
  }

  return null;
}
